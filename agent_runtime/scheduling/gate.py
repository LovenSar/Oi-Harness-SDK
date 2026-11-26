"""Compatibility import. The implementation moved to ``oi_core.scheduling.gate``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.scheduling.gate`` directly.
"""
from __future__ import annotations

from oi_core.scheduling.gate import (
    is_due,
    remote_trigger_allowed,
    scan_missed,
)

__all__ = [
    "is_due",
    "remote_trigger_allowed",
    "scan_missed",
]
