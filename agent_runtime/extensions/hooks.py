"""Compatibility import. The implementation moved to ``oi_core.extensions.hooks``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.extensions.hooks`` directly.
"""
from __future__ import annotations

from oi_core.extensions.hooks import (
    CompactHookContext,
    HOOK_SOURCES,
    HOOK_SOURCE_RANK,
    HookRegistration,
    HookTimeoutError,
    LifecycleHookContext,
    SessionStartHookContext,
    UserPromptHookContext,
    VALID_PHASES,
    _nonempty_text,
    invoke_hook_with_timeout,
)

__all__ = [
    "CompactHookContext",
    "HOOK_SOURCES",
    "HOOK_SOURCE_RANK",
    "HookRegistration",
    "HookTimeoutError",
    "LifecycleHookContext",
    "SessionStartHookContext",
    "UserPromptHookContext",
    "VALID_PHASES",
    "_nonempty_text",
    "invoke_hook_with_timeout",
]
