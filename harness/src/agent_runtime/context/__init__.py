"""Compatibility import. The implementation moved to ``oi_core.context``.

This package stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.context`` directly.
"""
from __future__ import annotations

from oi_core.context import (
    DEFAULT_AUTO_COMPACT_RATIO,
    MICRO_COMPACT_CLEARED,
    SUMMARY_BUDGET_RATIO,
    SUMMARY_PREFIX,
    CompactionError,
    LlmAutoCompactor,
    OverflowRecovery,
    compact_messages,
    compact_messages_to_fit,
    maybe_auto_compact_messages,
    micro_compact_messages,
    summary_budget_chars,
)

__all__ = [
    "DEFAULT_AUTO_COMPACT_RATIO",
    "MICRO_COMPACT_CLEARED",
    "SUMMARY_BUDGET_RATIO",
    "SUMMARY_PREFIX",
    "CompactionError",
    "LlmAutoCompactor",
    "OverflowRecovery",
    "compact_messages",
    "compact_messages_to_fit",
    "maybe_auto_compact_messages",
    "micro_compact_messages",
    "summary_budget_chars",
]
