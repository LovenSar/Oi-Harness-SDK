"""Compatibility import. The implementation moved to ``oi_core.storage.message_ledger``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.storage.message_ledger`` directly.
"""
from __future__ import annotations

from oi_core.storage.message_ledger import (
    MessageLedgerMixin,
    _basename,
    _invocation_state,
)

__all__ = [
    "MessageLedgerMixin",
    "_basename",
    "_invocation_state",
]
