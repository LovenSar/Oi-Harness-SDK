"""Reconcile one isolated input with its sealed events and independent host archive.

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

from .comparison import Trial, _digest, _same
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


def verify_recording(*, client: str, manifest: bytes, path: Path, receipt: Receipt,
                     run: Mapping, grade: Mapping | None, archive: JournalEnd | SdkArchive) -> Recording:
    """Validate before constructing a Trial. An invalid recording is not a failed grade."""
    start = json.loads(manifest)
    summary = deepcopy(dict(run))
    status = summary.get("status")
    if (client not in ("oi", "cc", "cherry") or not isinstance(start, dict)
            or start.get("side") != client or "sequence" in start or "initial_workspace" in start
            or not isinstance(start.get("model"), str) or not start["model"].strip()
            or not _matches(summary, verified=True, model=[start["model"]])
            or not isinstance(status, str) or not status.strip()):
        raise ValueError("Invalid single-input manifest or summary")
    uid = start.get("input_id")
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
    end = json.loads(last)
    if client == "oi":
        if (not isinstance(archive, JournalEnd) or not _digest(archive.run_sha)
                or archive.status != status or not _matches(end, run=archive.run_sha, status=_enum(status))):
            raise ValueError("OI journal mismatch")
    elif isinstance(archive, SdkArchive):
        _check_sdk(archive, start, summary, end)
    else:
        raise ValueError("Missing SDK archive")
    summary["archive_verified"] = True
    return Recording(Trial(start, summary, deepcopy(grade), True), audit)
