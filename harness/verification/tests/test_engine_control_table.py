"""Decision-table coverage for ``oi_core.engine.control.decide_next``.

Each case below pins one row of the table in ``oi_core/engine/control.py``:
the exact action, status, and reason. The priority tests pin the order between
rows. A reordered or rewritten row fails here before it can change semantics.
"""
from __future__ import annotations

import pytest

from oi_core.contracts import RunStatus
from oi_core.engine.control import (
    ControlEvent,
    ControlState,
    NextAction,
    decide_next,
)

CONTINUE = (NextAction.CONTINUE, None, "")

# One case per table row: event, state overrides, expected action/status/reason.
TABLE_ROWS = [
    # Global rows.
    pytest.param(ControlEvent.TURN_BOUNDARY, {"journal_error": "disk full"},
                 NextAction.STOP, RunStatus.PERSISTENCE_ERROR, "disk full",
                 id="global-journal-error"),
    pytest.param(ControlEvent.TURN_BOUNDARY, {"deadline_reached": True},
                 NextAction.STOP, RunStatus.DEADLINE_EXCEEDED, "",
                 id="global-deadline"),
    pytest.param(ControlEvent.TURN_BOUNDARY, {"cancelled": True},
                 NextAction.STOP, RunStatus.CANCELLED, "",
                 id="global-cancelled"),
    pytest.param(ControlEvent.TURN_BOUNDARY,
                 {"budget_exhausted": True, "budget_reason": "model_tokens"},
                 NextAction.STOP, RunStatus.BUDGET_EXCEEDED, "model_tokens",
                 id="global-budget"),
    pytest.param(ControlEvent.TURN_BOUNDARY, {"budget_exhausted": True},
                 NextAction.STOP, RunStatus.BUDGET_EXCEEDED, "",
                 id="global-budget-empty-reason"),
    # TURN_BOUNDARY rows.
    pytest.param(ControlEvent.TURN_BOUNDARY, {}, *CONTINUE,
                 id="turn-boundary-default"),
    # TURN_LIMIT rows.
    pytest.param(ControlEvent.TURN_LIMIT,
                 {"turn": 3, "max_turns": 3, "needs_followup": True},
                 NextAction.STOP, RunStatus.MAX_TURNS,
                 "model turn limit reached after tools completed",
                 id="turn-limit-at-cap"),
    pytest.param(ControlEvent.TURN_LIMIT,
                 {"turn": 2, "max_turns": 3, "needs_followup": True},
                 *CONTINUE, id="turn-limit-below-cap"),
    pytest.param(ControlEvent.TURN_LIMIT,
                 {"turn": 3, "max_turns": 3, "needs_followup": False},
                 *CONTINUE, id="turn-limit-no-followup"),
    pytest.param(ControlEvent.TURN_LIMIT,
                 {"turn": 5, "max_turns": 0, "needs_followup": True},
                 *CONTINUE, id="turn-limit-no-cap"),
    # TOOLS_COMPLETED rows.
    pytest.param(ControlEvent.TOOLS_COMPLETED, {"side_effect_unknown": True},
                 NextAction.STOP, RunStatus.NEEDS_RECONCILIATION,
                 "one or more tool side effects have an unknown outcome",
                 id="tools-unknown-side-effect"),
    pytest.param(ControlEvent.TOOLS_COMPLETED,
                 {"approval_persist_failed": True},
                 NextAction.STOP, RunStatus.PERSISTENCE_ERROR,
                 "approval request persistence failed",
                 id="tools-approval-persist-failed"),
    pytest.param(ControlEvent.TOOLS_COMPLETED, {"approval_required": True},
                 NextAction.STOP, RunStatus.WAITING_APPROVAL,
                 "one or more tool calls require explicit authorization",
                 id="tools-approval-required"),
    pytest.param(ControlEvent.TOOLS_COMPLETED,
                 {"repeated_failing_call": True},
                 NextAction.STOP, RunStatus.RUNTIME_ERROR,
                 "the model repeated a tool call that already failed",
                 id="tools-repeated-failure"),
    pytest.param(ControlEvent.TOOLS_COMPLETED, {}, *CONTINUE,
                 id="tools-default"),
    # MODEL_PROTOCOL_ERROR rows.
    pytest.param(ControlEvent.MODEL_PROTOCOL_ERROR, {},
                 NextAction.STOP, RunStatus.PROTOCOL_ERROR, "",
                 id="protocol-error-default"),
    # MODEL_CONTEXT_LIMIT rows.
    pytest.param(ControlEvent.MODEL_CONTEXT_LIMIT,
                 {"compaction_circuit_open": True},
                 NextAction.STOP, RunStatus.BUDGET_EXCEEDED,
                 "context compaction circuit breaker open",
                 id="context-limit-circuit-open"),
    pytest.param(ControlEvent.MODEL_CONTEXT_LIMIT,
                 {"targeted_recovery_used": True},
                 NextAction.STOP, RunStatus.MODEL_ERROR,
                 "context compaction failed",
                 id="context-limit-recovery-used"),
    pytest.param(ControlEvent.MODEL_CONTEXT_LIMIT, {},
                 NextAction.COMPACT_RETRY, None, "",
                 id="context-limit-default"),
    # MODEL_CONNECTION_FAILURE rows.
    pytest.param(ControlEvent.MODEL_CONNECTION_FAILURE,
                 {"retry_permitted": False},
                 NextAction.STOP, RunStatus.MODEL_ERROR,
                 "connection failure not retryable: no fallback configured or fallback already used",
                 id="connection-not-retryable"),
    pytest.param(ControlEvent.MODEL_CONNECTION_FAILURE,
                 {"retry_permitted": True, "fallback_available": True,
                  "connection_streak": 3, "fallback_threshold": 3},
                 NextAction.SWITCH_FALLBACK, None, "",
                 id="connection-fallback-due"),
    pytest.param(ControlEvent.MODEL_CONNECTION_FAILURE,
                 {"retry_permitted": True},
                 NextAction.RETRY, None, "",
                 id="connection-default-retry"),
    # MODEL_OTHER_ERROR rows.
    pytest.param(ControlEvent.MODEL_OTHER_ERROR,
                 {"model_budget_exhausted": True,
                  "budget_reason": "model_tokens"},
                 NextAction.STOP, RunStatus.BUDGET_EXCEEDED, "model_tokens",
                 id="model-error-budget-exhausted"),
    pytest.param(ControlEvent.MODEL_OTHER_ERROR,
                 {"model_budget_exhausted": True},
                 NextAction.STOP, RunStatus.BUDGET_EXCEEDED, "model_requests",
                 id="model-error-budget-empty-reason"),
    pytest.param(ControlEvent.MODEL_OTHER_ERROR, {},
                 NextAction.STOP, RunStatus.MODEL_ERROR, "",
                 id="model-error-default"),
]


