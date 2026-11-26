"""Compatibility import. The implementation moved to ``oi_core.model_limits``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.model_limits`` directly.
"""
from __future__ import annotations

from oi_core.model_limits import (
    FALLBACK_CONTEXT_WINDOW_TOKENS,
    _CACHE,
    _catalog_value,
    _positive_int,
    detect_context_window,
    resolve_context_window,
)

__all__ = [
    "FALLBACK_CONTEXT_WINDOW_TOKENS",
    "_CACHE",
    "_catalog_value",
    "_positive_int",
    "detect_context_window",
    "resolve_context_window",
]
