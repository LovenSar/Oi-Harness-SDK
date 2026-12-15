"""extensions 功能包：技能、钩子和 MCP 等扩展能力的公开入口。"""
from __future__ import annotations

from .hooks import (
    CheckpointHookContext,
    CommandHookError,
    CommandHookSpec,
    CompactHookContext,
    HOOK_SLOTS,
    HookRegistration,
    HookSlotSpec,
    HookTimeoutError,
    LifecycleHookContext,
    PermissionHookContext,
    SessionEndHookContext,
    SessionStartHookContext,
    TurnHookContext,
    UserPromptHookContext,
    invoke_hook_with_timeout,
    run_command_hook,
)
from .mcp_client import MCPClient, MCPError, open_mcp_client
from .mcp_errors import MCPSessionError
from .mcp_http import MCPHttpClient, MCPHttpError
from ..skills import format_skills, select_skills

__all__ = [
    "CheckpointHookContext", "CommandHookError", "CommandHookSpec",
    "CompactHookContext", "HOOK_SLOTS", "HookRegistration", "HookSlotSpec",
    "HookTimeoutError", "LifecycleHookContext", "PermissionHookContext",
    "SessionEndHookContext", "SessionStartHookContext", "TurnHookContext",
    "UserPromptHookContext", "invoke_hook_with_timeout", "run_command_hook",
    "MCPClient", "MCPError", "MCPSessionError", "MCPHttpClient",
    "MCPHttpError", "open_mcp_client", "format_skills", "select_skills",
]
