"""Compatibility import. The implementation moved to ``oi_core.task_storage``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.task_storage`` directly.
"""
from __future__ import annotations

from oi_core.task_storage import (
    TASK_STATUSES,
    TERMINAL_TASK_STATUSES,
    TaskStorageMixin,
)

__all__ = [
    "TASK_STATUSES",
    "TERMINAL_TASK_STATUSES",
    "TaskStorageMixin",
]
