"""File-lock dedupe and proportional jitter for one schedule fire.

The lock is ``SessionLeaseRegistry``. This module does not change lease semantics.
"""
from __future__ import annotations

from typing import Callable

from ..resources.leases import SessionLeaseRegistry


def claim_job(root, job_id: str, *,
              registry_factory: Callable = SessionLeaseRegistry):
    """Return ``(registry, acquired)``. A second holder of the same id loses."""
    registry = registry_factory(root)
    return registry, bool(registry.try_acquire("cron:" + str(job_id)))


def jitter_delay(interval: float, ratio: float,
                 rng: Callable[[], float]) -> float:
    """Delay in ``[interval - interval*ratio, interval + interval*ratio]``."""
    base = float(interval)
    spread = float(ratio)
    if base < 0 or spread < 0:
        raise ValueError("interval and ratio must be non-negative")
    span = base * spread
    unit = float(rng())
    if unit < 0:
        unit = 0.0
    if unit > 1:
        unit = 1.0
    delay = base + (unit * 2.0 * span - span)
    low = base - span
    high = base + span
    if delay < low:
        return low
    if delay > high:
        return high
    return delay
