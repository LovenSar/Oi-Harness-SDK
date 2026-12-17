"""Pure stop/continue decisions for one runtime turn.

The loop owns side effects; this module owns the decision table. Keeping the
table pure makes the most failure-prone part of the runtime testable without a
runtime instance, a journal, or a real model.

Priority is fixed and mirrors the loop: persistence failure > deadline >
cancellation > exhausted budget > event-specific outcome. Reordering this table
changes run semantics, so a reorder must be covered by a failing test first.

The table is data. ``_GLOBAL_RULES`` holds the event-independent rows and
``_EVENT_RULES`` holds one ordered row set per event. ``decide_next`` scans the
global rows, then the rows of the event, and returns the first row whose
predicate holds. A state or event that matches no row continues.
"""
from __future__ import annotations

from collections.abc import Callable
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
    ARBITRATE = "arbitrate"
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
    # Whether deterministic failures for one normalized failure-name bucket
    # reached the loop's guard: an exact argument repeat or the distinct-argument
    # cap. Facts only; the loop fills it and the table maps it to a terminal status.
    repeated_failing_call: bool = False
    # Whether the loop may consult a domain judge for this repeat because an
    # implementation is injected and budget remains. The table decides whether
    # that mechanical opportunity survives higher-priority stop rules; only
    # then does the loop call the judge. No question text reaches this table.
    arbitration_available: bool = False
    oversized_batch_repair: bool = False


@dataclass(frozen=True)
class ControlDecision:
    action: NextAction
    status: RunStatus | None = None
    reason: str = ""


# ── Condition predicates: each one reads facts, never mutates them. ──────────


def _always(state: ControlState) -> bool:
    """Default row, reached only after every earlier row has declined."""
    return True


def _journal_failed(state: ControlState) -> bool:
    return bool(state.journal_error)


def _deadline_reached(state: ControlState) -> bool:
    return state.deadline_reached


def _cancelled(state: ControlState) -> bool:
    return state.cancelled


def _budget_spent(state: ControlState) -> bool:
    return state.budget_exhausted


def _turn_limit_reached(state: ControlState) -> bool:
    return (bool(state.max_turns)
            and state.turn >= state.max_turns
            and state.needs_followup)


def _side_effect_unknown(state: ControlState) -> bool:
    return state.side_effect_unknown


def _approval_persist_failed(state: ControlState) -> bool:
    return state.approval_persist_failed


def _approval_required(state: ControlState) -> bool:
    return state.approval_required


def _compaction_circuit_open(state: ControlState) -> bool:
    return state.compaction_circuit_open


def _targeted_recovery_used(state: ControlState) -> bool:
    return state.targeted_recovery_used


def _retry_not_permitted(state: ControlState) -> bool:
    return not state.retry_permitted


def _can_repair_batch(state: ControlState) -> bool:
    return (state.oversized_batch_repair and not state.targeted_recovery_used
            and not _turn_limit_reached(state))


def _fallback_due(state: ControlState) -> bool:
    return state.fallback_available and state.connection_streak >= state.fallback_threshold


def _model_budget_spent(state: ControlState) -> bool:
    return state.model_budget_exhausted


def _repeated_failing_call(state: ControlState) -> bool:
    return state.repeated_failing_call


def _can_arbitrate(state: ControlState) -> bool:
    """A prepared question outranks the repeat guard, but not the turn cap."""
    return (state.repeated_failing_call and state.arbitration_available
            and not _turn_limit_reached(state))


def _journal_error_reason(state: ControlState) -> str:
    return state.journal_error


def _budget_error_reason(state: ControlState) -> str:
    return state.budget_reason


def _model_budget_error_reason(state: ControlState) -> str:
    return state.budget_reason or "model_requests"


# ── The table: ordered rows of (predicate → decision). First hit wins. ───────


@dataclass(frozen=True)
class _Rule:
    """One row of the decision table."""

    when: Callable[[ControlState], bool]
    action: NextAction
    status: RunStatus | None = None
    reason: str | Callable[[ControlState], str] = ""

    def decide(self, state: ControlState) -> ControlDecision:
        if callable(self.reason):
            return ControlDecision(self.action, self.status, self.reason(state))
        return ControlDecision(self.action, self.status, self.reason)


# Event-independent rows. Their order encodes the global priority and must not
# be changed without a test that shows the old order failing.
_GLOBAL_RULES: tuple[_Rule, ...] = (
    _Rule(_journal_failed, NextAction.STOP, RunStatus.PERSISTENCE_ERROR,
          _journal_error_reason),
    _Rule(_deadline_reached, NextAction.STOP, RunStatus.DEADLINE_EXCEEDED),
    _Rule(_cancelled, NextAction.STOP, RunStatus.CANCELLED),
    _Rule(_budget_spent, NextAction.STOP, RunStatus.BUDGET_EXCEEDED,
          _budget_error_reason),
)

