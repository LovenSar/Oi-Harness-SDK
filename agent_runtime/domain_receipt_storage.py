"""Compatibility import. The implementation moved to ``oi_core.domain_receipt_storage``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.domain_receipt_storage`` directly.
"""
from __future__ import annotations

from oi_core.domain_receipt_storage import (
    DomainReceiptStorageMixin,
    _FINAL_INVOCATION_STATES,
    _RECEIPT_STATUSES,
)

__all__ = [
    "DomainReceiptStorageMixin",
    "_FINAL_INVOCATION_STATES",
    "_RECEIPT_STATUSES",
]
