"""Compatibility import. The implementation moved to ``oi_core.resources``.

This package stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.resources`` directly.
"""
from __future__ import annotations

from oi_core.resources import (
    spill_output,
    FileVersionError,
    FileVersionManager,
    SessionLeaseRegistry,
)

__all__ = [
    "spill_output",
    "FileVersionError",
    "FileVersionManager",
    "SessionLeaseRegistry",
]
