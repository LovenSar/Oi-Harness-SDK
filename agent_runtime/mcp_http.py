"""Compatibility import. The CTFY platform HTTP client moved to ``adapters.ctf.mcp_http``.

This module stays so existing imports keep working while the CTF adapter owns
the code.  New code should import ``adapters.ctf.mcp_http`` directly.
"""
from __future__ import annotations

from adapters.ctf.mcp_http import (
    MCPHttpClient,
    MCPHttpError,
    MCPSessionError,
    _decode_body,
)

__all__ = ["MCPHttpClient", "MCPHttpError", "MCPSessionError", "_decode_body"]