@pytest.mark.parametrize(("event", "overrides", "action", "status", "reason"),
                         TABLE_ROWS)
def test_each_table_row(event, overrides, action, status, reason):
    decision = decide_next(event, ControlState(**overrides))
    assert (decision.action, decision.status, decision.reason) == (
        action, status, reason)


# ── Priority between rows ───────────────────────────────────────────────────

# A state that would otherwise hit the strongest event-specific row.
_EVENT_TRIGGERS = {
    ControlEvent.TURN_BOUNDARY: {},
    ControlEvent.TURN_LIMIT: {"turn": 3, "max_turns": 3,
                              "needs_followup": True},
    ControlEvent.TOOLS_COMPLETED: {"side_effect_unknown": True},
    ControlEvent.MODEL_PROTOCOL_ERROR: {},
    ControlEvent.MODEL_CONTEXT_LIMIT: {"compaction_circuit_open": True},
    ControlEvent.MODEL_CONNECTION_FAILURE: {"retry_permitted": False},
    ControlEvent.MODEL_OTHER_ERROR: {"model_budget_exhausted": True},
}


def test_journal_error_outranks_all_other_facts_and_events():
    state = ControlState(
        journal_error="disk full",
        deadline_reached=True,
        cancelled=True,
        budget_exhausted=True,
        budget_reason="tokens",
        side_effect_unknown=True,
        approval_persist_failed=True,
        approval_required=True,
        compaction_circuit_open=True,
        targeted_recovery_used=True,
        retry_permitted=True,
        fallback_available=True,
        connection_streak=3,
        model_budget_exhausted=True,
        turn=3,
        max_turns=3,
        needs_followup=True,
    )
    for event in ControlEvent:
        decision = decide_next(event, state)
        assert decision.action is NextAction.STOP
        assert decision.status is RunStatus.PERSISTENCE_ERROR
        assert decision.reason == "disk full"


def test_deadline_outranks_cancellation_and_budget():
    decision = decide_next(
        ControlEvent.TOOLS_COMPLETED,
        ControlState(deadline_reached=True, cancelled=True,
                     budget_exhausted=True, side_effect_unknown=True))
    assert decision.status is RunStatus.DEADLINE_EXCEEDED
    assert decision.reason == ""


def test_cancellation_outranks_budget():
    decision = decide_next(
        ControlEvent.TOOLS_COMPLETED,
        ControlState(cancelled=True, budget_exhausted=True,
                     side_effect_unknown=True))
    assert decision.status is RunStatus.CANCELLED
    assert decision.reason == ""


@pytest.mark.parametrize("event", list(ControlEvent))
def test_budget_outranks_every_event_row(event):
    overrides = dict(_EVENT_TRIGGERS[event])
    decision = decide_next(
        event, ControlState(budget_exhausted=True, budget_reason="wallet",
                            **overrides))
    assert decision.action is NextAction.STOP
    assert decision.status is RunStatus.BUDGET_EXCEEDED
    assert decision.reason == "wallet"


