"""Pure unit tests for reconciliation decision logic and end-to-end store sanity."""
from __future__ import annotations

from dataclasses import FrozenInstanceError
import json
from pathlib import Path
from typing import Any

import pytest

from oi_core.contracts import ModelResponse, ToolCall, ToolResult
from oi_core.reconciliation_storage import (
    ReconciliationDecision,
    _ReconciliationDecision,
    _decide_reconciliation,
)
from oi_core.storage._core import SQLiteRuntimeStore
from oi_core.storage_common import RuntimeStoreError


def _valid_receipt(**overrides: Any) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "source": "ctfy_submissions_api",
        "record_id": "rec-1",
        "challenge_id": "chal-1",
        "question_id": "flag",
        "answer_sha256": "a" * 64,
        "submitted_at": "2026-12-01T00:00:00Z",
        "correct": True,
    }
    receipt.update(overrides)
    return receipt


def _decide_default(**overrides: Any) -> ReconciliationDecision:
    params: dict[str, Any] = {
        "session_id": "s1",
        "run_id": "r1",
        "call_id": "c1",
        "outcome": "completed",
        "evidence": "  confirmed in logs  ",
        "confirmed": True,
        "actor": "  operator-1  ",
        "session_status": "needs_reconciliation",
        "run_status": "needs_reconciliation",
        "run_outcome_json": json.dumps({"note": "existing"}),
        "invocation_name": "submit_flag",
        "invocation_state": "unknown",
        "arguments_json": json.dumps({"question_id": "flag", "flag": "FLAG{x}"}),
        "result_json": json.dumps({"status": "unknown", "error": "timeout"}),
        "has_other_unresolved_run_calls": False,
        "has_other_unresolved_session_calls": False,
        "has_pending_approval": False,
        "ui_state": {"origin": "panel"},
        "continuation_message": None,
        "platform_receipt": None,
        "now": 1234.5,
    }
    params.update(overrides)
    return _decide_reconciliation(**params)


def test_decision_dataclass_is_immutable() -> None:
    assert _ReconciliationDecision is ReconciliationDecision
    decision = _decide_default()
    with pytest.raises(FrozenInstanceError):
        decision.session_status = "broken"  # type: ignore[misc]


def test_pure_decide_valid_human_resolve_closes_run_and_session() -> None:
    decision = _decide_default(outcome="not_executed")

    assert decision.idempotent is False
    assert decision.close_run is True
    assert decision.run_status == "reconciled"
    assert decision.session_status == "idle"
    assert decision.run_outcome == {
        "note": "existing",
        "human_reconciliation_complete": True,
    }
    assert decision.result["status"] == "not_executed"
    assert decision.result["output"] == "Human reported operation was not executed"
    assert decision.result["human_reconciliation"] is True
    assert decision.result["human_reported_outcome"] == "not_executed"
    assert decision.result["evidence"] == "confirmed in logs"
    assert decision.result["actor"] == "operator-1"
    assert decision.result["reconciled_at"] == 1234.5
    assert decision.result["previous_uncertain_result"] == {
        "status": "unknown",
        "error": "timeout",
    }
    assert decision.audit is not None
    assert decision.audit["kind"] == "human_reconciliation"
    assert decision.audit["operation_id"] == "r1:c1"
    assert decision.audit["automatic_replay"] is False
    assert decision.ui_event_payload == {
        "kind": "reconciliation_state",
        "run_id": "r1",
        "call_id": "c1",
        "status": "idle",
        "automatic_replay": False,
        "origin": "panel",
    }
    payload = decision.response({"seq": 1})
    assert payload["idempotent"] is False
    assert payload["event"] == {"seq": 1}


def test_pure_decide_partial_run_and_pending_approval_states() -> None:
    partial_run = _decide_default(has_other_unresolved_run_calls=True)
    assert partial_run.close_run is False
    assert partial_run.run_status == "needs_reconciliation"
    assert partial_run.session_status == "needs_reconciliation"
    assert partial_run.run_outcome is None

    other_run_pending = _decide_default(
        has_other_unresolved_run_calls=False,
        has_other_unresolved_session_calls=True,
    )
    assert other_run_pending.close_run is True
    assert other_run_pending.run_status == "reconciled"
    assert other_run_pending.session_status == "needs_reconciliation"

    waiting = _decide_default(has_pending_approval=True)
    assert waiting.close_run is True
    assert waiting.session_status == "waiting_approval"


def test_pure_decide_platform_receipt_outcomes() -> None:
    accepted = _decide_default(platform_receipt=_valid_receipt(correct=True))
    assert accepted.result["status"] == "completed"
    assert accepted.result["authoritative_receipt"] is True
    assert accepted.result["human_reconciliation"] is False
    assert accepted.result["output"].startswith("✅ CORRECT")
    assert accepted.audit is not None
    assert accepted.audit["kind"] == "platform_receipt_reconciliation"

    rejected = _decide_default(platform_receipt=_valid_receipt(correct=False))
    assert rejected.result["status"] == "failed"
    assert rejected.result["error"] == "platform submission history confirms rejection"
    assert rejected.result["output"].startswith("❌ WRONG")


