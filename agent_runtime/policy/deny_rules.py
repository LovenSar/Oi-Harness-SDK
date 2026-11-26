"""Compatibility import. The implementation moved to ``oi_core.policy.deny_rules``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.policy.deny_rules`` directly.
"""
from __future__ import annotations

from oi_core.policy.deny_rules import (
    DenyRule,
    _EXPRESSION,
    _literal,
    _scan,
    command_matches,
    command_text,
    deny_rule_from_expression,
    freeze_deny_rules,
    matching_deny,
)

__all__ = [
    "DenyRule",
    "_EXPRESSION",
    "_literal",
    "_scan",
    "command_matches",
    "command_text",
    "deny_rule_from_expression",
    "freeze_deny_rules",
    "matching_deny",
]
