"""Compatibility import. The implementation moved to ``oi_core.engine.adapters``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.engine.adapters`` directly.
"""
from __future__ import annotations

from oi_core.engine.adapters import (
    ContextualModelAdapter,
    ModelAdapter,
    RuntimeHooks,
    RuntimeJournal,
    ToolExecutor,
    _context_output_limit,
    _estimate_request_tokens,
    _merge_hook_decision,
)

__all__ = [
    "ContextualModelAdapter",
    "ModelAdapter",
    "RuntimeHooks",
    "RuntimeJournal",
    "ToolExecutor",
    "_context_output_limit",
    "_estimate_request_tokens",
    "_merge_hook_decision",
]
