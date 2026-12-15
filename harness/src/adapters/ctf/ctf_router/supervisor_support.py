"""Stateless helpers for the CTF router main loop.

These functions take explicit inputs and own no router state. The tick state
machine, lease/handle ownership, and decision ordering stay in
``supervisor.py`` so a single component still owns the lifecycle invariants.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import replace
from typing import Any, Callable, Iterable, Mapping, MutableSequence

from oi_core.storage_common import read_json_file, safe_float, safe_int

from adapters.ctf.ctf_router.board import RouterBoard
from adapters.ctf.ctf_router.contracts import BoardError, DEFAULT_LEASE_TTL_SECONDS, WorkerReport

NOT_RUNNING_RE = re.compile(
    r"\bnot\s+(?:running|started|active)\b|\balready\s+(?:stopped|closed)\b",
    re.IGNORECASE)
CAPACITY_LIMIT_RES = (
    re.compile(r"max(?:imum)?\s+(?:active|concurrent)[^0-9]{0,60}(\d{1,2})",
               re.IGNORECASE),
    re.compile(r"(?:active|concurrent)[^0-9]{0,60}(?:limit|max)[^0-9]{0,20}(\d{1,2})",
               re.IGNORECASE),
    re.compile(r"(?:limit|max)[^0-9]{0,20}(\d{1,2})\s*(?:active|concurrent)",
               re.IGNORECASE),
)


def capacity_limit(message: str) -> int | None:
    """Extract the platform's active-instance limit from a capacity error.

    The platform rejects the fourth concurrent start with a message such as
    ``max active challenge instances reached (3)``. Some deployments allow
    only one or two slots, so the router must read the number instead of
    assuming the default of three.
    """
    text = str(message or "")
    for pattern in CAPACITY_LIMIT_RES:
        match = pattern.search(text)
        if match:
            try:
                value = int(match.group(1))
            except (TypeError, ValueError):
                continue
            if 1 <= value <= 16:
                return value
    return None


def container_maybe_running(challenge) -> bool:
    """Whether the board still believes a container may need closing."""
    if str(challenge.container_status or "").lower() == "stopped":
        return False
    return bool(challenge.container_addr) or str(
        challenge.container_status or "").lower() in {"available", "pending"}


def handoff_intent_fields(dossier, number: int) -> tuple[str, str]:
    """Pick the replacement hypothesis and a distinct intent signature."""
    open_questions = [item for item in dossier.open_questions
                      if str(item or "").strip()]
    hypothesis = (open_questions[0] if open_questions
                  else "try an alternate entry point and technique")
    digest = hashlib.sha256(
        f"{dossier.challenge_code}\0{number}\0{hypothesis}"
        .encode("utf-8", "replace")).hexdigest()[:10]
    return hypothesis, f"handoff:{dossier.challenge_code}:{number}:{digest}"


def close_recorded(events: Iterable[Mapping[str, Any]],
                   challenge_code: str) -> bool:
    """True when a durable platform-close receipt exists for the challenge."""
    for event in events:
        payload = event.get("payload") or {}
        if (payload.get("challenge_code") == challenge_code
                and payload.get("ok") is True):
            return True
    return False


def handoff_recorded(events: Iterable[Mapping[str, Any]],
                     challenge_code: str) -> bool:
    """True when a handoff event exists, including after a restart."""
    for event in events:
        if (event.get("payload") or {}).get("challenge_code") == challenge_code:
            return True
    return False


def lease_seconds(scheduler, challenge) -> float:
    """Lease lifetime for one challenge; long enough for its work budget."""
    seconds = float(scheduler.budget_for(challenge))
    return max(DEFAULT_LEASE_TTL_SECONDS, seconds + 300.0)


def challenge_metadata(platform, challenge) -> dict[str, Any]:
    """Minimal task material a worker can use without a platform token."""
    raw: Mapping[str, Any] = {}
    getter = getattr(platform, "challenge_metadata", None)
    if callable(getter):
        try:
            value = getter(challenge.code)
            if isinstance(value, Mapping):
                raw = value
        except Exception:
            raw = {}
    questions = raw.get("questions")
    attachments = raw.get("attachments")
    return {
        "code": challenge.code,
        "name": str(raw.get("name") or ""),
        "category": str(raw.get("category") or ""),
        "description": str(raw.get("description") or challenge.description or ""),
        "difficulty": challenge.difficulty,
        "points": int(challenge.points),
        "flag_count": int(challenge.flag_count),
        "correct_flags": int(challenge.correct_flags),
        "solves_count": raw.get("solves_count", raw.get("solve_count")),
        "container_status": challenge.container_status,
        "container_addr": challenge.container_addr,
        "questions": list(questions) if isinstance(questions, list) else [],
        "attachments": list(attachments) if isinstance(attachments, list) else [],
    }


def store_report_facts(board: RouterBoard, code: str, worker_id: str,
                       intent_id: str, report: WorkerReport,
                       emit: Callable[[str, Mapping[str, Any]], Any]) -> int:
    """Insert unseen report facts under stable ids; return the number added."""
    known_ids = {fact.fact_id for fact in board.facts(code)}
    added = 0
    for index, fact in enumerate(report.facts):
        fact = replace(fact, challenge_code=code, source_worker=worker_id)
        if not fact.fact_id:
            digest = hashlib.sha256(
                f"{worker_id}\0{intent_id}\0{index}\0{fact.statement}"
                .encode("utf-8", "replace")).hexdigest()[:12]
            fact = replace(fact, fact_id=f"worker:{worker_id}:{digest}")
        if fact.fact_id in known_ids:
            continue
        try:
            board.add_fact(fact)
        except BoardError as exc:
            emit("fact_failed", {"challenge_code": code, "fact_id": fact.fact_id,
                                 "reason": str(exc)[:200]})
            continue
        known_ids.add(fact.fact_id)
        added += 1
    return added


def queue_report_flags(pending: MutableSequence[Any],
                       report: WorkerReport) -> int:
    """Append unseen flag candidates to the pending list; return added count."""
    seen = {(item.value, item.question_id, item.evidence_ref)
            for item in pending}
    added = 0
    for candidate in report.flags:
        key = (candidate.value, candidate.question_id, candidate.evidence_ref)
        if key in seen:
            continue
        pending.append(candidate)
        seen.add(key)
        added += 1
    return added


def add_artifacts(artifacts: set[str], report: WorkerReport) -> None:
    """Record report artifact references for the evidence gate."""
    for artifact in report.artifacts:
        if artifact:
            artifacts.add(str(artifact))


__all__ = [
    "NOT_RUNNING_RE", "add_artifacts", "capacity_limit", "challenge_metadata",
    "close_recorded", "container_maybe_running", "handoff_intent_fields",
    "handoff_recorded", "lease_seconds", "queue_report_flags",
    "read_json_file", "safe_float", "safe_int", "store_report_facts",
]
