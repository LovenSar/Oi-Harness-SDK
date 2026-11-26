"""Compatibility import. The implementation moved to ``oi_core.process_lifetime``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.process_lifetime`` directly.
"""
from __future__ import annotations

from oi_core.process_lifetime import (
    WINDOWS_SHELL_GATE,
    WindowsProcessJob,
    _BasicLimits,
    _ExtendedLimits,
    _IoCounters,
)

__all__ = [
    "WINDOWS_SHELL_GATE",
    "WindowsProcessJob",
    "_BasicLimits",
    "_ExtendedLimits",
    "_IoCounters",
]
