"""Compatibility import. The implementation moved to ``oi_core.extensions.mcp_lifecycle``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.extensions.mcp_lifecycle`` directly.
"""
from __future__ import annotations

from oi_core.extensions.mcp_lifecycle import (
    ConnectionLifecycle,
    ConnectionState,
    ConnectionUnavailable,
    T,
    _AUTH_RE,
    _HTTP_RE,
    _http_status,
    classify_error,
)

__all__ = [
    "ConnectionLifecycle",
    "ConnectionState",
    "ConnectionUnavailable",
    "T",
    "_AUTH_RE",
    "_HTTP_RE",
    "_http_status",
    "classify_error",
]
