"""Domain-neutral orchestration primitives: commander advice and agent mailboxes."""
from __future__ import annotations

import importlib

from .commander import (
    Advice, Commander, CommanderConfig, CommanderError, parse_advice,
)
from .intent_planner import AdvisorIntentPlanner, AdvisorPlanError
from .advisor_service import AdvisorPlanResult, AdvisorPlanService
from .mailbox import (
    MAX_MESSAGE_CHARS, MESSAGE_KINDS, MailboxError, MailboxStore, send_message,
)
from .tasks import (
    SUCCESS_OUTCOMES, ParallelOrchestrator, SequentialOrchestrator, TaskNode, TaskOrchestrator,
    TaskPlan, TaskRunner,
)

# D1-D9 exports are resolved on first access.  Importing roles eagerly here
# pulls in tasks.subagent during ``import oi_core``, defeating the lazy
# startup layer promised by A14.
_LAZY_EXPORTS = {
    "ForkCacheStats": ".fork_cache",
    "ForkPrefixCache": ".fork_cache",
    "fork_prefix_digest": ".fork_cache",
    "BUILTIN_ROLES": ".roles",
    "BUILTIN_ROLE_NAMES": ".roles",
    "RoleRegistry": ".roles",
    "SubagentFactory": ".roles",
    "AddressBook": ".routing",
    "AddressResolution": ".routing",
    "decide_worker_route": ".routing",
    "message_is_interrupt": ".routing",
    "send_routed": ".routing",
    "DagOrchestrator": ".scheduler",
    "FailurePolicy": ".scheduler",
    "GateDecision": ".scheduler",
    "SharedArtifact": ".workspace",
    "SharedWorkspace": ".workspace",
    "SharedWorkspaceError": ".workspace",
}


def __getattr__(name: str):
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_name, __name__), name)
    globals()[name] = value
    return value


__all__ = [
    "Advice", "Commander", "CommanderConfig", "CommanderError",
    "AdvisorIntentPlanner", "AdvisorPlanError",
    "AdvisorPlanResult", "AdvisorPlanService",
    "MAX_MESSAGE_CHARS", "MESSAGE_KINDS", "MailboxError", "MailboxStore",
    "parse_advice", "send_message",
    "SUCCESS_OUTCOMES", "ParallelOrchestrator", "SequentialOrchestrator", "TaskNode",
    "TaskOrchestrator", "TaskPlan", "TaskRunner",
    "ForkCacheStats", "ForkPrefixCache", "fork_prefix_digest",
    "BUILTIN_ROLES", "BUILTIN_ROLE_NAMES", "RoleRegistry", "SubagentFactory",
    "AddressBook", "AddressResolution", "decide_worker_route",
    "message_is_interrupt", "send_routed",
    "DagOrchestrator", "FailurePolicy", "GateDecision",
    "SharedArtifact", "SharedWorkspace", "SharedWorkspaceError",
]
