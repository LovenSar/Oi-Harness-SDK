"""Compatibility import. The implementation moved to ``oi_core.legacy``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.legacy`` directly.
"""
from __future__ import annotations

from oi_core.legacy import (
    CallbackToolExecutor,
    LegacyModelAdapter,
    _HISTORY_ARGUMENT_LIMIT,
    _HISTORY_CONTENT_LIMIT,
    _compact_history_call,
)

__all__ = [
    "CallbackToolExecutor",
    "LegacyModelAdapter",
    "_HISTORY_ARGUMENT_LIMIT",
    "_HISTORY_CONTENT_LIMIT",
    "_compact_history_call",
]
