"""Compatibility import. The stdio client lives in the extensions package."""
from .extensions.mcp_client import MCPClient, MCPError, MCPSessionError

__all__ = ["MCPClient", "MCPError", "MCPSessionError"]
