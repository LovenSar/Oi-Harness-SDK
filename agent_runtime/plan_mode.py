"""Compatibility import. The implementation moved to ``oi_core.plan_mode``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.plan_mode`` directly.
"""
from __future__ import annotations

from oi_core.plan_mode import (
    _MODES,
    _TRUE,
    _flag,
    _plan_digest,
    apply_plan_approval,
    apply_saved_plan_phase,
    auto_gate_is_open,
    capture_pre_plan_mode,
    enter_plan,
    exit_plan,
    permission_mode,
    plan_auto_approve,
    plan_phase_enabled,
    plan_phase_skipped,
    policy_with_read_only,
    recheck_pre_plan_mode,
    request_plan_approval,
    restore_plan_phase,
)

__all__ = [
    "_MODES",
    "_TRUE",
    "_flag",
    "_plan_digest",
    "apply_plan_approval",
    "apply_saved_plan_phase",
    "auto_gate_is_open",
    "capture_pre_plan_mode",
    "enter_plan",
    "exit_plan",
    "permission_mode",
    "plan_auto_approve",
    "plan_phase_enabled",
    "plan_phase_skipped",
    "policy_with_read_only",
    "recheck_pre_plan_mode",
    "request_plan_approval",
    "restore_plan_phase",
]
