"""Safe, bounded projection of the local CTF Router status snapshot."""
from __future__ import annotations

import math
import re
from collections.abc import Callable
from typing import Any

from adapters.ctf.ctf_router.contracts import (
    MAX_ACTIVE_LEASES,
    MAX_WORKER_SLOTS,
)

_LEGACY_WORKER_COUNT = 5
_WORKER_ID = re.compile(r"worker-(?:[1-9]|[1-5][0-9]|6[0-4])\Z")
_WORKER_STATES = frozenset({
    "idle", "starting", "running", "scouting", "leased", "waiting",
    "paused", "completed", "failed", "stopped", "error", "unknown",
    "reserve", "exited", "local",
})
_WORKER_MODES = frozenset({
    "reserve", "solve", "local", "scout", "synthetic_execution",
    "synthetic_backup",
})
_WORKER_SMOKE_STATES = frozenset({
    "idle", "preparing", "starting", "running", "completed", "failed",
    "cancelled", "timed_out", "not_started",
})
_WORKER_SMOKE_RUN_STATES = frozenset({
    "idle", "running", "completed", "failed", "cancelled", "timed_out",
})
_WORKER_SMOKE_ROLES = frozenset({"synthetic_execution", "synthetic_backup"})
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_:-]{0,79}\Z")
_MAX_SAFE_NUMBER = 1_000_000_000_000
_SOURCE = "local_chat_router.read_status"


