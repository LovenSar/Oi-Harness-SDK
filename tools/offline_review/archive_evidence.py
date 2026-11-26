"""Read the pinned, sanitized archive and recompute review evidence."""

import csv
from contextlib import ExitStack
import hashlib
import io
import json
import os
from pathlib import PurePosixPath
import re
import stat

from review_inputs import InputError, fact, timestamp


MANIFEST_SHA256 = "792146a93a304a320c44606396f0fb8d9491f32f0d39bd814dc638e30471826b"
ARCHIVE_NAMES = frozenset({
    "README.md", "environment/container-limits.json",
    "environment/source-tools.json", "environment/image-packages.tsv",
    "environment/image-python-version.txt", "logs/model-calls.csv",
    "logs/runtime-minute.csv", "logs/system-events.csv", "logs/watch-events.csv",
    "records/competition.json", "records/manual-adjustments.json",
    "records/model-call-summary.json", "records/runtime-audit.json",
    "records/source-inventory.json",
})
MAX_FILE_BYTES = 1024 * 1024


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def archive_file(root, relative):
    member = PurePosixPath(relative)
    if member.is_absolute() or ".." in member.parts:
        raise InputError("归档成员路径越界。")
    anchor, *directories = root.absolute().parts
    *folders, name = member.parts
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        with ExitStack() as stack:
            dir_fd = os.open(anchor, directory_flags)
            stack.callback(os.close, dir_fd)
            for directory in (*directories, *folders):
                dir_fd = os.open(directory, directory_flags, dir_fd=dir_fd)
                stack.callback(os.close, dir_fd)
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
            with os.fdopen(descriptor, "rb") as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise InputError(f"归档成员必须是普通独立文件：{relative}")
                content = source.read(MAX_FILE_BYTES + 1)
    except OSError as exc:
        raise InputError(f"无法读取归档成员：{relative}") from exc
    if len(content) > MAX_FILE_BYTES:
        raise InputError(f"归档成员超过大小限制：{relative}")
    return content


def verified_archive(root, digest=MANIFEST_SHA256):
    manifest = archive_file(root, "SHA256SUMS")
    if sha256(manifest) != digest:
        raise InputError("归档清单指纹不匹配：SHA256SUMS")
    checksums = {}
    for line in manifest.decode("ascii").splitlines():
        match = re.fullmatch(r"([a-f0-9]{64})  ([A-Za-z0-9_./-]+)", line)
        if not match:
            raise InputError("归档清单格式无效。")
        file_digest, relative = match.groups()
        if relative not in ARCHIVE_NAMES or relative in checksums:
            raise InputError("归档清单包含未批准或重复的路径。")
        checksums[relative] = file_digest
    if checksums.keys() != ARCHIVE_NAMES:
        raise InputError("归档清单缺少基线成员。")

    archive = {}
    for relative, file_digest in checksums.items():
        data = archive_file(root, relative)
        if sha256(data) != file_digest:
            raise InputError(f"归档文件校验失败：{relative}")
        archive[relative] = data
    return archive


def rows(data):
    return list(csv.DictReader(io.StringIO(data.decode("utf-8"), newline=""), strict=True))


def call_windows(data, start, end, last_credit):
    by_id = {}
    for row in data:
        record_id = int(row["row"])
        if record_id <= 0:
            raise InputError("调用记录序号必须为正整数。")
        if record_id in by_id and row != by_id[record_id]:
            raise InputError(f"调用记录序号存在冲突：{record_id}")
        by_id[record_id] = row
    ordered = sorted((timestamp(row["time"]), key) for key, row in by_id.items())
    official = [entry for entry in ordered if start <= entry[0] < end]
    later = [entry for entry in official if last_credit < entry[0]]
    return ordered, official, later


def call_count(entries):
    ids = [record_id for _, record_id in entries]
    return {
        "count": len(ids),
        "first_row": ids[0] if ids else None,
        "last_row": ids[-1] if ids else None,
        "row_ids_sha256": sha256(json.dumps(ids, separators=(",", ":")).encode()),
    }


