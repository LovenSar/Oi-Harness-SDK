"""Compatibility import. The implementation moved to ``oi_core.gateway_headers``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.gateway_headers`` directly.
"""
from __future__ import annotations

from oi_core.gateway_headers import (
    GatewayHeaderRule,
    _GATEWAY_RULES,
    _hostname,
    _matches,
    gateway_session_headers,
)

__all__ = [
    "GatewayHeaderRule",
    "_GATEWAY_RULES",
    "_hostname",
    "_matches",
    "gateway_session_headers",
]
