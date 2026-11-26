"""Compatibility import. The implementation moved to ``oi_core.deadlines``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.deadlines`` directly.
"""
from __future__ import annotations

from oi_core.deadlines import (
    DeadlineCancellation,
    schedule_deadline_cancellation,
)

__all__ = [
    "DeadlineCancellation",
    "schedule_deadline_cancellation",
]