def competition_results(archive):
    try:
        competition = json.loads(archive["records/competition.json"])
        start, end = map(timestamp, (competition["start"], competition["end"]))
        if start >= end:
            raise InputError("正赛时间窗无效。")
        challenges = competition["challenges"]
        submissions = competition["submissions"]
        accepted = sorted(
            (timestamp(row["time"]), index, row["number"])
            for index, row in enumerate(submissions) if row["result"] == "accepted"
        )
        first_credits = {}
        for time, index, number in accepted:
            if start <= time < end:
                first_credits.setdefault(number, (time, index))
        credited = {row["number"] for row in challenges if row["credited"] is True}
        if not first_credits or first_credits.keys() != credited:
            raise InputError("计分回执和题目结算记录不一致。")
        last = max(time for time, _ in first_credits.values())
        as_of_last = {number for time, _, number in accepted if start <= time <= last}
        return start, end, last, {
            "start": start.isoformat(), "end": end.isoformat(),
            "total": len(challenges), "credited": len(credited), "last_credited_at": last.isoformat(),
            "additional_credits_after_last": len(credited - as_of_last),
            "first_credit_receipts": [
                {"number": number, "source": f"/submissions/{index}", "time": time.isoformat()}
                for number, (time, index) in first_credits.items()
            ],
        }
    except (KeyError, TypeError, json.JSONDecodeError) as exc:
        raise InputError("无法解析比赛回执。") from exc


def runtime_evidence(archive, official):
    if len(official) < 2:
        raise InputError("正赛调用记录不足以计算空档。")
    before, after = max(zip(official, official[1:]), key=lambda pair: pair[1][0] - pair[0][0])
    start, first_id = before
    end, last_id = after
    system_events = rows(archive["logs/system-events.csv"])
    watch_events = rows(archive["logs/watch-events.csv"])
    active = sum(
        event["event"] == "wake_triggered" and event["commander_active"] == "1"
        and start <= timestamp(event["time"]) < end
        for event in watch_events
    )
    found = [
        fact("logs/model-calls.csv#longest_gap", {
            "from": start.isoformat(), "to": end.isoformat(),
            "seconds": (end - start).total_seconds(), "rows": [first_id, last_id],
            "cause": "待证",
        }),
        fact("logs/watch-events.csv#active_wakes_in_gap", {
            "from": start.isoformat(), "to": end.isoformat(), "count": active,
        }),
    ]
    for event_type in ("ssh_root_login", "kernel_oom", "service_runtime_limit"):
        matches = [
            {"row": index, "time": timestamp(event["time"]).isoformat()}
            for index, event in enumerate(system_events, 1) if event["event"] == event_type
        ]
        found.append(fact(f"logs/system-events.csv#{event_type}", {
            "count": len(matches), "records": matches,
        }))
    adjustment_records = json.loads(archive["records/manual-adjustments.json"])
    logins = [
        timestamp(window["first_verified_login"]).isoformat()
        for window in adjustment_records["windows"]
    ]
    logged_logins = [
        timestamp(event["time"]).isoformat()
        for event in system_events if event["event"] == "ssh_root_login"
    ]
    if logins != logged_logins:
        raise InputError("人工介入记录与登录日志不一致。")
    found.append(fact("records/manual-adjustments.json#/windows", {"verified_logins": logins}))
    return found


def review_evidence(archive):
    try:
        start, end, last, score = competition_results(archive)
        all_calls, official, late = call_windows(
            rows(archive["logs/model-calls.csv"]), start, end, last,
        )
        evidence = [
            fact("records/competition.json#/submissions", score),
            fact("logs/model-calls.csv#all", call_count(all_calls)),
            fact("logs/model-calls.csv#official", {
                **call_count(official), "start": start.isoformat(), "end": end.isoformat(),
            }),
            fact("logs/model-calls.csv#after_last_credit", {
                **call_count(late), "strictly_after": last.isoformat(), "end": end.isoformat(),
            }),
        ]
        evidence.extend(runtime_evidence(archive, official))
        return evidence
    except (KeyError, TypeError, UnicodeError, csv.Error) as exc:
        raise InputError("无法解析归档的运行记录。") from exc
