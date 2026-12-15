"""Compatibility import. The implementation moved to ``oi_core.extensions.mcp_client``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.extensions.mcp_client`` directly.
"""
from __future__ import annotations

from oi_core.extensions.mcp_client import (
    MCPClient,
    MCPError,
    MCPSessionError,
    open_mcp_client,
)

__all__ = [
    "MCPClient",
    "MCPError",
    "MCPSessionError",
    "open_mcp_client",
]
