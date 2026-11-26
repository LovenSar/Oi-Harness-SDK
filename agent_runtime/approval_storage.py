"""Compatibility import. The implementation moved to ``oi_core.approval_storage``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.approval_storage`` directly.
"""
from __future__ import annotations

from oi_core.approval_storage import (
    ApprovalStorageMixin,
)

__all__ = [
    "ApprovalStorageMixin",
]
