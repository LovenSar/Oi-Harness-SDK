"""Compatibility import. The implementation moved to ``oi_core.domain_approval_storage``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.domain_approval_storage`` directly.
"""
from __future__ import annotations

from oi_core.domain_approval_storage import (
    DomainApprovalStorageMixin,
    _APPROVAL_STATUSES,
    _RUN_OUTCOMES,
    _SHA256,
)

__all__ = [
    "DomainApprovalStorageMixin",
    "_APPROVAL_STATUSES",
    "_RUN_OUTCOMES",
    "_SHA256",
]
