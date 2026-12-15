"""Compatibility import. The implementation moved to ``oi_core.policy``.

This package stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.policy`` directly.
"""
from __future__ import annotations

from oi_core.policy import (
    AllowAllPolicy,
    ApprovalGrant,
    CapabilityPolicy,
    DenyRule,
    PolicyAction,
    PolicyDecision,
    PolicyRequest,
    ToolPolicy,
    arguments_digest,
    command_matches,
    command_variants,
    command_variants_for_request,
    default_deny_rules,
    deny_rule_from_expression,
)

__all__ = [
    "AllowAllPolicy",
    "ApprovalGrant",
    "CapabilityPolicy",
    "DenyRule",
    "PolicyAction",
    "PolicyDecision",
    "PolicyRequest",
    "ToolPolicy",
    "arguments_digest",
    "command_matches",
    "command_variants",
    "command_variants_for_request",
    "default_deny_rules",
    "deny_rule_from_expression",
]
