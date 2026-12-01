"""Shared MCP failure types for stdio and HTTP transports."""
from __future__ import annotations


class MCPError(RuntimeError):
    """An MCP call failed."""


class MCPSessionError(MCPError):
    """The MCP session can no longer accept a replay of the failed call."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.session_invalid = True
