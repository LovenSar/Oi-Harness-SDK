"""Compatibility import. The implementation moved to ``oi_core.storage_common``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.storage_common`` directly.
"""
from __future__ import annotations

from oi_core.storage_common import (
    DomainEventConflict,
    RequestIdConflict,
    RuntimeStoreError,
    encode_json,
)

__all__ = [
    "DomainEventConflict",
    "RequestIdConflict",
    "RuntimeStoreError",
    "encode_json",
]
