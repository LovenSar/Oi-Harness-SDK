"""Compatibility import. The implementation moved to ``oi_core.observability``.

This package stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.observability`` directly.
"""
from __future__ import annotations

from oi_core.observability import (
    RuntimeEvent,
    EventLogMixin,
)

__all__ = [
    "RuntimeEvent",
    "EventLogMixin",
]
