"""Compatibility import. The implementation moved to ``oi_core.engine.context_prep``.

The engine reads the domain's notes and weights through the capability
door instead of importing them directly.
"""
from __future__ import annotations

from oi_core.context._core import (
    CONTEXT_WINDOW_BLOCKING_RATIO,
    CONTEXT_WINDOW_WARNING_RATIO,
    SUMMARY_PREFIX,
    CompactionError,
    context_window_grade,
    summary_budget_chars,
)
from oi_core.contracts import ProtocolError, RunStatus
from oi_core.engine.context_prep import ContextPrepMixin
from oi_core.engine.hooks import CompactHookContext

__all__ = [
    "CONTEXT_WINDOW_BLOCKING_RATIO",
    "CONTEXT_WINDOW_WARNING_RATIO",
    "SUMMARY_PREFIX",
    "CompactHookContext",
    "CompactionError",
    "ContextPrepMixin",
    "ProtocolError",
    "RunStatus",
    "context_window_grade",
    "summary_budget_chars",
]
