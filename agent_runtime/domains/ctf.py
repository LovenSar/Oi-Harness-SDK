"""Compatibility import. The CTF provider adapters moved to ``adapters.ctf.provider``.

This module stays so existing imports keep working while the adapter owns the
code.  New code should import ``adapters.ctf.provider`` directly.
"""
from __future__ import annotations

from adapters.ctf.provider import (
    CTFModelAdapter,
    CTFToolExecutor,
    PlatformVerifier,
    platform_decision,
    receipt_is_correct,
)

__all__ = [
    "CTFModelAdapter",
    "CTFToolExecutor",
    "PlatformVerifier",
    "platform_decision",
    "receipt_is_correct",
]
