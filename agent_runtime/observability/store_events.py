"""Compatibility import. The implementation moved to ``oi_core.observability.store_events``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.observability.store_events`` directly.
"""
from __future__ import annotations

from oi_core.observability.store_events import (
    EventLogMixin,
)

__all__ = [
    "EventLogMixin",
]
