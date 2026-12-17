"""B3 atoms: critical-event policy and the plan_review emit channel.

Locks two facts: critical kinds are a single source of truth here; and
record_plan_review routes through the runtime emitter when one is supplied,
while the no-emit path keeps today's direct store write with run-event fallback.
"""
from __future__ import annotations

import pytest

from oi_core.observability.event_policy import CRITICAL_EVENT_KINDS, must_flush
from oi_core.plan_review import PlanReviewReport, record_plan_review
from oi_core.storage import SQLiteRuntimeStore


def _report() -> PlanReviewReport:
    return PlanReviewReport((), (), ())


def test_critical_kinds_are_critical():
    """终态/对账类关键 kind 必须判 must_flush；清单以仓库实际 kind 为准。"""
    for kind in (
        "run_summary", "needs_reconciliation", "run_waiting_approval",
        "run_stopped", "model_fallback", "budget_exceeded", "runtime_error",
        "checkpoint_failed", "approval_resumed", "turn_limit",
        "summary_persist_failed", "context_window_exceeded", "model_blocked",
        "intent_arbitration",
    ):
        assert must_flush(kind) is True
        assert kind in CRITICAL_EVENT_KINDS


def test_observational_kinds_are_non_critical():
    """纯观测流与复核事件不是关键 kind，将来可以随批量延迟刷写。"""
    for kind in (
        "plan_review", "tool_started", "tool_completed", "model_completed",
        "context_compacted", "context_window_pressure", "answer",
        "output_truncated", "budget_warn",
    ):
        assert must_flush(kind) is False


def test_record_plan_review_routes_through_emit_when_supplied():
    """传入 emit：事件走运行时发射器，旁路不再直写 store。"""
    captured: list[tuple[str, dict]] = []

    def emit(kind: str, **payload):
        captured.append((kind, payload))
        return {"kind": kind}

    record_plan_review(
        store=None, session_id="s1", run_id="r1", report=_report(), emit=emit,
    )
    assert len(captured) == 1
    kind, payload = captured[0]
    assert kind == "plan_review"
    assert set(payload) == {"compliance", "deviation", "omission", "summary"}
    assert payload["summary"] == {"compliance": 0, "deviation": 0, "omission": 0}


def test_record_plan_review_without_emit_keeps_direct_store_write(tmp_path):
    """不传 emit：维持今天的 append_event 直写行为，旧调用方无需改动。"""
    db = SQLiteRuntimeStore(tmp_path / "store.sqlite3")
    try:
        db.create_session("s1", {"workspace": "/tmp"})
        db.begin_run("s1", "r1", [{"role": "user", "content": "hi"}])
        record_plan_review(db, "s1", "r1", _report())
        events = db.list_events("s1")
        # seq 1 为 begin_run 同事务写入的 run_started，plan_review 为第二条。
        assert len(events) == 2
        assert events[1]["kind"] == "plan_review"
    finally:
        db.close()
