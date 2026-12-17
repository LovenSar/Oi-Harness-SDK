"""Reconcile isolated inputs and measure verified SDK sessions from sealed events.

The host owns the private, closed recording and checks the fixture, judge and product
digests separately. Shared sessions require ordered history and session_completion.
"""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .comparison import Trial, Trio, _digest, _intact_stage, _same, session_completion
from .evidence import Receipt, ToolAudit, _enum, audit_trace


@dataclass(frozen=True)
class JournalEnd:
    """Digest and exact exit status read from the OI journal."""
    run_sha: str
    status: str


@dataclass(frozen=True)
class SdkArchive:
    """Host close record, fresh reader's report and independently pinned reader digest."""
    owner: Mapping[str, Any]
    recovery: Mapping[str, Any]
    worker_sha: str


@dataclass(frozen=True)
class Recording:
    trial: Trial
    audit: ToolAudit


def _matches(data: Mapping, **expected: Any) -> bool:
    return isinstance(data, Mapping) and all(_same(data.get(k), value) for k, value in expected.items())


def _check_sdk(archive: SdkArchive, start: dict, run: dict, end: dict) -> None:
    session, worker = end.get("session"), archive.worker_sha
    if (not _digest(session) or not _digest(worker)
            or not _matches(archive.owner, rc=0, closed=True, errors=0, extra=0)
            or not _matches(archive.recovery, rc=0, hits=1, matched=1, ordered=True,
                            end=True, err=False, session_digest=session, worker_sha=worker)):
        raise ValueError("Incomplete SDK close or recovery")
    outcome = end.get("outcome")
    if (outcome not in ("completed", "failed", "aborted", "unanswered", "unknown")
            or not _matches(run, session_digest=session, outcome=outcome, status=end.get("status"))
            or (run["status"] == "completed" and (outcome != "completed"
                or end.get("subtype") != "success" or end.get("api_status") is not None))):
        raise ValueError("SDK outcome mismatch")
    if "api_status" in run and not _same(run["api_status"], end.get("api_status")):
        raise ValueError("SDK API status mismatch")
    if "api_status" in end:
        run["api_status"] = end["api_status"]
    if start["side"] == "cherry":
        facts = end.get("facts")
        if (start.get("worker_sha") != worker or not isinstance(facts, list)
                or run.get("facts") != facts or (run["status"] == "completed" and "placed" not in facts)):
            raise ValueError("Cherry delivery or reader mismatch")


def _checked_end(client: str, manifest: bytes, path: Path, receipt: Receipt,
                 uid: str | None) -> tuple[ToolAudit, dict]:
    if ((client != "oi" and not _digest(uid)) or receipt.terminal is not True
            or type(receipt.records) is not int or not _same(receipt.dropped, 0)):
        raise ValueError("Invalid input identity or receipt")
    audit = audit_trace(path, hashlib.sha256(manifest).hexdigest(), receipt,
                        expected_client=client, expected_input=uid)
    if not audit or not audit.paired:
        raise ValueError("Unverified events or missing tool results")
    # Bind the terminal payload to the independently held receipt, never to a
    # caller-provided summary. Keep memory proportional to a single event.
    last = b""
    with path.open("rb") as stream:
        for line in stream:
            last = line
    if hashlib.sha256(last).hexdigest() != receipt.sha256:
        raise ValueError("Terminal record changed")
    return audit, json.loads(last)


