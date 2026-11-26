"""extensions 功能包：技能、钩子和 MCP 等扩展能力的公开入口。"""
from __future__ import annotations

from .hooks import (
    HookTimeoutError,
    LifecycleHookContext,
    invoke_hook_with_timeout,
)
from .mcp_client import MCPClient, MCPError
from ..skills import format_skills, select_skills

__all__ = [
    "HookTimeoutError", "LifecycleHookContext", "invoke_hook_with_timeout",
    "MCPClient", "MCPError", "format_skills", "select_skills",
]
