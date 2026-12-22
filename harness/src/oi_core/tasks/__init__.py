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

# A14：子代理运行时（线程/资源/回执）属于重层，首次访问时才导入；
# 只做列举或类型判断的调用方不必为它付启动成本。
from ..lazy import LazyExports

_lazy = LazyExports(__name__)
_lazy.layer("subagent", {
    symbol: f".subagent:{symbol}"
    for symbol in (
        "ChildRuntime", "ParentResources", "SealedJournal",
        "SubagentDispatcher", "SubagentFuture", "SubagentReceipt",
        "SubagentRequest",
    )
})


def __getattr__(name: str):
    return _lazy.get(name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


__all__ = ["ChildRecord", "ChildSpec", "ChildRuntime", "ParentResources",
           "SealedJournal", "SubagentDispatcher",
           "SubagentFuture", "SubagentReceipt", "SubagentRequest",
           "SubtaskKernel", "SubtaskLimitError", "SubtaskGrant",
           "SubtaskLimits", "SubtaskReceipt", "SubtaskUsage"]