# Event-specific rows, evaluated only when every global row has declined.
# Each event ends in a default row, so a registered event always resolves.
_EVENT_RULES: dict[ControlEvent, tuple[_Rule, ...]] = {
    ControlEvent.TURN_BOUNDARY: (
        _Rule(_always, NextAction.CONTINUE),
    ),
    ControlEvent.TURN_LIMIT: (
        _Rule(_turn_limit_reached, NextAction.STOP, RunStatus.MAX_TURNS,
              "model turn limit reached after tools completed"),
        _Rule(_always, NextAction.CONTINUE),
    ),
    ControlEvent.TOOLS_COMPLETED: (
        # Unknown side effects outrank approval waits: reconciliation must not
        # be deferred behind a human decision.
        _Rule(_side_effect_unknown, NextAction.STOP,
              RunStatus.NEEDS_RECONCILIATION,
              "one or more tool side effects have an unknown outcome"),
        _Rule(_approval_persist_failed, NextAction.STOP,
              RunStatus.PERSISTENCE_ERROR,
              "approval request persistence failed"),
        _Rule(_approval_required, NextAction.STOP, RunStatus.WAITING_APPROVAL,
              "one or more tool calls require explicit authorization"),
        # Deterministic refusals can loop when the model changes arguments or
        # rotates unknown tool names. The loop normalizes unknown names, stops
        # exact bucket repeats, and caps distinct refused argument sets. Ordinary
        # execution failures are only cached for an exact repeat because changed
        # arguments may fix them. Unknown effects win above.
        # A domain that can judge the repeat may re-align the model instead of
        # ending the run. The question text is the domain's; the kernel only
        # bounds how often it may ask.
        _Rule(_can_arbitrate, NextAction.ARBITRATE),
        _Rule(_repeated_failing_call, NextAction.STOP, RunStatus.RUNTIME_ERROR,
              "the model repeated a tool call that already failed"),
        _Rule(_always, NextAction.CONTINUE),
    ),
    ControlEvent.MODEL_PROTOCOL_ERROR: (
        _Rule(_can_repair_batch, NextAction.RETRY),
        _Rule(_always, NextAction.STOP, RunStatus.PROTOCOL_ERROR),
    ),
    ControlEvent.MODEL_CONTEXT_LIMIT: (
        _Rule(_compaction_circuit_open, NextAction.STOP,
              RunStatus.BUDGET_EXCEEDED,
              "context compaction circuit breaker open"),
        _Rule(_targeted_recovery_used, NextAction.STOP, RunStatus.MODEL_ERROR,
              "context compaction failed"),
        _Rule(_always, NextAction.COMPACT_RETRY),
    ),
    ControlEvent.MODEL_CONNECTION_FAILURE: (
        _Rule(_retry_not_permitted, NextAction.STOP, RunStatus.MODEL_ERROR,
              "connection failure not retryable: no fallback configured or fallback already used"),
        _Rule(_fallback_due, NextAction.SWITCH_FALLBACK),
        _Rule(_always, NextAction.RETRY),
    ),
    ControlEvent.MODEL_OTHER_ERROR: (
        # Budget exhaustion carried on a model error is a budget terminal, not
        # a generic model error. The reason reuses the budget reason wording,
        # never the raw model error string.
        _Rule(_model_budget_spent, NextAction.STOP, RunStatus.BUDGET_EXCEEDED,
              _model_budget_error_reason),
        _Rule(_always, NextAction.STOP, RunStatus.MODEL_ERROR),
    ),
}

_NO_RULES: tuple[_Rule, ...] = ()


def _event_rules(event: ControlEvent) -> tuple[_Rule, ...]:
    """Return the row set for event, or none for a value outside the enum."""
    if isinstance(event, ControlEvent):
        return _EVENT_RULES.get(event, _NO_RULES)
    return _NO_RULES


def _first_hit(rules: tuple[_Rule, ...],
               state: ControlState) -> ControlDecision | None:
    """Return the decision of the first row whose predicate holds."""
    for rule in rules:
        if rule.when(state):
            return rule.decide(state)
    return None


def decide_next(event: ControlEvent, state: ControlState) -> ControlDecision:
    """Return the single next action for this event and state.

    Every row is explicit on purpose. Callers must not pre-filter state;
    doing so would hide priority conflicts that this table is meant to resolve.
    """
    decision = _first_hit(_GLOBAL_RULES, state)
    if decision is None:
        decision = _first_hit(_event_rules(event), state)
    if decision is None:
        return ControlDecision(NextAction.CONTINUE)
    return decision
