"""Web Goal rollback keeps SQLite as the authoritative transition source."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import time
from unittest.mock import patch

import pytest

from oi_core import (
    BinaryGrade,
    BinaryScore,
    ContextHandoff,
    GoalContractBundle,
    GoalContractBundleSet,
    GoalState,
    HandoffConfirmation,
    HandoffRollbackCheckpoint,
)
from oi_core.contracts import ModelResponse
from oi_core.engineer_envelope import BinaryRubric, EngineerTaskEnvelope
from oi_core.intent_contract import IntentSlice
from harness.tools.web_chat.goal_bridge import WebGoalTaskAdapter
from harness.tools.web_chat.server import ChatSession


class _FakeModel:
    model = "offline-model"
    output_token_limit = 4096

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, messages):
        self.calls += 1
        return ModelResponse(text="unexpected", input_tokens=1, output_tokens=1)

    def complete_with_context(self, messages, request_context):
        return self.complete(messages)

    def estimate_request_tokens(self, messages, output_tokens: int = 0) -> int:
        return 16

    def format_tool_results(self, results):
        return []


class _RecordingModel(_FakeModel):
    def __init__(self) -> None:
        super().__init__()
        self.requests: list[list[dict]] = []

    def complete_with_context(self, messages, request_context):
        self.requests.append([dict(item) for item in messages])
        return super().complete_with_context(messages, request_context)


class _FakeExecutor:
    def execute(self, call):
        raise AssertionError("rollback tests must not execute tools")


def _bundle() -> GoalContractBundle:
    intent = IntentSlice(
        intent_id="intent-web-rollback",
        parent_goal_id="goal-web-rollback",
        parent_intent_hash="a" * 64,
        step_id="step-web-rollback",
        objective="只读取授权文件",
        authorization_scope=("workspace/a.txt",),
        prohibitions=("read unauthorized paths",),
        acceptance="file exists",
        status="active",
        generation=1,
    )
    envelope = EngineerTaskEnvelope(
        task_id="task-web-rollback",
        goal_id="goal-web-rollback",
        generation=1,
        intent_slice=intent,
        tool_allowlist=("read_file",),
        path_allowlist=("workspace/a.txt",),
        acceptance_rubric=(
            BinaryRubric("exists", "authorized file is readable", ("tool_success",)),
        ),
        required_evidence=("tool_success",),
        report_schema="oi.engineer.report.v1",
    )
    old_handoff = ContextHandoff(
        handoff_id="handoff-web-old",
        source_provider="svip",
        source_model_id="deepseek-v4.1-flash-1214",
        target_provider="svip",
        target_model_id="gpt-6.3-astra",
        source_generation=1,
        sparse_intent_hash=intent.intent_hash,
        context_digest_sha256="b" * 64,
        handoff_mode="replay_prefix",
        context_window_tokens=2048,
        observed_ratio=0.8,
        threshold_ratio=0.8,
        reason="confirmed old handoff",
    )
    return GoalContractBundle(intent, envelope, old_handoff)


def _rollback_state(
        bundle: GoalContractBundle,
        *,
        failure_classification: str = "",
        failure_count: int = 3,
) -> tuple[GoalState, ContextHandoff]:
    old_handoff = bundle.context_handoff
    assert old_handoff is not None
    confirmation = HandoffConfirmation.for_contract(
        old_handoff,
        bundle.intent_slice,
        bundle.engineer_envelope,
    ).confirmation_sha256
    grade = BinaryGrade.from_envelope(
        bundle.engineer_envelope,
        (BinaryScore("exists", 1, ("tool_success",)),),
        "automated_check",
    )
    prior = GoalState(
        status="paused",
        goal_id=bundle.intent_slice.parent_goal_id,
        objective=bundle.intent_slice.objective,
        acceptance=bundle.intent_slice.acceptance,
        phase="awaiting_next_step",
        next_action="continue",
        beat_count=5,
        progress_revision=3,
        stagnation_count=1,
        failure_count=2,
        evidence_refs=("evidence-web-1",),
        checkpoint_ref="cp-old",
        reason="old checkpoint",
        revision=7,
        intent_hash=bundle.intent_hash,
        envelope_hash=bundle.envelope_hash,
        handoff_id=old_handoff.handoff_id,
        context_handoff=old_handoff,
        handoff_confirmed=True,
        handoff_confirmation_sha256=confirmation,
        task_id=bundle.engineer_envelope.task_id,
        task_generation=1,
        last_grade=grade,
    )
    new_handoff = replace(
        old_handoff,
        handoff_id="handoff-web-new",
        context_digest_sha256="c" * 64,
        reason="pending replacement handoff",
    )
    rollback = HandoffRollbackCheckpoint.capture(
        prior, for_handoff_id=new_handoff.handoff_id,
    )
    current = GoalState(
        status="needs_reconciliation",
        goal_id=prior.goal_id,
        objective=prior.objective,
        acceptance=prior.acceptance,
        phase="context_handoff",
        next_action="recover",
        beat_count=8,
        progress_revision=5,
        stagnation_count=2,
        failure_count=failure_count,
        evidence_refs=("evidence-web-1", "evidence-web-2"),
        checkpoint_ref="context-handoff:handoff-web-new",
        last_verified_at=321.0,
        reason="handoff_confirmation_response_missing",
        failure_classification=failure_classification,
        revision=11,
        intent_hash=bundle.intent_hash,
        envelope_hash=bundle.envelope_hash,
        handoff_id=new_handoff.handoff_id,
        context_handoff=new_handoff,
        handoff_confirmed=False,
        handoff_confirmation_sha256="",
        handoff_rollback=rollback,
        task_id=prior.task_id,
        task_generation=1,
        last_grade=grade,
    )
    return current, new_handoff


def _new_session(
        root: Path,
        *,
        bundle: GoalContractBundle | None = None,
        adapter: _FakeModel | None = None,
) -> ChatSession:
    return ChatSession(
        root,
        adapter=adapter if adapter is not None else _FakeModel(),
        executor=_FakeExecutor(),
        use_journal=True,
        defer_catalog=True,
        goal_contract_bundle=bundle,
    )


def _seed_session(
        root: Path,
        *,
        failure_classification: str = "",
        failure_count: int = 3,
        adapter: _FakeModel | None = None,
) -> tuple[ChatSession, GoalState, GoalContractBundle]:
    session = _new_session(root, adapter=adapter)
    base = _bundle()
    state, _ = _rollback_state(
        base,
        failure_classification=failure_classification,
        failure_count=failure_count,
    )
    current = GoalContractBundle(
        base.intent_slice,
        base.engineer_envelope,
        state.context_handoff,
    )
    task_id = current.engineer_envelope.task_id
    request_id = WebGoalTaskAdapter.request_id_for(
        session.session_id,
        state.goal_id,
        current.intent_slice.generation,
        task_id,
    )
    session.store.create_task_with_goal_snapshot(
        session.session_id,
        task_id,
        request_id,
        {"max_tokens": 2048, "max_beats": 8},
        state.to_dict(),
        status="needs_reconciliation",
        checkpoint_ref=state.checkpoint_ref,
    )
    (session.journal_dir / "goal-state.json").write_text(
        json.dumps(state.to_dict(), ensure_ascii=False),
        encoding="utf-8",
    )
    session.goal_contract_bundle = current
    session.goal_contract_bundle_set = GoalContractBundleSet((current,))
    session._goal = {
        "goal_id": state.goal_id,
        "objective": state.objective,
        "acceptance": state.acceptance,
        "status": "needs_reconciliation",
        "phase": state.phase,
        "next_action": state.next_action,
        "beat_count": state.beat_count,
        "generation": 2,
        "checkpoint_ref": state.checkpoint_ref,
        "evidence_refs": list(state.evidence_refs),
        "owner": "",
        "run_id": "",
        "reason": state.reason,
        "failure_classification": state.failure_classification,
        "can_resume": True,
        "execution": {"budget": {"max_tokens": 2048, "max_beats": 8}},
        "task_id": task_id,
        "task_status": "needs_reconciliation",
        "task_generation": 1,
        "contract_bound": True,
        "intent_hash": state.intent_hash,
        "envelope_hash": state.envelope_hash,
        "handoff_id": state.handoff_id,
        "last_grade": state.last_grade.to_dict(),
        "verifier_descriptor": None,
        "goal_verifier_descriptor": None,
    }
    with session.lock:
        assert session._persist_goal_locked()
    return session, state, current


def _wait_idle(session: ChatSession, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not session.busy:
            return
        time.sleep(0.01)
    raise AssertionError("session did not become idle")


def _save_budget_checkpoint(session: ChatSession, budget: dict) -> int:
    return session.store.save_checkpoint(
        session.session_id,
        {
            "unfinished_calls": [],
            "pending_approvals": [],
            "budget": budget,
            "subtask_refs": [],
        },
    )


def _assert_rolled_back(
        session: ChatSession,
        result: dict,
        original: GoalState,
        current: GoalContractBundle,
) -> None:
    assert original.handoff_rollback is not None
    restored_bundle = GoalContractBundle(
        current.intent_slice,
        current.engineer_envelope,
        original.handoff_rollback.context_handoff,
    )
    assert result["ok"] is True
    assert result["rolled_back"] is True
    assert result["resumed"] is False
    goal = result["goal"]
    assert goal["status"] == "paused"
    assert goal["phase"] == "awaiting_next_step"
    assert goal["next_action"] == "continue"
    assert goal["reason"] == "old checkpoint"
    assert goal["failure_classification"] == ""
    assert goal["task_status"] == "running"
    assert goal["task_id"] == original.task_id
    assert goal["task_generation"] == original.task_generation
    assert goal["handoff_id"] == restored_bundle.handoff_id
    assert goal["checkpoint_ref"] == "cp-old"
    assert "handoff_rollback" not in goal
    assert "context_handoff" not in goal
    assert "handoff_rollback" not in json.dumps(
        session.goal_snapshot(), ensure_ascii=False,
    )

    snapshot = session.store.get_goal_snapshot(original.task_id)
    assert snapshot is not None
    restored = GoalState.from_dict(snapshot["state"])
    assert restored.status == "paused"
    assert restored.handoff_id == restored_bundle.handoff_id
    assert restored.context_handoff == restored_bundle.context_handoff
    assert restored.handoff_confirmed is True
    assert restored.handoff_rollback is None
    assert restored.revision == original.revision + 1
    for field in (
            "beat_count", "progress_revision", "stagnation_count",
            "failure_count", "evidence_refs", "last_grade", "task_id",
            "task_generation"):
        assert getattr(restored, field) == getattr(original, field)
    task = session.store.get_task(original.task_id)
    assert task["status"] == "running"
    assert task["checkpoint_ref"] == "cp-old"
    assert task["generation"] == original.task_generation
    sidecar = GoalState.from_dict(json.loads(
        (session.journal_dir / "goal-state.json").read_text(encoding="utf-8")
    ))
    assert sidecar == restored
    assert session.goal_contract_bundle == restored_bundle
    assert session.goal_contract_bundle_set.bundles == (restored_bundle,)


def _assert_no_runtime_started(session: ChatSession):
    return (
        patch.object(
            session, "_start_durable_goal",
            side_effect=AssertionError("rollback must not start a Goal"),
        ),
        patch.object(
            session, "recover_session",
            side_effect=AssertionError("rollback must not recover a session"),
        ),
    )


def test_rollback_handoff_uses_sqlite_snapshot_without_starting_runtime(
        tmp_path: Path):
    session, original, current = _seed_session(tmp_path)
    start_patch, recover_patch = _assert_no_runtime_started(session)
    try:
        with start_patch, recover_patch:
            result = session.goal_action({"action": "rollback_handoff"})
        _assert_rolled_back(session, result, original, current)
        assert session.adapter.calls == 0
        assert any(
            event.get("kind") == "goal_state"
            and event.get("goal", {}).get("status") == "paused"
            for event in session.hub.snapshot()
        )
        repeated = session.goal_action({"action": "rollback_handoff"})
        assert repeated["ok"] is False
        assert repeated["error_code"] == "rollback_unavailable"
    finally:
        session.close()


def test_rollback_handoff_after_restart_uses_sqlite_authority(tmp_path: Path):
    first, original, current = _seed_session(tmp_path)
    assert first.close() is True
    session = _new_session(tmp_path, bundle=current)
    start_patch, recover_patch = _assert_no_runtime_started(session)
    try:
        assert session.goal_snapshot()["goal"]["status"] == "needs_reconciliation"
        with start_patch, recover_patch:
            result = session.goal_action({"action": "rollback_handoff"})
        _assert_rolled_back(session, result, original, current)
        assert session.adapter.calls == 0
    finally:
        session.close()


def test_rollback_handoff_cas_conflict_leaves_projections_unchanged(
        tmp_path: Path):
    session, original, current = _seed_session(tmp_path)
    snapshot_before = session.store.get_goal_snapshot(original.task_id)
    sidecar_before = (session.journal_dir / "goal-state.json").read_bytes()
    goal_before = json.loads(json.dumps(session.goal_snapshot()["goal"]))
    start_patch, recover_patch = _assert_no_runtime_started(session)
    try:
        with start_patch, recover_patch, patch.object(
            session.store,
            "commit_task_turn_with_goal_snapshot",
            return_value=False,
        ):
            result = session.goal_action({"action": "rollback_handoff"})
        assert result["ok"] is False
        assert result["error_code"] == "rollback_commit_conflict"
        assert (session.journal_dir / "goal-state.json").read_bytes() == sidecar_before
        snapshot_after = session.store.get_goal_snapshot(original.task_id)
        assert snapshot_after == snapshot_before
        assert session.goal_snapshot()["goal"] == goal_before
        assert session.goal_contract_bundle == current
        assert session.adapter.calls == 0
    finally:
        session.close()


def test_rollback_handoff_rejects_busy_and_non_confirmation_failure(
        tmp_path: Path):
    session, original, current = _seed_session(
        tmp_path, failure_classification="MODEL_REFUSAL",
    )
    sidecar_before = (session.journal_dir / "goal-state.json").read_bytes()
    snapshot_before = session.store.get_goal_snapshot(original.task_id)
    try:
        with session.lock:
            session.busy = True
        try:
            busy = session.goal_action({"action": "rollback_handoff"})
        finally:
            with session.lock:
                session.busy = False
        assert busy["ok"] is False
        assert busy["error_code"] == "busy"

        refused = session.goal_action({"action": "rollback_handoff"})
        assert refused["ok"] is False
        assert refused["error_code"] == "rollback_unavailable"
        assert (session.journal_dir / "goal-state.json").read_bytes() == sidecar_before
        assert session.store.get_goal_snapshot(original.task_id) == snapshot_before
        assert session.goal_contract_bundle == current
    finally:
        session.close()

    no_goal_root = tmp_path / "no-goal"
    no_goal_root.mkdir()
    no_goal = _new_session(no_goal_root)
    try:
        result = no_goal.goal_action({"action": "rollback_handoff"})
        assert result["ok"] is False
        assert result["error_code"] == "no_goal"
    finally:
        no_goal.close()


def test_rollback_then_resume_continues_from_restored_confirmed_handoff(
        tmp_path: Path):
    model = _RecordingModel()
    session, original, _ = _seed_session(
        tmp_path, failure_count=1, adapter=model,
    )
    try:
        _save_budget_checkpoint(session, {
            "max_attempts": None,
            "attempts_used": None,
            "max_tokens": 2048,
            "tokens_used": 0,
        })
        rolled = session.goal_action({"action": "rollback_handoff"})
        assert rolled["ok"] is True
        assert rolled["goal"]["status"] == "paused"

        resumed = session.goal_action(
            {"action": "resume", "message": "continue"},
        )
        assert resumed["ok"] is True
        assert resumed["resumed"] is True
        _wait_idle(session)

        assert model.calls == 1
        assert len(model.requests) == 1
        system = model.requests[0][0]
        assert system["role"] == "system"
        content = system["content"]
        assert "handoff-web-old" in content
        assert "handoff-web-new" not in content
        assert "接管确认协议" not in content

        goal = session.goal_snapshot()["goal"]
        assert goal["status"] == "paused"
        assert goal["phase"] == "verification"
        assert goal["reason"] == "awaiting_verification"
        assert goal["handoff_id"] == "handoff-web-old"
        assert goal["failure_classification"] == ""
        assert goal["beat_count"] == original.beat_count + 1
        assert goal["task_generation"] == original.task_generation + 1
        assert goal["task_status"] == "running"
        assert goal["can_resume"] is True
        assert goal["evidence_refs"] == ["evidence-web-1", "evidence-web-2"]

        snapshot = session.store.get_goal_snapshot(original.task_id)
        assert snapshot is not None
        restored = GoalState.from_dict(snapshot["state"])
        assert restored.handoff_confirmed is True
        assert restored.handoff_rollback is None
        assert (
            restored.context_handoff
            == original.handoff_rollback.context_handoff
        )
        assert restored.evidence_refs == original.evidence_refs
        assert restored.last_grade == original.last_grade
        task = session.store.get_task(original.task_id)
        assert task["status"] == "running"
        assert task["generation"] == original.task_generation + 1
    finally:
        session.close()


@pytest.mark.parametrize(
    ("budget", "expected_reason"),
    [
        (None, "budget_snapshot_missing"),
        ({}, "budget_snapshot_incomplete"),
    ],
)
def test_resume_after_rollback_requires_complete_budget_snapshot(
        tmp_path: Path, budget, expected_reason: str):
    session, original, _ = _seed_session(tmp_path, failure_count=1)
    try:
        if budget is not None:
            _save_budget_checkpoint(session, budget)
        assert session.goal_action(
            {"action": "rollback_handoff"},
        )["ok"] is True

        resumed = session.goal_action(
            {"action": "resume", "message": "continue"},
        )
        assert resumed["ok"] is True
        _wait_idle(session)

        assert session.adapter.calls == 0
        goal = session.goal_snapshot()["goal"]
        assert goal["status"] == "needs_reconciliation"
        assert goal["phase"] == "reconciliation"
        assert goal["reason"] == expected_reason
        assert goal["handoff_id"] == "handoff-web-old"
        assert goal["can_resume"] is False
    finally:
        session.close()


@pytest.mark.parametrize(
    ("budget", "expected_reason"),
    [
        (None, "budget_snapshot_missing"),
        ({}, "budget_snapshot_incomplete"),
    ],
)
def test_budget_gate_reconciliation_requires_confirmation_and_continues(
        tmp_path: Path, budget, expected_reason: str):
    model = _RecordingModel()
    session, original, _ = _seed_session(
        tmp_path, failure_count=1, adapter=model,
    )
    try:
        if budget is not None:
            _save_budget_checkpoint(session, budget)
        assert session.goal_action(
            {"action": "rollback_handoff"},
        )["ok"] is True
        assert session.goal_action(
            {"action": "resume", "message": "continue"},
        )["ok"] is True
        _wait_idle(session)
        assert model.calls == 0
        goal = session.goal_snapshot()["goal"]
        assert goal["status"] == "needs_reconciliation"
        assert goal["reason"] == expected_reason

        without_budget = session.goal_action({
            "action": "continue_after_reconciliation",
            "confirmed": True,
            "evidence": "operator reconciled budget gate",
        })
        assert without_budget["ok"] is False
        assert without_budget["error_code"] == "budget_confirmation_required"
        assert model.calls == 0
        goal = session.goal_snapshot()["goal"]
        assert goal["status"] == "needs_reconciliation"
        assert goal["reason"] == expected_reason

        reconciled = session.goal_action({
            "action": "continue_after_reconciliation",
            "confirmed": True,
            "evidence": "operator confirmed existing finite budget",
            "budget_confirmed": True,
        })
        assert reconciled["ok"] is True
        assert reconciled["budget_reconfirmed"] is True
        _wait_idle(session)

        assert model.calls == 1
        goal = session.goal_snapshot()["goal"]
        assert goal["status"] == "paused"
        assert goal["phase"] == "verification"
        assert goal["reason"] == "awaiting_verification"
        assert goal["handoff_id"] == "handoff-web-old"
        assert goal["failure_classification"] == ""
        assert goal["task_status"] == "running"
        assert goal["task_generation"] == original.task_generation
        snapshot = session.store.get_goal_snapshot(original.task_id)
        assert snapshot is not None
        restored = GoalState.from_dict(snapshot["state"])
        assert restored.status == "paused"
        assert restored.reason == "awaiting_verification"
        assert any(
            item.startswith("manual_reconciliation:")
            for item in restored.evidence_refs
        )
        task = session.store.get_task(original.task_id)
        assert task["status"] == "running"
        assert task["generation"] == original.task_generation
    finally:
        session.close()


def test_reconciliation_without_pending_start_rejects_non_budget_reason(
        tmp_path: Path):
    model = _RecordingModel()
    session, original, _ = _seed_session(
        tmp_path, failure_count=1, adapter=model,
    )
    try:
        result = session.goal_action({
            "action": "continue_after_reconciliation",
            "confirmed": True,
            "evidence": "operator confirmed",
            "budget_confirmed": True,
        })
        assert result["ok"] is False
        assert result["error_code"] == "reconciliation_binding_mismatch"
        assert model.calls == 0
        task = session.store.get_task(original.task_id)
        assert task["status"] == "needs_reconciliation"
    finally:
        session.close()
