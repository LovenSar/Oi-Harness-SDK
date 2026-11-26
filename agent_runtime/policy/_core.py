"""Compatibility import. The implementation moved to ``oi_core.policy._core``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.policy._core`` directly.
"""
from __future__ import annotations

from oi_core.policy._core import (
    AllowAllPolicy,
    ApprovalGrant,
    CapabilityPolicy,
    PolicyAction,
    PolicyDecision,
    PolicyRequest,
    ToolPolicy,
    arguments_digest,
    matched_deny,
    spec_is_scheduling_read_only,
)

__all__ = [
    "AllowAllPolicy",
    "ApprovalGrant",
    "CapabilityPolicy",
    "PolicyAction",
    "PolicyDecision",
    "PolicyRequest",
    "ToolPolicy",
    "arguments_digest",
    "matched_deny",
    "spec_is_scheduling_read_only",
]