def _safe_id(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 80:
        return None
    value = value.strip()
    return value if _SAFE_ID.fullmatch(value) else None


def _safe_integer(value: Any, *, minimum: int = 0,
                  maximum: int = _MAX_SAFE_NUMBER) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if minimum <= value <= maximum else None


def _safe_seconds(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(number) or not 0 <= number <= _MAX_SAFE_NUMBER:
        return None
    return round(number, 3)


def _slot(worker_id: str, state: str) -> dict[str, Any]:
    return {
        "worker_id": worker_id,
        "state": state,
        "role": None,
        "challenge_code": None,
        "intent_id": None,
        "alive": None,
        "pid": None,
        "elapsed_seconds": None,
        "work_seconds": None,
        "context_tokens": None,
        "summary": {},
    }


def _worker_ids_and_map(raw_workers: Any, declared_count: Any = None
                        ) -> tuple[list[str], dict[str, dict[str, Any]]]:
    by_id: dict[str, dict[str, Any]] = {}
    highest = 0
    if isinstance(raw_workers, list):
        for item in raw_workers:
            if not isinstance(item, dict):
                continue
            worker_id = item.get("worker_id")
            if not isinstance(worker_id, str) or not _WORKER_ID.fullmatch(worker_id):
                continue
            if worker_id in by_id:
                continue
            by_id[worker_id] = item
            highest = max(highest, int(worker_id.removeprefix("worker-")))

    declared = _safe_integer(declared_count, minimum=1,
                             maximum=MAX_WORKER_SLOTS)
    # A legacy snapshot without max_workers represented a five-slot pool.
    # Higher observed Worker ids still reveal a larger pool and are retained.
    count = max(declared or _LEGACY_WORKER_COUNT, highest)
    count = min(MAX_WORKER_SLOTS, max(1, count))
    return [f"worker-{index}" for index in range(1, count + 1)], by_id


def _empty_view(status: str, reason: str, slot_state: str) -> dict[str, Any]:
    return {
        "status": status,
        "reason": reason,
        "source": _SOURCE,
        "age_seconds": None,
        "active_leases": None,
        "lease_limit": None,
        "tick": None,
        "max_workers": _LEGACY_WORKER_COUNT,
        "workers": [_slot(f"worker-{index}", slot_state)
                    for index in range(1, _LEGACY_WORKER_COUNT + 1)],
    }


def _project_worker_smoke(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Project the offline fixture without exposing its internal evidence."""
    raw_status = snapshot.get("state")
    normalized_status = (raw_status.strip().lower()
                         if isinstance(raw_status, str) and len(raw_status) <= 32
                         else "")
    status = (normalized_status if normalized_status in _WORKER_SMOKE_RUN_STATES
              else "unavailable")

    raw_workers = snapshot.get("workers")
    has_worker_list = isinstance(raw_workers, list)
    worker_ids, by_id = _worker_ids_and_map(
        raw_workers, _LEGACY_WORKER_COUNT)
    worker_ids = [worker_id for worker_id in worker_ids
                  if int(worker_id.removeprefix("worker-")) <= _LEGACY_WORKER_COUNT]

    workers: list[dict[str, Any]] = []
    for worker_id in worker_ids:
        raw = by_id.get(worker_id)
        if raw is None:
            workers.append(_slot(worker_id, "not_started"))
            continue

        raw_state = raw.get("state")
        normalized_state = (raw_state.strip().lower()
                            if isinstance(raw_state, str) and len(raw_state) <= 32
                            else "")
        slot_state = (normalized_state if normalized_state in _WORKER_SMOKE_STATES
                      else "unknown")
        projected = _slot(worker_id, slot_state)
        mode = raw.get("mode")
        projected["role"] = (mode if isinstance(mode, str)
                             and mode in _WORKER_SMOKE_ROLES else None)
        projected["challenge_code"] = _safe_id(raw.get("challenge_code"))
        projected["intent_id"] = _safe_id(raw.get("intent_id"))
        projected["alive"] = raw.get("alive") if isinstance(raw.get("alive"), bool) else None
        projected["pid"] = _safe_integer(raw.get("pid"), maximum=(1 << 31) - 1)
        projected["elapsed_seconds"] = _safe_seconds(raw.get("elapsed_seconds"))
        # The fixture has no Router work-time, token, or lease accounting.
        projected["context_tokens"] = None
        raw_summary = raw.get("summary")
        if isinstance(raw_summary, dict):
            projected["summary"] = {
                key: number
                for key in ("attempts", "tool_calls")
                if (number := _safe_integer(raw_summary.get(key))) is not None
            }
        workers.append(projected)

    return {
        "status": status,
        "reason": None,
        "source": "worker_smoke",
        "age_seconds": None,
        "active_leases": None,
        "lease_limit": None,
        "tick": None,
        "max_workers": _LEGACY_WORKER_COUNT,
        "workers": workers,
    }


def _router_status(snapshot: dict[str, Any]) -> tuple[str, str | None]:
    reason = snapshot.get("reason")
    reason = reason if isinstance(reason, str) else ""
    if snapshot.get("running") is True:
        return "running", None
    if reason == "router_status_stale":
        return "stale", reason
    if reason in {"router_stopped", "router_halted"}:
        return "stopped", reason
    if reason in {
        "router_status_missing", "watchdog_starting", "watchdog_recovering",
    }:
        return "unavailable", reason
    return "unavailable", "status_unavailable"


def project_worker_slots(snapshot: Any) -> dict[str, Any]:
    """Return approved scalar telemetry and up to 64 bounded Worker slots."""
    if not isinstance(snapshot, dict):
        return _empty_view("unavailable", "invalid_snapshot", "unavailable")
    if snapshot.get("source") == "worker_smoke":
        return _project_worker_smoke(snapshot)

    status, reason = _router_status(snapshot)
    workers_value = snapshot.get("workers")
    has_worker_list = isinstance(workers_value, list)
    if status == "unavailable" and reason == "router_status_missing":
        missing_state = "no_snapshot"
    elif not has_worker_list:
        missing_state = "unavailable"
    else:
        missing_state = "missing"

    worker_ids, by_id = _worker_ids_and_map(
        workers_value, snapshot.get("max_workers"))

    workers: list[dict[str, Any]] = []
    for worker_id in worker_ids:
        raw = by_id.get(worker_id)
        if raw is None:
            workers.append(_slot(worker_id, missing_state))
            continue

        raw_state = raw.get("state")
        normalized_state = (raw_state.strip().lower()
                            if isinstance(raw_state, str) and len(raw_state) <= 32
                            else "")
        slot_state = normalized_state if normalized_state in _WORKER_STATES else "unknown"
        projected = _slot(worker_id, slot_state)
        role = _safe_id(raw.get("role"))
        if role is None:
            mode = _safe_id(raw.get("mode"))
            role = mode if mode in _WORKER_MODES else None
        projected["role"] = role
        for field in ("challenge_code", "intent_id"):
            projected[field] = _safe_id(raw.get(field))
        projected["alive"] = raw.get("alive") if isinstance(raw.get("alive"), bool) else None
        projected["pid"] = _safe_integer(raw.get("pid"), maximum=(1 << 31) - 1)
        projected["elapsed_seconds"] = _safe_seconds(raw.get("elapsed_seconds"))
        projected["work_seconds"] = _safe_seconds(raw.get("work_seconds"))
        projected["context_tokens"] = _safe_integer(raw.get("context_tokens"))

        raw_summary = raw.get("summary")
        if isinstance(raw_summary, dict):
            summary = {
                key: number
                for key in ("attempts", "tool_calls")
                if (number := _safe_integer(raw_summary.get(key))) is not None
            }
            projected["summary"] = summary
        workers.append(projected)

    age_seconds = _safe_seconds(snapshot.get("age_seconds"))
    tick = _safe_integer(snapshot.get("tick"))
    active_leases = _safe_integer(snapshot.get("active_leases"), maximum=MAX_ACTIVE_LEASES)
    lease_limit = _safe_integer(
        snapshot.get("active_slots"), minimum=1, maximum=MAX_ACTIVE_LEASES)
    if lease_limit is None:
        lease_limit = _safe_integer(
            snapshot.get("lease_limit"), minimum=1, maximum=MAX_ACTIVE_LEASES)

    return {
        "status": status,
        "reason": reason,
        "source": _SOURCE,
        "age_seconds": age_seconds,
        "active_leases": active_leases,
        "lease_limit": lease_limit,
        "tick": tick,
        "max_workers": len(worker_ids),
        "workers": workers,
    }


def read_worker_slots(status_source: Callable[[], Any] | None = None) -> dict[str, Any]:
    """Read through the existing read-only interface, then immediately project."""
    if status_source is None:
        from ..local_chat_router import read_status

        status_source = read_status
    try:
        snapshot = status_source()
    except Exception:
        return _empty_view("unavailable", "status_read_failed", "unavailable")
    return project_worker_slots(snapshot)


__all__ = ["project_worker_slots", "read_worker_slots"]
