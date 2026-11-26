"""Compatibility import. The implementation moved to ``oi_core.task_driver``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.task_driver`` directly.
"""
from __future__ import annotations

from oi_core.task_driver import (
    TaskAdapter,
    TaskDriver,
    TurnDecision,
    checkpoint_document,
)

__all__ = [
    "TaskAdapter",
    "TaskDriver",
    "TurnDecision",
    "checkpoint_document",
]
