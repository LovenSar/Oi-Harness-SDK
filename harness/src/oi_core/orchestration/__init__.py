"""Domain-neutral orchestration primitives: commander advice and agent mailboxes."""
from __future__ import annotations

from .commander import (
    Advice, Commander, CommanderConfig, CommanderError, parse_advice,
)
from .mailbox import (
    MAX_MESSAGE_CHARS, MESSAGE_KINDS, MailboxError, MailboxStore, send_message,
)
from .tasks import (
    SUCCESS_OUTCOMES, SequentialOrchestrator, TaskNode, TaskOrchestrator,
    TaskPlan, TaskRunner,
)
from .fork_cache import ForkCacheStats, ForkPrefixCache, fork_prefix_digest
from .roles import (
    BUILTIN_ROLES, BUILTIN_ROLE_NAMES, RoleRegistry, SubagentFactory,
)
from .routing import (
    AddressBook, AddressResolution, decide_worker_route, message_is_interrupt,
    send_routed,
)
from .scheduler import DagOrchestrator, FailurePolicy, GateDecision
from .workspace import SharedArtifact, SharedWorkspace, SharedWorkspaceError

__all__ = [
    "Advice", "Commander", "CommanderConfig", "CommanderError",
    "MAX_MESSAGE_CHARS", "MESSAGE_KINDS", "MailboxError", "MailboxStore",
    "parse_advice", "send_message",
    "SUCCESS_OUTCOMES", "SequentialOrchestrator", "TaskNode",
    "TaskOrchestrator", "TaskPlan", "TaskRunner",
    "ForkCacheStats", "ForkPrefixCache", "fork_prefix_digest",
    "BUILTIN_ROLES", "BUILTIN_ROLE_NAMES", "RoleRegistry", "SubagentFactory",
    "AddressBook", "AddressResolution", "decide_worker_route",
    "message_is_interrupt", "send_routed",
    "DagOrchestrator", "FailurePolicy", "GateDecision",
    "SharedArtifact", "SharedWorkspace", "SharedWorkspaceError",
]
