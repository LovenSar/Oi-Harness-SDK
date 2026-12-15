"""Compatibility import. The implementation moved to ``oi_core.errors``.

This module stays so existing imports keep working while the kernel owns the
code.  New code should import ``oi_core.errors`` directly.
"""
from __future__ import annotations

from oi_core.errors import (
    ModelErrorKind,
    ModelRequestError,
)

__all__ = [
    "ModelErrorKind",
    "ModelRequestError",
]
