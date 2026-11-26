"""Compatibility import. The implementation moved to ``oi_core.contracts``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.contracts`` directly.
"""
from __future__ import annotations

from oi_core.contracts import (
    Checkpoint,
    DomainAdapter,
    DomainOutcome,
    Lifecycle,
    LifecycleState,
    Message,
    ModelEvent,
    ModelRequestContext,
    ModelResponse,
    ProtocolError,
    RequestStatus,
    RunOutcome,
    RunRequest,
    RunResult,
    RunStatus,
    RuntimeEvent,
    SessionSpec,
    ToolCall,
    ToolHookContext,
    ToolHookDecision,
    ToolResult,
    _LIFECYCLE_EDGES,
    _MODEL_EVENT_KINDS,
    _finite_timestamp,
    _freeze_hook_value,
    _require_token,
)

__all__ = [
    "Checkpoint",
    "DomainAdapter",
    "DomainOutcome",
    "Lifecycle",
    "LifecycleState",
    "Message",
    "ModelEvent",
    "ModelRequestContext",
    "ModelResponse",
    "ProtocolError",
    "RequestStatus",
    "RunOutcome",
    "RunRequest",
    "RunResult",
    "RunStatus",
    "RuntimeEvent",
    "SessionSpec",
    "ToolCall",
    "ToolHookContext",
    "ToolHookDecision",
    "ToolResult",
    "_LIFECYCLE_EDGES",
    "_MODEL_EVENT_KINDS",
    "_finite_timestamp",
    "_freeze_hook_value",
    "_require_token",
]


def __getattr__(name: str):
    """Forward the kernel's lazy re-exports, which a plain shim does not inherit."""
    from oi_core import contracts as _kernel_contracts
    return getattr(_kernel_contracts, name)
