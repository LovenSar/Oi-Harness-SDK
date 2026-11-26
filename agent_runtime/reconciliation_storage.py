"""Compatibility import. The implementation moved to ``oi_core.reconciliation_storage``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.reconciliation_storage`` directly.
"""
from __future__ import annotations

from oi_core.reconciliation_storage import (
    ReconciliationStorageMixin,
)

__all__ = [
    "ReconciliationStorageMixin",
]
