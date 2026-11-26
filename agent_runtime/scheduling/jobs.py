"""Compatibility import. The implementation moved to ``oi_core.scheduling.jobs``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.scheduling.jobs`` directly.
"""
from __future__ import annotations

from oi_core.scheduling.jobs import (
    CronJob,
    load_jobs,
    save_jobs,
)

__all__ = [
    "CronJob",
    "load_jobs",
    "save_jobs",
]
