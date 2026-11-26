"""Compatibility import. Hook helpers live in the extensions package."""
from ..extensions.hooks import (
    CompactHookContext,
    HOOK_SOURCE_RANK,
    HookRegistration,
    HookTimeoutError,
    LifecycleHookContext,
    SessionStartHookContext,
    UserPromptHookContext,
    invoke_hook_with_timeout,
)

__all__ = [
    "CompactHookContext",
    "HOOK_SOURCE_RANK",
    "HookRegistration",
    "HookTimeoutError",
    "LifecycleHookContext",
    "SessionStartHookContext",
    "UserPromptHookContext",
    "invoke_hook_with_timeout",
]
