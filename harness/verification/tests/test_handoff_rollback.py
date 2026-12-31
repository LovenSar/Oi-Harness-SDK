"""Deterministic contracts for restoring a confirmed ContextHandoff."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from oi_core import (
    BinaryGrade,
    BinaryScore,
    ContextHandoff,
    ContextHandoffError,
    DurableGoalRunner,
    GoalContractBundle,
    GoalController,
    GoalState,
    HandoffConfirmation,
    HandoffRollbackCheckpoint,
)
from oi_core.engineer_envelope import BinaryRubric, EngineerTaskEnvelope
from oi_core.goal import GoalSpec
from oi_core.intent_contract import IntentSlice


class _Adapter:
    def build_runtime(self, **kwargs):
        raise AssertionError("rollback tests must not start a runtime")

    def handle_result(self, result):
        raise AssertionError("rollback tests must not handle a result")

    def handle_skip(self):
        raise AssertionError("rollback tests must not handle a skip")


def _bundle(digest: str = "b" * 64) -> GoalContractBundle:
    intent = IntentSlice(
        intent_id="intent-rollback",
        parent_goal_id="goal-rollback",
        parent_intent_hash="a" * 64,
        step_id="step-rollback",
        objective="只读取授权文件",
        authorization_scope=("workspace/a.txt",),
        prohibitions=("read unauthorized paths",),
        acceptance="file exists",
        status="active",
        generation=2,
    )
    envelope = EngineerTaskEnvelope(
        task_id="task-rollback",
        goal_id="goal-rollback",
        generation=2,
        intent_slice=intent,
        tool_allowlist=("read_file",),
        path_allowlist=("workspace/a.txt",),
        acceptance_rubric=(
            BinaryRubric("exists", "authorized file is readable", ("tool_success",)),
        ),
        required_evidence=("tool_success",),
        report_schema="oi.engineer.report.v1",
    )
    handoff = ContextHandoff(
        handoff_id="handoff-old",
        source_provider="svip",
        source_model_id="deepseek-v4.1-flash-1214",
        target_provider="svip",
        target_model_id="gpt-6.3-astra",
        source_generation=2,
        sparse_intent_hash=intent.intent_hash,
        context_digest_sha256=digest,
        handoff_mode="replay_prefix",
        context_window_tokens=2048,
        observed_ratio=0.8,
        threshold_ratio=0.8,
        reason="confirmed prior handoff",
    )
    return GoalContractBundle(intent, envelope, handoff)


def _spec(bundle: GoalContractBundle) -> GoalSpec:
    return GoalSpec(
        goal_id="goal-rollback",
        objective=bundle.intent_slice.objective,
        acceptance=bundle.intent_slice.acceptance,
        max_beats=10,
        max_tokens=2048,
        contract_bundle=bundle,
    )


def _confirmed_state(bundle: GoalContractBundle) -> GoalState:
    handoff = bundle.context_handoff
    assert handoff is not None
    grade = BinaryGrade.from_envelope(
        bundle.engineer_envelope,
        (BinaryScore("exists", 1, ("tool_success",)),),
        "automated_check",
    )
    return GoalState(
        status="running",
        goal_id="goal-rollback",
        objective=bundle.intent_slice.objective,
        acceptance=bundle.intent_slice.acceptance,
        phase="awaiting_next_step",
        next_action="continue",
        beat_count=7,
        progress_revision=4,
        stagnation_count=1,
        failure_count=2,
        evidence_refs=("evidence-1",),
        checkpoint_ref="cp-old",
        last_verified_at=123.5,
        reason="old accepted checkpoint",
        revision=9,
        intent_hash=bundle.intent_hash,
        envelope_hash=bundle.envelope_hash,
        handoff_id=handoff.handoff_id,
        context_handoff=handoff,
        handoff_confirmed=True,
        handoff_confirmation_sha256=HandoffConfirmation.for_contract(
            handoff,
            bundle.intent_slice,
            bundle.engineer_envelope,
        ).confirmation_sha256,
        task_id="task-rollback",
        task_generation=2,
        last_grade=grade,
    )


def _rollback_fixture(
        path: Path,
        *,
        failure_classification: str = "",
        reason: str = "handoff_confirmation_response_missing",
) -> tuple[GoalController, GoalContractBundle, GoalState]:
    base = _bundle()
    path.write_text(
        json.dumps(_confirmed_state(base).to_dict(), ensure_ascii=False),
        encoding="utf-8",
    )
    controller = GoalController(path, _spec(base), _Adapter())
    controller.load_state()
    controller._on_runtime_event(SimpleNamespace(
        kind="context_compacted",
        payload={
            "trigger_estimated_tokens": 1600,
            "trigger_threshold_tokens": 1600,
            "context_window_tokens": 2048,
            "auto_compact_ratio": 0.8,
            "summary_sha256": "c" * 64,
        },
    ))
    pending = controller.load_state()
    assert pending.handoff_rollback is not None
    pending.status = "needs_reconciliation"
    pending.phase = "context_handoff"
    pending.next_action = "recover"
    pending.reason = reason
    pending.failure_classification = failure_classification
    controller._state = pending
    controller._write_state()
    return controller, base, controller.load_state()


def test_rollback_restores_prior_handoff_and_keeps_progress(tmp_path: Path):
    controller, base, failed = _rollback_fixture(tmp_path / "rollback.json")

    restored = controller.rollback_handoff()

    assert restored.context_handoff == base.context_handoff
    assert restored.handoff_id == base.handoff_id
    assert restored.handoff_confirmed is True
    assert restored.handoff_confirmation_sha256 == (
        failed.handoff_rollback.handoff_confirmation_sha256
    )
    assert restored.handoff_rollback is None
    assert restored.status == "paused"
    assert restored.phase == "awaiting_next_step"
    assert restored.next_action == "continue"
    assert restored.checkpoint_ref == "cp-old"
    assert restored.reason == "old accepted checkpoint"
    assert restored.failure_classification == ""
    assert restored.revision == failed.revision + 1
    for field in (
            "beat_count", "progress_revision", "stagnation_count",
            "failure_count", "evidence_refs", "last_grade", "task_id",
            "task_generation"):
        assert getattr(restored, field) == getattr(failed, field)
    assert controller.contract_bundle.context_handoff == base.context_handoff
    assert controller.spec.max_tokens == 2048
    assert GoalState.from_dict(json.loads(
        (tmp_path / "rollback.json").read_text(encoding="utf-8")
    )) == restored

    with pytest.raises(ValueError, match="confirmed handoff"):
        controller.rollback_handoff()


def test_ablation_without_checkpoint_cannot_restore_prior_handoff(
        tmp_path: Path):
    path = tmp_path / "without-checkpoint.json"
    controller, _, failed = _rollback_fixture(path)
    without_checkpoint = GoalState.from_dict(failed.to_dict())
    without_checkpoint.handoff_rollback = None
    path.write_text(
        json.dumps(without_checkpoint.to_dict(), ensure_ascii=False),
        encoding="utf-8",
    )
    before = path.read_bytes()

    with pytest.raises(ValueError, match="no handoff rollback checkpoint"):
        controller.rollback_handoff()

    assert path.read_bytes() == before
    pending = controller.load_state()
    assert pending.handoff_id == failed.handoff_id
    assert pending.handoff_confirmed is False


def test_rollback_atomic_callback_keeps_files_until_commit(tmp_path: Path):
    path = tmp_path / "atomic.json"
    controller, _, failed = _rollback_fixture(path)
    before = path.read_bytes()
    seen: list[dict] = []

    def reject(candidate):
        seen.append(dict(candidate))
        assert path.read_bytes() == before
        return False

    with pytest.raises(ValueError, match="persistence failed"):
        controller.rollback_handoff(persist=reject)
    assert seen[0]["status"] == "paused"
    assert seen[0]["revision"] == failed.revision + 1
    assert "handoff_rollback" not in seen[0]
    assert path.read_bytes() == before
    assert controller.load_state().handoff_rollback is not None

    def accept(candidate):
        assert path.read_bytes() == before
        assert candidate["revision"] == seen[0]["revision"]
        return True

    restored = controller.rollback_handoff(persist=accept)
    assert restored.revision == failed.revision + 1
    assert GoalState.from_dict(json.loads(
        path.read_text(encoding="utf-8")
    )) == restored


@pytest.mark.parametrize("classification", [
    "MODEL_REFUSAL",
    "PROVIDER_CONTENT_FILTER",
    "INCOMPLETE_REASONING",
    "TRANSPORT_ERROR",
])
def test_rollback_rejects_non_confirmation_failure_classes(
        tmp_path: Path, classification: str):
    path = tmp_path / f"{classification}.json"
    controller, _, _ = _rollback_fixture(
        path, failure_classification=classification,
    )
    before = path.read_bytes()

    with pytest.raises(ValueError, match="classification cannot roll back"):
        controller.rollback_handoff()
    assert path.read_bytes() == before


def test_rollback_rejects_terminal_or_unrelated_failure(tmp_path: Path):
    path = tmp_path / "terminal.json"
    controller, _, failed = _rollback_fixture(path)
    terminal = GoalState.from_dict(failed.to_dict())
    terminal.status = "completed"
    terminal_payload = json.dumps(terminal.to_dict(), ensure_ascii=False)
    path.write_text(terminal_payload, encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="terminal"):
        controller.rollback_handoff()
    assert path.read_bytes() == before

    path2 = tmp_path / "reason.json"
    other, _, _ = _rollback_fixture(path2, reason="binary_grade_rejected")
    with pytest.raises(ValueError, match="not a handoff confirmation failure"):
        other.rollback_handoff()


def test_successful_confirmation_clears_rollback_checkpoint(tmp_path: Path):
    controller, _, _ = _rollback_fixture(tmp_path / "confirm.json")
    bundle = controller.contract_bundle
    assert bundle is not None and bundle.context_handoff is not None
    confirmation = HandoffConfirmation.for_contract(
        bundle.context_handoff,
        bundle.intent_slice,
        bundle.engineer_envelope,
    )

    confirmed = controller.confirm_handoff(confirmation=confirmation)

    assert confirmed.handoff_confirmed is True
    assert confirmed.handoff_rollback is None
    assert confirmed.handoff_confirmation_sha256 == (
        confirmation.confirmation_sha256
    )


def test_seeded_first_handoff_has_no_rollback_checkpoint(tmp_path: Path):
    bundle = _bundle()
    state = GoalState(
        status="paused",
        goal_id="goal-rollback",
        objective=bundle.intent_slice.objective,
        acceptance=bundle.intent_slice.acceptance,
        phase="context_handoff",
        next_action="takeover",
        revision=3,
        intent_hash=bundle.intent_hash,
        envelope_hash=bundle.envelope_hash,
        handoff_id=bundle.handoff_id,
        context_handoff=bundle.context_handoff,
        handoff_confirmed=False,
    )
    path = tmp_path / "seeded.json"
    path.write_text(json.dumps(state.to_dict()), encoding="utf-8")
    controller = GoalController(path, _spec(bundle), _Adapter())
    controller.load_state()

    controller._on_runtime_event(SimpleNamespace(
        kind="context_compacted",
        payload={
            "trigger_estimated_tokens": 1600,
            "trigger_threshold_tokens": 1600,
            "context_window_tokens": 2048,
            "auto_compact_ratio": 0.8,
            "summary_sha256": "d" * 64,
        },
    ))

    pending = controller.load_state()
    assert pending.handoff_confirmed is False
    assert pending.handoff_id != bundle.handoff_id
    assert pending.handoff_rollback is None


def test_provider_cache_never_becomes_rollback_checkpoint():
    handoff = ContextHandoff(
        handoff_id="handoff-cache",
        source_provider="svip",
        source_model_id="deepseek-v4.1-flash-1214",
        target_provider="svip",
        target_model_id="deepseek-v4.1-flash-1214",
        source_generation=2,
        sparse_intent_hash="a" * 64,
        context_digest_sha256="b" * 64,
        handoff_mode="provider_cache",
        cache_handle="cache-handle",
        provider_cache_binding_sha256="c" * 64,
        cached_input_tokens=800,
        uncached_input_tokens=200,
        context_window_tokens=1000,
        observed_ratio=0.8,
        threshold_ratio=0.8,
        reason="cache",
    )
    state = SimpleNamespace(
        phase="awaiting_next_step",
        next_action="continue",
        checkpoint_ref="cp",
        reason="confirmed",
        handoff_id=handoff.handoff_id,
        context_handoff=handoff,
        handoff_confirmed=True,
        handoff_confirmation_sha256="d" * 64,
        intent_hash="a" * 64,
        envelope_hash="e" * 64,
    )

    with pytest.raises(ContextHandoffError, match="persisted handoff"):
        HandoffRollbackCheckpoint.capture(
            state, for_handoff_id="handoff-next",
        )


def test_rollback_checkpoint_rejects_tampering(tmp_path: Path):
    controller, _, failed = _rollback_fixture(tmp_path / "tamper.json")
    checkpoint = failed.handoff_rollback
    assert checkpoint is not None
    payload = checkpoint.to_dict()
    with pytest.raises(ValueError, match="fields"):
        HandoffRollbackCheckpoint.from_dict({**payload, "extra": True})

    raw_cache = json.loads(json.dumps(payload))
    raw_cache["context_handoff"]["handoff_mode"] = "provider_cache"
    raw_cache["context_handoff"]["cache_handle"] = "forged-handle"
    with pytest.raises(ContextHandoffError):
        HandoffRollbackCheckpoint.from_dict(raw_cache)

    state = GoalState.from_dict(failed.to_dict())
    state.handoff_rollback = replace(
        checkpoint, handoff_confirmation_sha256="0" * 64,
    )
    tampered_path = tmp_path / "tampered-contract.json"
    tampered_path.write_text(
        json.dumps(state.to_dict(), ensure_ascii=False),
        encoding="utf-8",
    )
    tampered = GoalController(
        tampered_path,
        _spec(controller.contract_bundle),
        _Adapter(),
    )
    with pytest.raises(ValueError, match="rollback confirmation"):
        tampered.load_state()


def test_pending_goal_projection_must_preserve_rollback_checkpoint(
        tmp_path: Path):
    controller, _, failed = _rollback_fixture(tmp_path / "pending.json")
    runner = DurableGoalRunner(
        controller,
        object(),
        session_id="session-1",
        task_id="task-rollback",
        request_id="request-1",
    )
    matching = GoalState.from_dict(failed.to_dict())
    matching.revision += 1
    assert runner._pending_desired_matches_goal(
        failed, {"desired_state": matching.to_dict()},
    ) is True

    tampered = GoalState.from_dict(failed.to_dict())
    tampered.revision += 1
    tampered.handoff_rollback = replace(
        failed.handoff_rollback,
        checkpoint_ref="tampered-checkpoint",
    )
    assert runner._pending_desired_matches_goal(
        failed, {"desired_state": tampered.to_dict()},
    ) is False

    bundle = controller.contract_bundle
    assert bundle is not None and bundle.context_handoff is not None
    confirmation = HandoffConfirmation.for_contract(
        bundle.context_handoff,
        bundle.intent_slice,
        bundle.engineer_envelope,
    )
    confirmed = GoalState.from_dict(failed.to_dict())
    confirmed.revision += 1
    confirmed.status = "running"
    confirmed.phase = "takeover_confirmed"
    confirmed.next_action = "continue"
    confirmed.handoff_confirmed = True
    confirmed.handoff_confirmation_sha256 = confirmation.confirmation_sha256
    confirmed.handoff_rollback = None
    assert runner._pending_desired_matches_goal(
        failed, {"desired_state": confirmed.to_dict()},
    ) is True

    unchanged = GoalState.from_dict(failed.to_dict())
    unchanged.revision += 1
    unchanged.status = "running"
    unchanged.handoff_confirmed = True
    unchanged.handoff_confirmation_sha256 = confirmation.confirmation_sha256
    assert runner._pending_desired_matches_goal(
        failed, {"desired_state": unchanged.to_dict()},
    ) is False
