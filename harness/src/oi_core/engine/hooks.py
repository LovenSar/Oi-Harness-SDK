"""Compatibility import. Hook helpers live in the extensions package."""
from ..extensions.hooks import (
    CheckpointHookContext,
    CommandHookError,
    CommandHookSpec,
    CompactHookContext,
    HOOK_SLOTS,
    HOOK_SOURCE_RANK,
    HookRegistration,
    HookSlotSpec,
    HookTimeoutError,
    LifecycleHookContext,
    PermissionHookContext,
    SessionEndHookContext,
    SessionStartHookContext,
    TaskCompletedHookContext,
    ToolBatchHookContext,
    TurnHookContext,
    UserPromptHookContext,
    invoke_hook_with_timeout,
    run_command_hook,
)

__all__ = [
    "CheckpointHookContext", "CommandHookError", "CommandHookSpec",
    "CompactHookContext", "HOOK_SLOTS", "HOOK_SOURCE_RANK",
    "HookRegistration", "HookSlotSpec", "HookTimeoutError",
    "LifecycleHookContext", "PermissionHookContext",
    "SessionEndHookContext", "SessionStartHookContext", "TaskCompletedHookContext",
    "ToolBatchHookContext",
    "TurnHookContext",
    "UserPromptHookContext", "invoke_hook_with_timeout", "run_command_hook",
]
