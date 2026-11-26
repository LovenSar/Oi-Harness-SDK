"""Validate request data and prepare evidence for the two inline modes."""

import math
import re
from datetime import datetime, timedelta, timezone


BEIJING = timezone(timedelta(hours=8))
ISO_DATETIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
SNAPSHOT_FIELDS = {
    "origin", "credited", "total", "cpu_percent", "memory_available_percent",
    "resource_state", "billing_state",
}


class InputError(ValueError):
    pass


def fields(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys():
        raise InputError("输入缺少必要字段。")
    if value.keys() - set(required) - set(optional):
        raise InputError("输入包含当前模式未定义的字段。")
    return value


def text(value):
    if not isinstance(value, str) or not value.strip():
        raise InputError("文本字段必须是非空字符串。")
    return value


def number(value):
    if type(value) not in (int, float):
        raise InputError("数字字段必须是有限数值。")
    try:
        finite = math.isfinite(value)
    except OverflowError:
        finite = False
    if not finite:
        raise InputError("数字字段必须是有限数值。")
    return value


def integer(value, minimum=0):
    if type(value) is not int or value < minimum:
        raise InputError(f"整数必须大于或等于 {minimum}。")
    return value


def sequence(value):
    if not isinstance(value, list):
        raise InputError("列表字段必须是数组。")
    return value


def timestamp(value):
    try:
        if not ISO_DATETIME.fullmatch(text(value)):
            raise ValueError
        parsed = datetime.fromisoformat(text(value))
        return parsed.astimezone(BEIJING)
    except (ValueError, OverflowError) as exc:
        raise InputError("时间必须是带时区偏移的 ISO 8601 时间。") from exc


def fact(ref, value):
    return {"ref": ref, "value": value}


def table(value):
    fields(value, {"headers", "rows"})
    headers = sequence(value["headers"])
    if not headers or len(set(text(name) for name in headers)) != len(headers):
        raise InputError("表头必须非空，且列名唯一。")
    for row in sequence(value["rows"]):
        if len(sequence(row)) != len(headers):
            raise InputError("表格行的宽度必须与表头一致。")
        for cell in row:
            if cell is None or isinstance(cell, str) or type(cell) is bool:
                continue
            number(cell)
    return value


def practice_evidence(question, data):
    fields(data, set(), {"numbers", "texts", "tables"})
    evidence = [fact("question", question)]
    for name, validate in (("numbers", number), ("texts", text), ("tables", table)):
        values = sequence(data.get(name, []))
        for index, value in enumerate(values):
            evidence.append(fact(f"data#/{name}/{index}", validate(value)))
    return "complete", evidence, []


def validate_snapshot(snapshot):
    fields(snapshot, {"observed_at", "origin"}, SNAPSHOT_FIELDS)
    instant = timestamp(snapshot["observed_at"])
    if snapshot["origin"] not in ("manual", "historical_archive"):
        raise InputError("快照来源必须为人工观测或历史归档。")
    for name in ("credited", "total"):
        if name in snapshot:
            integer(snapshot[name])
    if snapshot.get("credited", 0) > snapshot.get("total", math.inf):
        raise InputError("计分题数超过题目总数。")
    for name in ("cpu_percent", "memory_available_percent"):
        if name in snapshot and not 0 <= number(snapshot[name]) <= 100:
            raise InputError("资源百分比必须在 0 到 100 之间。")
    for name in ("resource_state", "billing_state"):
        if name in snapshot and snapshot[name] not in ("normal", "warning", "unknown"):
            raise InputError("状态必须为 normal、warning 或 unknown。")
    return instant


def reconcile_snapshots(snapshots):
    combined = {}
    for snapshot in snapshots:
        for name, value in snapshot.items():
            if value == "unknown":
                continue
            if name in combined and combined[name] != value:
                return None
            combined[name] = value
    if combined.get("credited", 0) > combined.get("total", math.inf):
        return None
    return combined


def competition_evidence(data):
    fields(data, {"as_of", "snapshots"})
    as_of = timestamp(data["as_of"])
    evidence = [fact("data#/as_of", as_of.isoformat())]
    eligible = []
    for index, snapshot in enumerate(sequence(data["snapshots"])):
        instant = validate_snapshot(snapshot)
        if snapshot["origin"] == "manual" and instant <= as_of:
            eligible.append((instant, index, snapshot))
    if not eligible:
        return "insufficient", evidence, ["查询时点缺少可采用的人工快照。"]

    latest = max(instant for instant, _, _ in eligible)
    snapshots = []
    for instant, index, snapshot in eligible:
        if instant != latest:
            continue
        normalized = dict(snapshot, observed_at=instant.isoformat())
        if normalized not in snapshots:
            snapshots.append(normalized)
            evidence.append(fact(f"data#/snapshots/{index}", normalized))

    gaps = []
    if latest < as_of:
        gaps.append("已知值仅截至快照时间，查询时点的状态待证。")
    snapshot = reconcile_snapshots(snapshots)
    if snapshot is None:
        return "conflict", evidence, [*gaps, "同一观测时点的人工快照存在差异。"]
    insufficient = latest < as_of or "credited" not in snapshot
    if "credited" not in snapshot:
        gaps.append("缺少已确认计分。")
    for field_name, label in (("resource_state", "资源"), ("billing_state", "计量")):
        state = snapshot.get(field_name, "unknown")
        if state == "unknown":
            gaps.append(f"{label}状态待人工核对。")
            insufficient = True
        elif state == "warning":
            gaps.append(f"{label}告警待人工核对。")
    status = "insufficient" if insufficient else "complete"
    return status, evidence, gaps
