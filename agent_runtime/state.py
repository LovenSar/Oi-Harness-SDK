"""Compatibility import. The implementation moved to ``oi_core.state``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.state`` directly.
"""
from __future__ import annotations

from oi_core.state import (
    PlanStep,
    RuntimeState,
    _phase,
    _pre_plan_mode,
)

__all__ = [
    "PlanStep",
    "RuntimeState",
    "_phase",
    "_pre_plan_mode",
]
