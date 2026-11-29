"""Pure stop/continue decisions for one runtime turn.

The loop owns side effects; this module owns the decision table. Keeping the
table pure makes the most failure-prone part of the runtime testable without a
runtime instance, a journal, or a real model.

Priority is fixed and mirrors the loop: persistence failure > deadline >
cancellation > exhausted budget > event-specific outcome. Reordering this table
changes run semantics, so a reorder must be covered by a failing test first.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from ..contracts import RunStatus


class ControlEvent(str, Enum):
    """The moment that asks for a decision."""

    # 轮次边界：生产循环在轮首内联检查停止与预算，尚未走本表；
    # 测试用它验证「无事件特异分支时全局优先级仍然生效」，故保留。
    TURN_BOUNDARY = "turn_boundary"
    TURN_LIMIT = "turn_limit"
    TOOLS_COMPLETED = "tools_completed"
    MODEL_PROTOCOL_ERROR = "model_protocol_error"
    MODEL_CONTEXT_LIMIT = "model_context_limit"
    MODEL_CONNECTION_FAILURE = "model_connection_failure"
    MODEL_OTHER_ERROR = "model_other_error"


class NextAction(str, Enum):
    """What the loop should do next."""

    CONTINUE = "continue"
    RETRY = "retry"
    COMPACT_RETRY = "compact_retry"
    SWITCH_FALLBACK = "switch_fallback"
    STOP = "stop"


@dataclass(frozen=True)
class ControlState:
    """The facts a stop decision may read. No live objects, no side effects."""

    journal_error: str = ""
    deadline_reached: bool = False
    cancelled: bool = False
    budget_exhausted: bool = False
    budget_reason: str = ""
    connection_streak: int = 0
    fallback_threshold: int = 3
    fallback_available: bool = False
    targeted_recovery_used: bool = False
    compaction_circuit_open: bool = False
    side_effect_unknown: bool = False
    approval_required: bool = False
    approval_persist_failed: bool = False
    turn: int = 0
    max_turns: int = 0
    needs_followup: bool = False
    # Whether the model request was rejected for exhausting its own budget
    # (token/attempt limit carried on the model error). Facts only; the loop
    # fills it, the decision table maps it to the BUDGET_EXCEEDED terminal.
    model_budget_exhausted: bool = False
    # Whether a connection/timeout failure may be retried at all. Answers the
    # question "is there still an untried model to fall back to?"; the loop
    # fills it from fallback availability and whether the fallback was used.
    # Default False: a caller that does not supply a value must not land in an
    # unbounded retry loop; the loop explicitly passes True on a viable path.
    retry_permitted: bool = False


@dataclass(frozen=True)
class ControlDecision:
    action: NextAction
    status: RunStatus | None = None
    reason: str = ""


def decide_next(event: ControlEvent, state: ControlState) -> ControlDecision:
    """Return the single next action for this event and state.

    Every branch is explicit on purpose. Callers must not pre-filter state;
    doing so would hide priority conflicts that this table is meant to resolve.
    """
    if state.journal_error:
        return ControlDecision(NextAction.STOP, RunStatus.PERSISTENCE_ERROR,
                               state.journal_error)
    if state.deadline_reached:
        return ControlDecision(NextAction.STOP, RunStatus.DEADLINE_EXCEEDED)
    if state.cancelled:
        return ControlDecision(NextAction.STOP, RunStatus.CANCELLED)
    if state.budget_exhausted:
        return ControlDecision(NextAction.STOP, RunStatus.BUDGET_EXCEEDED,
                               state.budget_reason)

    if event is ControlEvent.TURN_LIMIT:
        if state.max_turns and state.turn >= state.max_turns and state.needs_followup:
            return ControlDecision(NextAction.STOP, RunStatus.MAX_TURNS,
                                   "model turn limit reached after tools completed")
        return ControlDecision(NextAction.CONTINUE)

    if event is ControlEvent.TOOLS_COMPLETED:
        # Unknown side effects outrank approval waits: reconciliation must not
        # be deferred behind a human decision.
        if state.side_effect_unknown:
            return ControlDecision(NextAction.STOP, RunStatus.NEEDS_RECONCILIATION,
                                   "one or more tool side effects have an unknown outcome")
        if state.approval_persist_failed:
            return ControlDecision(NextAction.STOP, RunStatus.PERSISTENCE_ERROR,
                                   "approval request persistence failed")
        if state.approval_required:
            return ControlDecision(NextAction.STOP, RunStatus.WAITING_APPROVAL,
                                   "one or more tool calls require explicit authorization")
        return ControlDecision(NextAction.CONTINUE)

    if event is ControlEvent.MODEL_PROTOCOL_ERROR:
        return ControlDecision(NextAction.STOP, RunStatus.PROTOCOL_ERROR)

    if event is ControlEvent.MODEL_CONTEXT_LIMIT:
        if state.compaction_circuit_open:
            return ControlDecision(NextAction.STOP, RunStatus.BUDGET_EXCEEDED,
                                   "context compaction circuit breaker open")
        if state.targeted_recovery_used:
            return ControlDecision(NextAction.STOP, RunStatus.MODEL_ERROR,
                                   "context compaction failed")
        return ControlDecision(NextAction.COMPACT_RETRY)

    if event is ControlEvent.MODEL_CONNECTION_FAILURE:
        if not state.retry_permitted:
            return ControlDecision(NextAction.STOP, RunStatus.MODEL_ERROR,
                                   "connection failure not retryable: no fallback configured or fallback already used")
        if (state.fallback_available
                and state.connection_streak >= state.fallback_threshold):
            return ControlDecision(NextAction.SWITCH_FALLBACK)
        return ControlDecision(NextAction.RETRY)

    if event is ControlEvent.MODEL_OTHER_ERROR:
        # Budget exhaustion carried on a model error is a budget terminal, not a
        # generic model error. Reason reuses the budget reason wording, never the
        # raw model error string.
        if state.model_budget_exhausted:
            return ControlDecision(NextAction.STOP, RunStatus.BUDGET_EXCEEDED,
                                   state.budget_reason or "model_requests")
        return ControlDecision(NextAction.STOP, RunStatus.MODEL_ERROR)

    return ControlDecision(NextAction.CONTINUE)
