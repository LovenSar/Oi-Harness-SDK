"""context 功能包：提示词装配、容量估算、压缩和溢出恢复的公开入口。"""
from __future__ import annotations

from ._core import (
    DEFAULT_AUTO_COMPACT_RATIO,
    MICRO_COMPACT_CLEARED,
    SUMMARY_BUDGET_RATIO,
    SUMMARY_PREFIX,
    CompactionError,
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
    "OverflowRecovery",
    "compact_messages",
    "compact_messages_to_fit",
    "maybe_auto_compact_messages",
    "micro_compact_messages",
    "summary_budget_chars",
]
