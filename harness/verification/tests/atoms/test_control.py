"""Stop/continue decision atoms: validity, robustness, efficiency, ablation."""
from __future__ import annotations

import time

from oi_core.contracts import RunStatus
from oi_core.engine.control import (
    ControlEvent,
    ControlState,
    NextAction,
    decide_next,
)


def state(**kwargs):
    return ControlState(**kwargs)


def test_idle_turn_boundary_continues():
    assert decide_next(ControlEvent.TURN_BOUNDARY, state()).action is NextAction.CONTINUE


def test_deadline_stops():
    decision = decide_next(ControlEvent.TURN_BOUNDARY, state(deadline_reached=True))
    assert decision.action is NextAction.STOP
    assert decision.status is RunStatus.DEADLINE_EXCEEDED


def test_cancellation_stops():
    decision = decide_next(ControlEvent.TURN_BOUNDARY, state(cancelled=True))
    assert decision.action is NextAction.STOP
    assert decision.status is RunStatus.CANCELLED


def test_exhausted_budget_stops():
    decision = decide_next(ControlEvent.TURN_BOUNDARY,
                           state(budget_exhausted=True, budget_reason="model_tokens"))
    assert decision.status is RunStatus.BUDGET_EXCEEDED
    assert decision.reason == "model_tokens"


def test_journal_failure_outranks_everything():
    decision = decide_next(
        ControlEvent.TOOLS_COMPLETED,
        state(journal_error="disk full", deadline_reached=True, cancelled=True,
              budget_exhausted=True))
    assert decision.status is RunStatus.PERSISTENCE_ERROR
    assert "disk full" in decision.reason


def test_protocol_error_stops():
    assert decide_next(ControlEvent.MODEL_PROTOCOL_ERROR, state()).status is RunStatus.PROTOCOL_ERROR


def test_other_model_error_stops():
    assert decide_next(ControlEvent.MODEL_OTHER_ERROR, state()).status is RunStatus.MODEL_ERROR


def test_other_model_error_budget_exhausted_stops_budget():
    """模型错误携带预算耗尽事实时归 BUDGET_EXCEEDED，reason 用预算文案。"""
    decision = decide_next(ControlEvent.MODEL_OTHER_ERROR,
                           state(model_budget_exhausted=True, budget_reason="model_tokens"))
    assert decision.action is NextAction.STOP
    assert decision.status is RunStatus.BUDGET_EXCEEDED
    assert decision.reason == "model_tokens"


def test_context_limit_compacts_before_circuit_opens():
    assert decide_next(ControlEvent.MODEL_CONTEXT_LIMIT, state()).action is NextAction.COMPACT_RETRY


def test_context_limit_after_recovery_stops_model_error():
    decision = decide_next(ControlEvent.MODEL_CONTEXT_LIMIT,
                           state(targeted_recovery_used=True))
    assert decision.status is RunStatus.MODEL_ERROR


def test_context_limit_with_open_circuit_stops_budget():
    decision = decide_next(ControlEvent.MODEL_CONTEXT_LIMIT,
                           state(compaction_circuit_open=True, targeted_recovery_used=True))
    assert decision.status is RunStatus.BUDGET_EXCEEDED


def test_connection_failure_retries_below_threshold():
    assert decide_next(ControlEvent.MODEL_CONNECTION_FAILURE,
                       state(connection_streak=2, fallback_threshold=3,
                             fallback_available=True, retry_permitted=True)).action is NextAction.RETRY


def test_connection_failure_switches_fallback_at_threshold():
    decision = decide_next(ControlEvent.MODEL_CONNECTION_FAILURE,
                           state(connection_streak=3, fallback_threshold=3,
                                 fallback_available=True, retry_permitted=True))
    assert decision.action is NextAction.SWITCH_FALLBACK


def test_connection_failure_stops_when_retry_not_permitted():
    # Even with a fallback advertised and streak at threshold, once no retry
    # channel remains the connection failure must stop before the fallback
    # branch can switch to the same model again.
    decision = decide_next(ControlEvent.MODEL_CONNECTION_FAILURE,
                           state(connection_streak=3, fallback_threshold=3,
                                 fallback_available=True, retry_permitted=False))
    assert decision.action is NextAction.STOP
    assert decision.status is RunStatus.MODEL_ERROR


