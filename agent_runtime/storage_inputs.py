"""Compatibility import. The implementation moved to ``oi_core.storage_inputs``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.storage_inputs`` directly.
"""
from __future__ import annotations

from oi_core.storage_inputs import (
    SessionInputStorageMixin,
)

__all__ = [
    "SessionInputStorageMixin",
]
