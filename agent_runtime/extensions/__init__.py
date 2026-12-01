"""extensions 功能包：技能、钩子和 MCP 等扩展能力的公开入口。"""
from __future__ import annotations

from .hooks import (
    HookTimeoutError,
    LifecycleHookContext,
    invoke_hook_with_timeout,
)
from .mcp_client import MCPClient, MCPError, open_mcp_client
from oi_core.extensions.mcp_errors import MCPSessionError
from oi_core.extensions.mcp_http import MCPHttpClient, MCPHttpError
from ..skills import format_skills, select_skills

__all__ = [
    "HookTimeoutError", "LifecycleHookContext", "invoke_hook_with_timeout",
    "MCPClient", "MCPError", "MCPSessionError", "MCPHttpClient",
    "MCPHttpError", "open_mcp_client", "format_skills", "select_skills",
]
