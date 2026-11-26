"""Compatibility import. The implementation moved to ``oi_core.engine.tools``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.engine.tools`` directly.
"""
from __future__ import annotations

from oi_core.engine.tools import (
    ToolExecutionMixin,
    _ScopedCancel,
    _plain_hook_context,
)

__all__ = [
    "ToolExecutionMixin",
    "_ScopedCancel",
    "_plain_hook_context",
]
