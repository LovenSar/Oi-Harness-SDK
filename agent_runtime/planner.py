"""Compatibility import. The implementation moved to ``oi_core.planner``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.planner`` directly.
"""
from __future__ import annotations

from oi_core.planner import (
    HINTS,
    REPLAN_FAILURE_COUNT,
    REPLAN_MAX_COUNT,
    REPLAN_MIN_GAP,
    REPLAN_STAGNATION_TURNS,
    _task_text,
    format_plan,
    initial_plan,
    should_replan,
    weakness_hint,
)

__all__ = [
    "HINTS",
    "REPLAN_FAILURE_COUNT",
    "REPLAN_MAX_COUNT",
    "REPLAN_MIN_GAP",
    "REPLAN_STAGNATION_TURNS",
    "_task_text",
    "format_plan",
    "initial_plan",
    "should_replan",
    "weakness_hint",
]