def test_tools_unknown_side_effect_outranks_persist_and_approval():
    decision = decide_next(
        ControlEvent.TOOLS_COMPLETED,
        ControlState(side_effect_unknown=True, approval_persist_failed=True,
                     approval_required=True))
    assert decision.status is RunStatus.NEEDS_RECONCILIATION
    assert decision.reason == (
        "one or more tool side effects have an unknown outcome")


def test_tools_unknown_side_effect_outranks_repeated_failure():
    decision = decide_next(
        ControlEvent.TOOLS_COMPLETED,
        ControlState(side_effect_unknown=True, repeated_failing_call=True))
    assert decision.status is RunStatus.NEEDS_RECONCILIATION
    assert decision.reason == (
        "one or more tool side effects have an unknown outcome")


def test_tools_approval_persist_failure_outranks_approval_wait():
    decision = decide_next(
        ControlEvent.TOOLS_COMPLETED,
        ControlState(approval_persist_failed=True, approval_required=True))
    assert decision.status is RunStatus.PERSISTENCE_ERROR
    assert decision.reason == "approval request persistence failed"


def test_context_limit_circuit_outranks_targeted_recovery():
    decision = decide_next(
        ControlEvent.MODEL_CONTEXT_LIMIT,
        ControlState(compaction_circuit_open=True,
                     targeted_recovery_used=True))
    assert decision.status is RunStatus.BUDGET_EXCEEDED
    assert decision.reason == "context compaction circuit breaker open"


def test_connection_stop_outranks_fallback_switch():
    decision = decide_next(
        ControlEvent.MODEL_CONNECTION_FAILURE,
        ControlState(retry_permitted=False, fallback_available=True,
                     connection_streak=3, fallback_threshold=3))
    assert decision.action is NextAction.STOP
    assert decision.status is RunStatus.MODEL_ERROR
    assert decision.reason == (
        "connection failure not retryable: no fallback configured or "
        "fallback already used")


def test_exhausted_budget_outranks_model_budget_row():
    decision = decide_next(
        ControlEvent.MODEL_OTHER_ERROR,
        ControlState(budget_exhausted=True, budget_reason="global_wallet",
                     model_budget_exhausted=True))
    assert decision.status is RunStatus.BUDGET_EXCEEDED
    assert decision.reason == "global_wallet"


# ── Boundaries ──────────────────────────────────────────────────────────────


def test_turn_limit_uses_inclusive_turn_and_truthy_cap():
    stopped = decide_next(
        ControlEvent.TURN_LIMIT,
        ControlState(turn=3, max_turns=3, needs_followup=True))
    assert stopped.status is RunStatus.MAX_TURNS

    below = decide_next(
        ControlEvent.TURN_LIMIT,
        ControlState(turn=2, max_turns=3, needs_followup=True))
    assert below.action is NextAction.CONTINUE

    uncapped = decide_next(
        ControlEvent.TURN_LIMIT,
        ControlState(turn=9, max_turns=0, needs_followup=True))
    assert uncapped.action is NextAction.CONTINUE


def test_turn_limit_treats_any_truthy_cap_as_a_cap():
    decision = decide_next(
        ControlEvent.TURN_LIMIT,
        ControlState(turn=0, max_turns=-1, needs_followup=True))
    assert decision.status is RunStatus.MAX_TURNS


def test_fallback_threshold_is_inclusive():
    def action(streak, threshold=3, available=True):
        return decide_next(
            ControlEvent.MODEL_CONNECTION_FAILURE,
            ControlState(retry_permitted=True, fallback_available=available,
                         connection_streak=streak,
                         fallback_threshold=threshold)).action

    assert action(2) is NextAction.RETRY
    assert action(3) is NextAction.SWITCH_FALLBACK
    assert action(4) is NextAction.SWITCH_FALLBACK
    assert action(5, threshold=0) is NextAction.SWITCH_FALLBACK
    assert action(5, available=False) is NextAction.RETRY


def test_connection_failure_without_retry_permission_stops_even_at_threshold():
    decision = decide_next(
        ControlEvent.MODEL_CONNECTION_FAILURE,
        ControlState(connection_streak=99, fallback_threshold=3,
                     fallback_available=True, retry_permitted=False))
    assert decision.action is NextAction.STOP
    assert decision.status is RunStatus.MODEL_ERROR


# ── Default branch ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("event", [None, "turn_limit", 42, ["turn_limit"],
                                  object()])
def test_input_outside_the_table_yields_the_continue_default(event):
    decision = decide_next(event, ControlState())
    assert (decision.action, decision.status, decision.reason) == CONTINUE


def test_global_rows_still_apply_to_an_input_outside_the_table():
    decision = decide_next(None, ControlState(journal_error="disk full"))
    assert decision.status is RunStatus.PERSISTENCE_ERROR
    assert decision.reason == "disk full"


def test_empty_state_continues_with_unset_status_and_reason():
    decision = decide_next(ControlEvent.TURN_BOUNDARY, ControlState())
    assert decision.action is NextAction.CONTINUE
    assert decision.status is None
    assert decision.reason == ""
