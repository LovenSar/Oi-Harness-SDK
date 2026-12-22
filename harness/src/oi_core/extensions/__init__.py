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
    TaskCompletedHookContext,
    TurnHookContext,
    UserPromptHookContext,
    invoke_hook_with_timeout,
    run_command_hook,
)
from .mcp_client import MCPClient, MCPError, open_mcp_client
from .mcp_errors import MCPSessionError
from .mcp_http import MCPHttpClient, MCPHttpError
from .mcp_ws import MCPWebSocketClient, MCPWebSocketError
from .mcp_sse import MCPSseClient, MCPSseError
from .mcp_sdk import MCPInProcessClient, MCPInProcessError
from .mcp_annotations import (
    ToolSafetyProfile,
    annotate_tool_list,
    approval_required,
    capabilities_for,
    enforce_policy,
    merge_capabilities,
    parse_always_load,
    parse_annotations,
)
from .plugins import (
    ActivatedPlugin,
    PluginError,
    PluginManager,
    PluginManifest,
    ResolvedPlugin,
    load_manifest,
)
from .trust import (
    TrustDecision,
    TrustError,
    TrustLevel,
    TrustPolicy,
    directory_digest,
)
from ..skills import (
    SkillDefinition,
    SkillIndexEntry,
    always_loaded_skills,
    build_skill_index,
    discover_skill_roots,
    format_skills,
    load_skill,
    parse_skill_definition,
    render_skill_index,
    select_skills,
)

__all__ = [
    "CheckpointHookContext", "CommandHookError", "CommandHookSpec",
    "CompactHookContext", "HOOK_SLOTS", "HookRegistration", "HookSlotSpec",
    "HookTimeoutError", "LifecycleHookContext", "PermissionHookContext",
    "SessionEndHookContext", "SessionStartHookContext", "TurnHookContext",
    "UserPromptHookContext", "invoke_hook_with_timeout", "run_command_hook",
    "MCPClient", "MCPError", "MCPSessionError", "MCPHttpClient",
    "MCPHttpError", "open_mcp_client", "format_skills", "select_skills",
    "MCPWebSocketClient", "MCPWebSocketError", "MCPSseClient", "MCPSseError",
    "MCPInProcessClient", "MCPInProcessError",
    "ToolSafetyProfile", "annotate_tool_list", "approval_required",
    "capabilities_for", "enforce_policy", "merge_capabilities",
    "parse_always_load", "parse_annotations",
    "ActivatedPlugin", "PluginError", "PluginManager", "PluginManifest",
    "ResolvedPlugin", "load_manifest",
    "TrustDecision", "TrustError", "TrustLevel", "TrustPolicy", "directory_digest",
    "SkillDefinition", "SkillIndexEntry", "always_loaded_skills",
    "build_skill_index", "discover_skill_roots", "load_skill",
    "parse_skill_definition", "render_skill_index",
]