def test_connection_failure_switches_fallback_when_retry_permitted():
    decision = decide_next(ControlEvent.MODEL_CONNECTION_FAILURE,
                           state(connection_streak=3, fallback_threshold=3,
                                 fallback_available=True, retry_permitted=True))
    assert decision.action is NextAction.SWITCH_FALLBACK


def test_unknown_side_effect_outranks_approval():
    decision = decide_next(ControlEvent.TOOLS_COMPLETED,
                           state(side_effect_unknown=True, approval_required=True))
    assert decision.status is RunStatus.NEEDS_RECONCILIATION


def test_approval_persist_failure_outranks_approval_wait():
    decision = decide_next(ControlEvent.TOOLS_COMPLETED,
                           state(approval_persist_failed=True, approval_required=True))
    assert decision.status is RunStatus.PERSISTENCE_ERROR


def test_approval_required_waits():
    decision = decide_next(ControlEvent.TOOLS_COMPLETED, state(approval_required=True))
    assert decision.status is RunStatus.WAITING_APPROVAL


def test_tools_completed_without_flags_continues():
    assert decide_next(ControlEvent.TOOLS_COMPLETED, state()).action is NextAction.CONTINUE


def test_turn_limit_stops_only_when_followup_pending():
    stopped = decide_next(ControlEvent.TURN_LIMIT,
                          state(turn=3, max_turns=3, needs_followup=True))
    assert stopped.status is RunStatus.MAX_TURNS
    fine = decide_next(ControlEvent.TURN_LIMIT,
                       state(turn=3, max_turns=3, needs_followup=False))
    assert fine.action is NextAction.CONTINUE


def test_turn_limit_ignored_without_cap():
    assert decide_next(ControlEvent.TURN_LIMIT,
                       state(turn=5, max_turns=0, needs_followup=True)).action is NextAction.CONTINUE


def test_deadline_outranks_cancellation():
    decision = decide_next(ControlEvent.TURN_BOUNDARY,
                           state(deadline_reached=True, cancelled=True))
    assert decision.status is RunStatus.DEADLINE_EXCEEDED


def test_cancellation_outranks_budget():
    decision = decide_next(ControlEvent.TURN_BOUNDARY,
                           state(cancelled=True, budget_exhausted=True))
    assert decision.status is RunStatus.CANCELLED


def test_budget_outranks_event_outcome():
    decision = decide_next(ControlEvent.TOOLS_COMPLETED,
                           state(budget_exhausted=True, approval_required=True))
    assert decision.status is RunStatus.BUDGET_EXCEEDED


def test_decision_is_cheap():
    item = ControlState()
    started = time.perf_counter()
    for _ in range(100000):
        decide_next(ControlEvent.TURN_BOUNDARY, item)
    elapsed = time.perf_counter() - started
    assert elapsed < 1.5


def naive_decide(event, item):
    """Ablation: only cancellation and deadline were handled before this atom."""
    if item.cancelled:
        return NextAction.STOP
    if item.deadline_reached:
        return NextAction.STOP
    return NextAction.CONTINUE


def test_ablation_shows_stop_atom_is_necessary():
    samples = [
        (ControlEvent.MODEL_CONTEXT_LIMIT, state()),
        (ControlEvent.MODEL_PROTOCOL_ERROR, state()),
        (ControlEvent.MODEL_OTHER_ERROR, state()),
        (ControlEvent.MODEL_CONNECTION_FAILURE, state(connection_streak=3,
                                                      fallback_available=True)),
        (ControlEvent.TOOLS_COMPLETED, state(side_effect_unknown=True)),
        (ControlEvent.TOOLS_COMPLETED, state(approval_required=True)),
        (ControlEvent.TURN_LIMIT, state(turn=3, max_turns=3, needs_followup=True)),
        (ControlEvent.TURN_BOUNDARY, state(budget_exhausted=True)),
        (ControlEvent.TURN_BOUNDARY, state(journal_error="x")),
    ]

    baseline_misses = 0
    naive_misses = 0
    for event, item in samples:
        expected = decide_next(event, item)
        if item.cancelled or item.deadline_reached:
            naive_action = NextAction.STOP
        else:
            naive_action = NextAction.CONTINUE
        if expected.action is not naive_action and not (
                expected.action is NextAction.RETRY and naive_action is NextAction.CONTINUE):
            naive_misses += 1
    assert baseline_misses == 0
    assert naive_misses >= 7
