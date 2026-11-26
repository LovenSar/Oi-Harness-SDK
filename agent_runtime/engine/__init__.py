"""Compatibility import. The implementation moved to ``oi_core.engine``.

This package stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.engine`` directly.
"""
from __future__ import annotations

from oi_core.engine import (
    AgentRuntime,
    ContextualModelAdapter,
    RuntimeHooks,
)

__all__ = [
    "AgentRuntime",
    "ContextualModelAdapter",
    "RuntimeHooks",
]
