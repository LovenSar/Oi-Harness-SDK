"""Compatibility import. The implementation moved to ``oi_core.engine.loop``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.engine.loop`` directly.
"""
from __future__ import annotations

from oi_core.engine.loop import (
    ANSWER_PREVIEW,
    MICRO_COMPACT_IDLE_SECS,
    MICRO_COMPACT_KEEP_RECENT,
    MICRO_COMPACT_MIN_CHARS,
    MODEL_REASONING_PREVIEW,
    MODEL_TEXT_PREVIEW,
    RunLoopMixin,
    TOOL_ARGUMENT_PREVIEW,
    TOOL_OUTPUT_PREVIEW,
    _MAX_OUTPUT_CONTINUATIONS,
    _OUTPUT_CONTINUATION_PROMPT,
    _OUTPUT_TRUNCATION_REASONS,
    _emit_budget_warn,
    _latest_user_text,
    _micro_idle_expired,
    _output_truncated,
    _preview,
    _preview_arguments,
    _raised_output_limit,
    _runtime_monotonic,
    _stop_hook_blocks,
    _stop_hook_feedback,
)

__all__ = [
    "ANSWER_PREVIEW",
    "MICRO_COMPACT_IDLE_SECS",
    "MICRO_COMPACT_KEEP_RECENT",
    "MICRO_COMPACT_MIN_CHARS",
    "MODEL_REASONING_PREVIEW",
    "MODEL_TEXT_PREVIEW",
    "RunLoopMixin",
    "TOOL_ARGUMENT_PREVIEW",
    "TOOL_OUTPUT_PREVIEW",
    "_MAX_OUTPUT_CONTINUATIONS",
    "_OUTPUT_CONTINUATION_PROMPT",
    "_OUTPUT_TRUNCATION_REASONS",
    "_emit_budget_warn",
    "_latest_user_text",
    "_micro_idle_expired",
    "_output_truncated",
    "_preview",
    "_preview_arguments",
    "_raised_output_limit",
    "_runtime_monotonic",
    "_stop_hook_blocks",
    "_stop_hook_feedback",
]