def test_pure_decide_idempotent_replay_and_conflict_rejection() -> None:
    saved_human = json.dumps({
        "human_reconciliation": True,
        "human_reported_outcome": "completed",
        "evidence": "confirmed in logs",
        "actor": "operator-1",
    })
    replay = _decide_default(
        invocation_state="reconciled_result_committed",
        session_status="idle",
        run_status="reconciled",
        result_json=saved_human,
    )
    assert replay.idempotent is True
    assert replay.run_status == "reconciled"
    assert replay.session_status == "idle"
    assert "event" not in replay.response({"seq": 99})

    with pytest.raises(RuntimeStoreError, match="different reconciliation"):
        _decide_default(
            invocation_state="reconciled_result_committed",
            result_json=saved_human,
            evidence="different evidence",
        )
    with pytest.raises(RuntimeStoreError, match="different reconciliation"):
        _decide_default(
            invocation_state="reconciled_result_committed",
            result_json=saved_human,
            actor="other-operator",
        )
    with pytest.raises(RuntimeStoreError, match="different reconciliation"):
        _decide_default(
            invocation_state="reconciled_result_committed",
            result_json=saved_human,
            outcome="not_executed",
        )

    receipt = _valid_receipt()
    saved_receipt = json.dumps({
        "authoritative_receipt": True,
        "platform_receipt": receipt,
    })
    receipt_replay = _decide_default(
        invocation_state="reconciled_result_committed",
        result_json=saved_receipt,
        platform_receipt=receipt,
    )
    assert receipt_replay.idempotent is True
    with pytest.raises(RuntimeStoreError, match="different reconciliation"):
        _decide_default(
            invocation_state="reconciled_result_committed",
            result_json=saved_receipt,
            platform_receipt=_valid_receipt(record_id="rec-2"),
        )


@pytest.mark.parametrize(
    "kwargs, match",
    [
        ({"confirmed": False}, "explicit confirmation is required"),
        ({"outcome": "failed"}, "outcome must be completed or not_executed"),
        ({"evidence": "   "}, "evidence must contain 1 to 8000 characters"),
        ({"actor": ""}, "actor must contain 1 to 128 characters"),
        ({"ui_state": ["bad"]}, "ui_state must be an object"),
        ({"continuation_message": "bad"}, "continuation_message must be an object"),
        (
            {"outcome": "not_executed", "platform_receipt": _valid_receipt()},
            "invalid platform receipt fields",
        ),
        (
            {"platform_receipt": _valid_receipt(source="   ")},
            "platform receipt source must be non-empty text",
        ),
        (
            {"platform_receipt": _valid_receipt(record_id="")},
            "platform receipt record_id must be non-empty text",
        ),
        (
            {"platform_receipt": _valid_receipt(answer_sha256="xyz")},
            "SHA-256 digest",
        ),
        (
            {"platform_receipt": _valid_receipt(correct="yes")},
            "correct must be a boolean",
        ),
        (
            {"invocation_state": "result_committed"},
            "not awaiting reconciliation",
        ),
        (
            {"session_status": "idle"},
            "not awaiting reconciliation",
        ),
        (
            {"arguments_json": "{not-json"},
            "tool call data is corrupt",
        ),
        (
            {"run_outcome_json": "[]"},
            "run outcome is corrupt",
        ),
    ],
)
def test_pure_decide_validation_and_corruption_guards(
    kwargs: dict[str, Any], match: str
) -> None:
    with pytest.raises(RuntimeStoreError, match=match):
        _decide_default(**kwargs)


def test_reconcile_tool_call_end_to_end_sanity(tmp_path: Path) -> None:
    store = SQLiteRuntimeStore(tmp_path / "runtime.sqlite3")
    try:
        store.create_session("s1", {"runtime": "core-v1"})
        store.begin_run("s1", "r1", [{"role": "user", "content": "submit"}])
        call = ToolCall("c1", "submit_flag", {"flag": "FLAG{test}"})
        store.commit_model_response(
            "s1",
            "r1",
            "t1",
            ModelResponse(
                text="submitting",
                tool_calls=(call,),
                history_items=({"role": "assistant", "content": "submitting"},),
            ),
        )
        store.start_tool_calls("r1", [call])
        result = ToolResult(
            "c1", "submit_flag", "unknown", "failed", "timed out", True
        )
        store.finish_tool_call("r1", result)
        store.commit_tool_results(
            "s1", "r1", [result], [{"role": "user", "content": "tool result"}]
        )
        store.finish_run("s1", "r1", "completed", {})

        resolved = store.reconcile_tool_call(
            "s1", "r1", "c1", "completed", "verified on platform", True, "operator"
        )
        assert resolved["status"] == "reconciled"
        assert resolved["idempotent"] is False
        assert resolved["run_status"] == "reconciled"
        assert resolved["session_status"] == "idle"
        assert resolved["result"]["status"] == "completed"
        assert resolved["event"]["kind"] == "reconciliation_state"

        replayed = store.reconcile_tool_call(
            "s1", "r1", "c1", "completed", "verified on platform", True, "operator"
        )
        assert replayed["idempotent"] is True
        assert replayed["result"] == resolved["result"]

        with pytest.raises(RuntimeStoreError, match="different reconciliation"):
            store.reconcile_tool_call(
                "s1", "r1", "c1", "not_executed", "changed mind", True, "operator"
            )
    finally:
        store.close()
