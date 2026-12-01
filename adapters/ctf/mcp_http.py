"""CTFY platform wrapper around the kernel Streamable HTTP MCP client.

The transport, SSE decoding and session handling live in
``oi_core.extensions.mcp_http``.  This module only supplies the platform
defaults: the CTFY token environment variable and the browser-like UA the
platform expects.
"""
from __future__ import annotations

import os

from oi_core.extensions.mcp_http import (
    MCPHttpClient as _MCPHttpClient,
    MCPHttpError,
    MCPSessionError,
    _decode_body,
)

__all__ = ["MCPHttpClient", "MCPHttpError", "MCPSessionError", "_decode_body"]


class MCPHttpClient(_MCPHttpClient):
    def __init__(self, url: str, token: str | None = None, timeout: float = 60,
                 maximum: int = 8 * 1024 * 1024, *, lifecycle=None):
        super().__init__(
            url,
            token=(token if token is not None
                   else os.environ.get("CTFY_TOKEN", "")),
            timeout=timeout,
            maximum=maximum,
            headers={"User-Agent": "Mozilla/5.0 (compatible; TPCTF-Agent/1.0)"},
            lifecycle=lifecycle,
        )
