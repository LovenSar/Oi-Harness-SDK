"""Compatibility import. The implementation moved to ``oi_core.engine.runtime``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.engine.runtime`` directly.
"""
from __future__ import annotations

from oi_core.engine.runtime import (
    AgentRuntime,
    _default_uuid_factory,
)

__all__ = [
    "AgentRuntime",
    "_default_uuid_factory",
]
