"""engine 功能包：执行状态转换、模型与工具阶段推进的公开入口。"""
from __future__ import annotations

from .arbitration import (
    ArbitrationEvidence,
    ArbitrationPlan,
    ArbitrationTrigger,
    IntentArbitrator,
)
from .deps import RuntimeDeps
from .runtime import (
    AgentRuntime,
    ContextualModelAdapter,
    RuntimeHooks,
)
from .streaming import (
    BoundedEventFeed,
    EventStreamState,
    FeedSignal,
    FeedStats,
    IncrementalResponseAssembler,
    RunEventStream,
    StreamingProgress,
    StreamingToolExecutor,
    TombstoneCall,
    ToolInputBlock,
    ToolPhase,
    is_critical_stream_event,
    tombstones_from,
    yieldable_results,
)
from .termination import (
    Termination,
    TerminationCategory,
    TerminationReason,
    classify_termination,
    covered_statuses,
)

__all__ = [
    "AgentRuntime",
    "RuntimeDeps",
    "ContextualModelAdapter",
    "RuntimeHooks",
    "BoundedEventFeed",
    "EventStreamState",
    "FeedSignal",
    "FeedStats",
    "IncrementalResponseAssembler",
    "RunEventStream",
    "StreamingProgress",
    "StreamingToolExecutor",
    "TombstoneCall",
    "ToolInputBlock",
    "ToolPhase",
    "is_critical_stream_event",
    "tombstones_from",
    "yieldable_results",
    "Termination",
    "TerminationCategory",
    "TerminationReason",
    "classify_termination",
    "covered_statuses",
    "ArbitrationEvidence",
    "ArbitrationPlan",
    "ArbitrationTrigger",
    "IntentArbitrator",
]
