"""Compatibility import. The implementation moved to ``oi_core.resources.leases``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.resources.leases`` directly.
"""
from __future__ import annotations

from oi_core.resources.leases import (
    SessionLeaseRegistry,
)

__all__ = [
    "SessionLeaseRegistry",
]
