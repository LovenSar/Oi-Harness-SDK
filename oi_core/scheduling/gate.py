"""Expiry, missed durable jobs, and the remote-trigger gate.

The gate reads a policy capability set. It does not change policy decisions.
Remote triggers stay off unless the caller enables them.
"""
from __future__ import annotations

from typing import Any

from .jobs import CronJob


def is_due(job: CronJob, now: float) -> bool:
    if job.expire_at is not None and now >= job.expire_at:
        return False
    if job.next_run_at is None:
        return False
    return now >= job.next_run_at


def scan_missed(jobs: list[CronJob], now: float) -> list[dict[str, Any]]:
    """Durable jobs whose next run is already behind ``now`` and not expired."""
    missed: list[dict[str, Any]] = []
    for job in jobs:
        if not job.durable or job.next_run_at is None:
            continue
        if job.expire_at is not None and now >= job.expire_at:
            continue
        if job.next_run_at < now:
            missed.append({
                "job_id": job.job_id,
                "status": "missed",
                "next_run_at": job.next_run_at,
            })
    return missed


def remote_trigger_allowed(*, enabled: bool = False, policy: Any = None,
                           capability: str = "cron.remote") -> bool:
    """Refuse remote fires unless the feature is on and the capability is held."""
    if not enabled or policy is None:
        return False
    caps = getattr(policy, "capabilities", None)
    if not caps:
        return False
    return capability in caps
