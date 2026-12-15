"""tasks 功能包：子智能体、父子关系和配额继承的公开入口。"""
from __future__ import annotations

from .kernel import (
    ChildRecord,
    ChildSpec,
    SubtaskKernel,
    SubtaskLimitError,
)
from .protocol import (
    SubtaskGrant,
    SubtaskLimits,
    SubtaskReceipt,
    SubtaskUsage,
)
from .subagent import (
    ChildRuntime,
    ParentResources,
    SealedJournal,
    SubagentDispatcher,
    SubagentFuture,
    SubagentReceipt,
    SubagentRequest,
)

__all__ = ["ChildRecord", "ChildSpec", "ChildRuntime", "ParentResources",
           "SealedJournal", "SubagentDispatcher",
           "SubagentFuture", "SubagentReceipt", "SubagentRequest",
           "SubtaskKernel", "SubtaskLimitError", "SubtaskGrant",
           "SubtaskLimits", "SubtaskReceipt", "SubtaskUsage"]