def verify_recording(*, client: str, manifest: bytes, path: Path, receipt: Receipt,
                     run: Mapping, grade: Mapping | None, archive: JournalEnd | SdkArchive,
                     require_sdk_tool_receipts: bool = False) -> Recording:
    """Validate before constructing a Trial. An invalid recording is not a failed grade."""
    if type(require_sdk_tool_receipts) is not bool:
        raise ValueError("Invalid SDK tool receipt requirement")
    start = json.loads(manifest)
    summary = deepcopy(dict(run))
    summary.pop("sdk_tool_receipts_verified", None)
    status = summary.get("status")
    if (client not in ("oi", "cc", "cherry") or not isinstance(start, dict)
            or start.get("side") != client or "sequence" in start or "initial_workspace" in start
            or not isinstance(start.get("model"), str) or not start["model"].strip()
            or not _matches(summary, verified=True, model=[start["model"]])
            or not isinstance(status, str) or not status.strip()):
        raise ValueError("Invalid single-input manifest or summary")
    audit, end = _checked_end(client, manifest, path, receipt, start.get("input_id"))
    if client == "oi":
        if (not isinstance(archive, JournalEnd) or not _digest(archive.run_sha)
                or archive.status != status or not _matches(end, run=archive.run_sha, status=_enum(status))):
            raise ValueError("OI journal mismatch")
    elif isinstance(archive, SdkArchive):
        _check_sdk(archive, start, summary, end)
        has_tool_receipt = "tool_receipt" in archive.recovery
        if has_tool_receipt:
            tool_receipt = archive.recovery["tool_receipt"]
            expected_receipt = dict(
                version=1, session_sha=end.get("session"), input_sha=start.get("input_id"),
                calls=audit.requests, sha256=audit.sdk_tool_receipt_sha,
            )
            if (audit.sdk_tool_receipt_sha is None or not isinstance(tool_receipt, Mapping)
                    or set(tool_receipt) != set(expected_receipt)
                    or not _matches(tool_receipt, **expected_receipt)):
                raise ValueError("SDK tool receipt mismatch")
            summary["sdk_tool_receipts_verified"] = True
        elif require_sdk_tool_receipts:
            raise ValueError("Missing SDK tool receipt")
    else:
        raise ValueError("Missing SDK archive")
    summary["archive_verified"] = True
    return Recording(Trial(start, summary, deepcopy(grade), True), audit)


def _counter_deltas_ms(samples: list[tuple[Any, Any, Any]]) -> tuple[int, ...] | None:
    previous = 0
    increments = []
    exceeds_one_input = False
    for counter, duration, elapsed in samples:
        if any(type(n) is not int or not 0 <= n < 2**63 for n in (counter, duration, elapsed)):
            return None
        delta = counter - previous
        if not 0 <= delta <= duration <= elapsed:
            return None
        increments.append(delta)
        previous = counter
        exceeds_one_input |= counter > duration
    # An increasing sequence of independent timings also telescopes. Withhold
    # the estimate if every raw sample fits inside its own input.
    return tuple(increments) if exceeds_one_input else None


def sdk_session_api_deltas_ms(stages: list[Trio], side: str, *, expected: tuple[str, ...],
                              recordings: list[tuple[bytes, Path, Receipt]],
                              include_failed_grades: bool = False) -> tuple[int, ...] | None:
    """Estimate SDK counter increments for one fresh, sequential session.

    Supply original (manifest, trace path, receipt) triples in input order. Only
    use for runners with a zero initial counter and no overlapping inputs. Missing
    or ambiguous measurements stay unknown. Inconsistent evidence raises. Diagnostics
    may include graded wrong answers, keeping every counter in the original sequence.
    """
    if side not in ("cc", "cherry"):
        raise ValueError("Expected a Claude SDK client")
    if len(recordings) != len(stages):
        return None
    score = session_completion(stages, side, expected=expected)
    if score is None or (not score and include_failed_grades is not True):
        return None
    if not score and not all(_intact_stage(getattr(stage, side)) for stage in stages):
        return None
    samples = []
    for stage, (data, path, receipt) in zip(stages, recordings, strict=True):
        trial = getattr(stage, side)
        start = json.loads(data)
        if (not isinstance(start, dict) or start.keys() != trial.start.keys()
                or any(not _same(start[k], v) for k, v in trial.start.items())):
            raise ValueError("SDK timing manifest mismatch")
        _, end = _checked_end(side, data, path, receipt, start["input_id"])
        if (not _matches(end, session=trial.run["session_digest"], status="completed",
                         subtype="success", outcome="completed")
                or end.get("api_status") is not None or trial.run.get("api_status") is not None
                or (side == "cherry" and end.get("facts") != trial.run["facts"])):
            raise ValueError("SDK timing result mismatch")
        samples.append((end.get("api_ms"), end.get("duration_ms"), end.get("elapsed_ms")))
    return _counter_deltas_ms(samples)
