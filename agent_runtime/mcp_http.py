"""Compatibility import. The HTTP client lives in the extensions package."""
from .extensions.mcp_http import (
    MCPHttpClient,
    MCPHttpError,
    MCPSessionError,
    _decode_body,
)

__all__ = ["MCPHttpClient", "MCPHttpError", "MCPSessionError", "_decode_body"]
