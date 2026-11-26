"""Compatibility import. The implementation moved to ``oi_core.resources.spill``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.resources.spill`` directly.
"""
from __future__ import annotations

from oi_core.resources.spill import (
    spill_output,
)

__all__ = [
    "spill_output",
]
