"""Compatibility import. The implementation moved to ``oi_core.orchestration.scratchpad``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.orchestration.scratchpad`` directly.
"""
from __future__ import annotations

from oi_core.orchestration.scratchpad import (
    MAX_CHARS,
    Scratchpad,
    _segment,
    _session_name,
)

__all__ = [
    "MAX_CHARS",
    "Scratchpad",
    "_segment",
    "_session_name",
]
