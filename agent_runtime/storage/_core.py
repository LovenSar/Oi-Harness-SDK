"""Compatibility import. The implementation moved to ``oi_core.storage._core``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.storage._core`` directly.
"""
from __future__ import annotations

from oi_core.storage._core import (
    SCHEMA_VERSION,
    SQLiteRuntimeStore,
)

__all__ = [
    "SCHEMA_VERSION",
    "SQLiteRuntimeStore",
]
