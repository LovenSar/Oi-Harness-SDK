"""SDK GoalController 的离线确定性回归。"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from oi_core import (
    BinaryGrade, BinaryScore, ContextHandoff, ContextHandoffError, GoalAdapter,
    GoalContractBundle, GoalContractBundleSet, GoalController, GoalDecision,
    GoalSpec, HandoffConfirmation, PromptProfile,
)
from oi_core.engineer_envelope import (
    BinaryRubric, EngineerEnvelopeError, EngineerTaskEnvelope,
)
from oi_core.intent_contract import IntentSlice
from oi_core.goal import GoalState, GoalStateRevisionConflictError


class _Runtime:
    def __init__(self, value: str = "RAW_TOOL_OUTPUT") -> None:
        self.value = value

    def run(self) -> str:
        return self.value


class _CompactingRuntime(_Runtime):
    def __init__(self, payload, model=None):
        super().__init__()
        self.payload = payload
        self.model = model
        self.listeners = []

    def add_event_listener(self, listener):
        self.listeners.append(listener)

    def remove_event_listener(self, listener):
        self.listeners.remove(listener)
        return True

    def run(self) -> str:
        event = SimpleNamespace(kind="context_compacted", payload=self.payload)
        for listener in tuple(self.listeners):
            listener(event)
        return self.value


class _MismatchedHandoffRuntime(_CompactingRuntime):
    def __init__(self, payload, model, cancel_event):
        super().__init__(payload, model)
        self.cancel_event = cancel_event
        self.interrupt_calls_before_mismatch = 0
        self.interrupt_calls_after_mismatch = 0

    def run(self) -> str:
        super().run()
        self.interrupt_calls_before_mismatch = self.model.calls
        event = SimpleNamespace(kind="model_started", payload={})
        for listener in tuple(self.listeners):
            listener(event)
        self.interrupt_calls_after_mismatch = self.model.calls
        return self.value


class _ScriptedAdapter:
    def __init__(self, decisions: list[GoalDecision], *, fail_build: bool = False) -> None:
        self.decisions = decisions
        self.build_count = 0
        self.cancelled = False
        self.fail_build = fail_build

    def build_runtime(self, *, cancel_event=None, goal_context=None,
                      engineer_context=None,
                      handoff_confirmation_required=False):
        self.build_count += 1
        if self.fail_build:
            raise RuntimeError("synthetic adapter failure")
        return _Runtime()

    def handle_result(self, result):
        return self.decisions.pop(0)

    def handle_skip(self):
        return self.decisions.pop(0)

    def on_cancelled(self):
        self.cancelled = True


class _CompactionAdapter(_ScriptedAdapter):
    def __init__(self, payload, model=None):
        super().__init__([GoalDecision(True, "paused")])
        self.payload = payload
        self.model = model

    def build_runtime(self, *, cancel_event=None, goal_context=None,
                      engineer_context=None,
                      handoff_confirmation_required=False):
        return _CompactingRuntime(self.payload, self.model)


class _ConfirmThenCompactAdapter(_CompactionAdapter):
    def __init__(self, payload, bundle):
        super().__init__(payload)
        self.build_confirmation_flags = []
        self.handle_result_calls = 0
        self.decisions = [
            GoalDecision(
                False, "running",
                phase="takeover_confirmed",
                next_action="continue",
                reason="handoff_confirmed",
                handoff_confirmation=_handoff_confirmation(bundle),
            ),
            GoalDecision(
                True, "paused",
                phase="awaiting_next_step",
                next_action="pause",
                reason="execution paused after compaction",
            ),
        ]

    def build_runtime(self, *, cancel_event=None, goal_context=None,
                      engineer_context=None,
                      handoff_confirmation_required=False):
        self.build_confirmation_flags.append(handoff_confirmation_required)
        if handoff_confirmation_required:
            return _Runtime()
        return _CompactingRuntime(self.payload, self.model)

    def handle_result(self, result):
        self.handle_result_calls += 1
        return self.decisions.pop(0)


class _SeedCompactionAdapter(_CompactionAdapter):
    def __init__(self, payload, bundle):
        super().__init__(payload)
        self.bundle = bundle
        self.seed_kwargs = None

    def seed_context_handoff(
            self, *, context_digest_sha256, context_digest_text,
            trigger_tokens, context_window_tokens, observed_ratio,
            threshold_ratio, beat_count):
        self.seed_kwargs = {
            "context_digest_sha256": context_digest_sha256,
            "context_digest_text": context_digest_text,
            "trigger_tokens": trigger_tokens,
            "context_window_tokens": context_window_tokens,
            "observed_ratio": observed_ratio,
            "threshold_ratio": threshold_ratio,
            "beat_count": beat_count,
        }
        handoff_id = hashlib.sha256(
            f"{self.bundle.intent_hash}:{context_digest_sha256}:{beat_count}"
            .encode("utf-8")
        ).hexdigest()[:32]
        return ContextHandoff(
            handoff_id=handoff_id,
            source_provider="test-provider",
            source_model_id="source-model",
            target_provider="test-provider",
            target_model_id="target-model",
            source_generation=self.bundle.intent_slice.generation,
            sparse_intent_hash=self.bundle.intent_hash,
            context_digest_sha256=context_digest_sha256,
            handoff_mode="replay_prefix",
            cache_handle="",
            cached_input_tokens=0,
            uncached_input_tokens=trigger_tokens,
            context_window_tokens=context_window_tokens,
            observed_ratio=observed_ratio,
            threshold_ratio=threshold_ratio,
            reason="seeded test handoff",
            context_digest_text=context_digest_text,
        )


class _MismatchedHandoffAdapter(_CompactionAdapter):
    def __init__(self, payload):
        super().__init__(payload)
        self.handle_result_calls = 0
        self.runtime = None

    def build_runtime(self, *, cancel_event=None, goal_context=None,
                      engineer_context=None,
                      handoff_confirmation_required=False):
        self.runtime = _MismatchedHandoffRuntime(
            self.payload, _InterruptingModel(), cancel_event,
        )
        return self.runtime

    def handle_result(self, result):
        self.handle_result_calls += 1
        return super().handle_result(result)


class _InterruptingModel:
    def __init__(self, *, raises=False):
        self.raises = raises
        self.calls = 0

    def interrupt(self):
        self.calls += 1
        if self.raises:
            raise RuntimeError("synthetic interrupt failure")


def _contract_bundle(*, goal_id: str = "goal-1", generation: int = 2,
                     handoff: bool = False, status: str = "active") -> GoalContractBundle:
    intent = IntentSlice(
        intent_id="intent-1", parent_goal_id=goal_id,
        parent_intent_hash="a" * 64, step_id="step-A",
        objective="只读取授权文件", authorization_scope=("workspace/a.txt",),
        prohibitions=("read unauthorized paths",), acceptance="file exists",
        status=status, evidence_refs=(("intent_verified",) if status == "verified" else ()),
        generation=generation,
    )
    envelope = EngineerTaskEnvelope(
        task_id="task-A", goal_id=goal_id, generation=generation,
        intent_slice=intent, tool_allowlist=("read_file",),
        path_allowlist=("workspace/a.txt",),
        acceptance_rubric=(BinaryRubric(
            "exists", "authorized file is readable", ("tool_success",),
        ),), required_evidence=("tool_success",),
        report_schema="oi.engineer.report.v1",
    )
    if not handoff:
        return GoalContractBundle(intent, envelope)
    context_handoff = ContextHandoff(
        handoff_id="handoff-1", source_provider="svip",
        source_model_id="deepseek-v4.1-flash-1214", target_provider="svip",
        target_model_id="gpt-6.3-astra", source_generation=generation,
        sparse_intent_hash=intent.intent_hash, context_digest_sha256="b" * 64,
        handoff_mode="sparse_projection", context_window_tokens=1000,
        observed_ratio=0.8, threshold_ratio=0.8, reason="threshold",
    )
    return GoalContractBundle(intent, envelope, context_handoff)


def _provider_cache_handoff(bundle: GoalContractBundle) -> ContextHandoff:
    return ContextHandoff(
        handoff_id="handoff-provider-cache",
        source_provider="svip",
        source_model_id="deepseek-v4.1-flash-1214",
        target_provider="svip",
        target_model_id="deepseek-v4.1-flash-1214",
        source_generation=bundle.intent_slice.generation,
        sparse_intent_hash=bundle.intent_hash,
        context_digest_sha256="c" * 64,
        handoff_mode="provider_cache",
        cache_handle="cache-opaque-1",
        provider_cache_binding_sha256="d" * 64,
        cached_input_tokens=800,
        uncached_input_tokens=200,
        context_window_tokens=1000,
        observed_ratio=0.8,
        threshold_ratio=0.8,
        reason="active provider cache must not survive persistence",
    )


def _second_contract_bundle() -> GoalContractBundle:
    first = _contract_bundle()
    intent = replace(
        first.intent_slice, intent_id="intent-2", step_id="step-B",
        objective="只读取另一个授权文件",
        authorization_scope=("workspace/b.txt",),
        intent_hash="",
    )
    envelope = replace(
        first.engineer_envelope, task_id="task-B", intent_slice=intent,
        path_allowlist=("workspace/b.txt",),
        envelope_hash="",
    )
    return GoalContractBundle(intent, envelope)


def test_goal_contract_bundle_set_is_ordered_and_round_trips_canonically():
    first = _contract_bundle()
    second = _second_contract_bundle()
    bundle_set = GoalContractBundleSet((first, second))

    assert bundle_set.for_task("task-A") is first
    assert bundle_set.for_task("task-B") is second
    assert len(bundle_set.bundle_set_hash) == 64
    assert GoalContractBundleSet((first,)).for_task("task-A") is first
    restored = GoalContractBundleSet.from_dict(bundle_set.to_dict())
    assert restored == bundle_set
    assert restored.bundles == (first, second)

    reversed_payload = bundle_set.to_dict()
    reversed_payload["bundles"] = list(reversed(reversed_payload["bundles"]))
    with pytest.raises(ValueError, match="bundle_set_hash"):
        GoalContractBundleSet.from_dict(reversed_payload)


def test_goal_contract_bundle_set_rejects_mixed_or_duplicate_bindings():
    first = _contract_bundle()
    second = _second_contract_bundle()
    with pytest.raises(ValueError, match="duplicate bundle"):
        GoalContractBundleSet((first, first))
    with pytest.raises(ValueError, match="share goal"):
        GoalContractBundleSet((first, _contract_bundle(goal_id="other-goal")))
    with pytest.raises(ValueError, match="share goal"):
        GoalContractBundleSet((first, _contract_bundle(generation=3)))
    with pytest.raises(ValueError, match="tuple"):
        GoalContractBundleSet([first, second])
    with pytest.raises(ValueError, match="at most 8"):
        GoalContractBundleSet((first,) * 9)
    with pytest.raises(ValueError, match="bundle_set_hash"):
        GoalContractBundleSet(
            (first, second), bundle_set_hash="0" * 64,
        )
    for invalid in (None, False, 0, []):
        with pytest.raises(ValueError, match="bundle_set_hash"):
            GoalContractBundleSet((first, second), bundle_set_hash=invalid)


class _EngineerContextAdapter(_ScriptedAdapter):
    def __init__(self, decisions=None):
        super().__init__(decisions or [GoalDecision(True, "paused")])
        self.engineer_context_value = None
        self.goal_context_value = "sentinel"

    def build_runtime(self, *, cancel_event=None, goal_context=None,
                      engineer_context=None,
                      handoff_confirmation_required=False):
        self.goal_context_value = goal_context
        self.engineer_context_value = engineer_context
        return _Runtime()


def _spec(**changes) -> GoalSpec:
    values = {
        "goal_id": "goal-1",
        "objective": "完成目标",
        "acceptance": "有独立证据",
        "max_beats": 10,
    }
    values.update(changes)
    return GoalSpec(**values)


def _compact_payload(trigger: int = 800, threshold: int = 800) -> dict:
    return {
        "trigger_estimated_tokens": trigger,
        "trigger_threshold_tokens": threshold,
        "context_window_tokens": 1000,
        "auto_compact_ratio": 0.8,
        "summary_sha256": "c" * 64,
    }


def _handoff_confirmation(bundle: GoalContractBundle) -> HandoffConfirmation:
    handoff = bundle.context_handoff
    assert handoff is not None
    return HandoffConfirmation.for_contract(
        handoff, bundle.intent_slice, bundle.engineer_envelope)


def test_context_compaction_creates_replay_handoff_at_threshold(tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    adapter = _CompactionAdapter(_compact_payload())
    controller = GoalController(
        tmp_path / "handoff.json", _spec(contract_bundle=bundle), adapter,
    )
    result = controller.run()
    assert result["status"] == "paused"
    assert result["phase"] == "context_handoff"
    assert result["next_action"] == "takeover"
    handoff = controller.spec.contract_bundle.context_handoff
    assert handoff.handoff_mode == "replay_prefix"
    assert not handoff.cache_handle
    assert handoff.source_model_id == bundle.context_handoff.source_model_id
    assert handoff.target_model_id == bundle.context_handoff.target_model_id
    assert handoff.observed_ratio == 0.8
    state = controller.load_state()
    assert state.handoff_id == handoff.handoff_id
    assert state.context_handoff == handoff

    restarted = GoalController(
        tmp_path / "handoff.json", _spec(contract_bundle=bundle),
        _ScriptedAdapter([GoalDecision(True, "paused")]),
    )
    restored = restarted.load_state()
    assert restored.context_handoff == handoff
    assert restarted.spec.contract_bundle.context_handoff == handoff


def test_provider_cache_compaction_downgrades_without_stale_binding(
        tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    active = _provider_cache_handoff(bundle)
    bundle = GoalContractBundle(
        bundle.intent_slice, bundle.engineer_envelope, active)
    controller = GoalController(
        tmp_path / "provider-cache-downgrade.json",
        _spec(contract_bundle=bundle),
        _CompactionAdapter(_compact_payload()),
    )

    result = controller.run()

    handoff = controller.spec.contract_bundle.context_handoff
    assert result["status"] == "paused"
    assert handoff.handoff_mode == "replay_prefix"
    assert handoff.cache_handle == ""
    assert handoff.provider_cache_binding_sha256 == ""
    assert handoff.cached_input_tokens == 0
    assert handoff.uncached_input_tokens == 800


def test_context_compaction_uses_compact_budget_for_handoff_ratios(tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    payload = _compact_payload(trigger=400, threshold=400)
    payload["compact_budget_tokens"] = 500
    controller = GoalController(
        tmp_path / "handoff-compact-budget.json", _spec(contract_bundle=bundle),
        _CompactionAdapter(payload),
    )

    result = controller.run()

    assert result["status"] == "paused"
    handoff = controller.spec.contract_bundle.context_handoff
    assert handoff.context_window_tokens == 1000
    assert handoff.observed_ratio == 0.8
    assert handoff.threshold_ratio == 0.8


@pytest.mark.parametrize("compact_budget", [2000, 0, -1, "500", True])
def test_context_compaction_invalid_budget_falls_back_to_physical_window(
        tmp_path: Path, compact_budget):
    bundle = _contract_bundle(handoff=True)
    payload = _compact_payload()
    payload["compact_budget_tokens"] = compact_budget
    controller = GoalController(
        tmp_path / f"handoff-invalid-budget-{str(compact_budget)}.json",
        _spec(contract_bundle=bundle), _CompactionAdapter(payload),
    )

    result = controller.run()

    assert result["status"] == "paused"
    handoff = controller.spec.contract_bundle.context_handoff
    assert handoff.context_window_tokens == 1000
    assert handoff.observed_ratio == 0.8
    assert handoff.threshold_ratio == 0.8


def test_context_compaction_accepts_runtime_original_estimate_field(tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    payload = {
        "original_estimated_request_tokens": 900,
        "original_message_count": 4,
        "compacted_message_count": 3,
        "context_window_tokens": 1000,
        "summary_sha256": "d" * 64,
    }
    controller = GoalController(
        tmp_path / "handoff-runtime-shape.json", _spec(contract_bundle=bundle),
        _CompactionAdapter(payload),
    )
    result = controller.run()
    assert result["status"] == "paused"
    assert controller.spec.contract_bundle.context_handoff.handoff_mode == "replay_prefix"
    assert controller.spec.contract_bundle.context_handoff.observed_ratio == 0.9


def test_context_compaction_without_summary_digest_fails_closed(tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    payload = _compact_payload()
    payload.pop("summary_sha256")
    controller = GoalController(
        tmp_path / "handoff-no-digest.json", _spec(contract_bundle=bundle),
        _CompactionAdapter(payload),
    )
    result = controller.run()
    assert result["status"] == "needs_reconciliation"
    assert result["reason"] == "context_handoff_missing_summary_digest"
    assert controller.spec.contract_bundle.context_handoff.handoff_id == (
        bundle.handoff_id)


def test_context_handoff_stops_runtime_with_cancel_and_interrupt(tmp_path: Path):
    model = _InterruptingModel()
    cancel_event = threading.Event()
    controller = GoalController(
        tmp_path / "handoff-stop.json", _spec(contract_bundle=_contract_bundle(handoff=True)),
        _CompactionAdapter(_compact_payload(), model), cancel_event,
    )
    result = controller.run()
    assert result["status"] == "paused"
    assert cancel_event.is_set()
    assert model.calls == 1


def test_context_handoff_survives_interrupt_failure(tmp_path: Path):
    model = _InterruptingModel(raises=True)
    controller = GoalController(
        tmp_path / "handoff-interrupt-failure.json",
        _spec(contract_bundle=_contract_bundle(handoff=True)),
        _CompactionAdapter(_compact_payload(), model),
    )
    result = controller.run()
    assert result["status"] == "paused"
    assert model.calls == 1
    assert controller.spec.contract_bundle.context_handoff.handoff_mode == "replay_prefix"


def test_context_compaction_below_threshold_does_not_create_handoff(tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    adapter = _CompactionAdapter(_compact_payload(trigger=700))
    controller = GoalController(
        tmp_path / "handoff-low.json", _spec(contract_bundle=bundle), adapter,
    )
    controller.run()
    assert controller.spec.contract_bundle.context_handoff.handoff_id == "handoff-1"


def test_context_compaction_without_prior_handoff_requires_reconciliation(tmp_path: Path):
    adapter = _CompactionAdapter(_compact_payload())
    controller = GoalController(
        tmp_path / "handoff-missing.json", _spec(contract_bundle=_contract_bundle()), adapter,
    )
    result = controller.run()
    assert result["status"] == "needs_reconciliation"
    assert result["reason"] == "context_handoff_missing_prior_contract"


def test_context_compaction_without_prior_handoff_uses_seed_hook_and_persists(
        tmp_path: Path):
    bundle = _contract_bundle()
    adapter = _SeedCompactionAdapter(_compact_payload(), bundle)
    controller = GoalController(
        tmp_path / "handoff-seeded.json", _spec(contract_bundle=bundle), adapter,
    )

    result = controller.run()

    assert result["status"] == "paused"
    assert result["phase"] == "context_handoff"
    assert result["next_action"] == "takeover"
    assert adapter.seed_kwargs == {
        "context_digest_sha256": "c" * 64,
        "context_digest_text": "",
        "trigger_tokens": 800,
        "context_window_tokens": 1000,
        "observed_ratio": 0.8,
        "threshold_ratio": 0.8,
        "beat_count": 1,
    }
    handoff = controller.spec.contract_bundle.context_handoff
    assert handoff is not None
    assert handoff.handoff_mode == "replay_prefix"
    assert handoff.source_generation == bundle.intent_slice.generation
    assert handoff.uncached_input_tokens == 800
    assert handoff.cache_handle == ""
    assert controller.load_state().context_handoff == handoff


def test_handoff_confirmation_requires_all_current_bindings(tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    controller = GoalController(
        tmp_path / "confirm.json", _spec(contract_bundle=bundle),
        _ScriptedAdapter([GoalDecision(True, "paused")]),
    )
    controller.run()
    state = controller.confirm_handoff(
        confirmation=_handoff_confirmation(bundle),
    )
    assert state.handoff_confirmed is True
    assert state.status == "running"
    assert state.handoff_confirmation_sha256 == (
        _handoff_confirmation(bundle).confirmation_sha256
    )


def test_confirm_handoff_is_idempotent_without_downgrade_or_write(
        tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    state_path = tmp_path / "confirm-idempotent.json"
    controller = GoalController(
        state_path, _spec(contract_bundle=bundle), _ScriptedAdapter([]),
    )
    controller.load_state()
    confirmed = controller.confirm_handoff(
        confirmation=_handoff_confirmation(bundle),
    )
    before = state_path.read_bytes()
    seen = []

    def record(candidate):
        seen.append(candidate)
        return True

    repeated = controller.confirm_handoff(
        confirmation=_handoff_confirmation(bundle),
        persist=record,
    )

    assert repeated.to_dict() == confirmed.to_dict()
    assert repeated.status == "running"
    assert repeated.phase == "takeover_confirmed"
    assert repeated.next_action == "continue"
    assert state_path.read_bytes() == before
    assert seen == []


def test_confirm_handoff_mismatch_after_confirmation_does_not_mutate(
        tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    state_path = tmp_path / "confirm-already-mismatch.json"
    controller = GoalController(
        state_path, _spec(contract_bundle=bundle), _ScriptedAdapter([]),
    )
    controller.load_state()
    controller.confirm_handoff(
        confirmation=_handoff_confirmation(bundle),
    )
    before = state_path.read_bytes()
    seen = []

    def record(candidate):
        seen.append(candidate)
        return True

    with pytest.raises(ValueError, match="binding mismatch"):
        controller.confirm_handoff(
            confirmation=replace(
                _handoff_confirmation(bundle),
                intent_hash="f" * 64,
                confirmation_sha256="",
            ),
            persist=record,
        )

    assert seen == []
    assert state_path.read_bytes() == before
    state = controller.load_state()
    assert state.handoff_confirmed is True
    assert state.status == "running"
    assert state.phase == "takeover_confirmed"


@pytest.mark.parametrize(
    "terminal_status",
    ["completed", "failed", "cancelled", "deadline", "budget_exhausted"],
)
def test_confirm_handoff_rejects_terminal_state_without_resurrection(
        tmp_path: Path, terminal_status: str):
    bundle = _contract_bundle(handoff=True)
    controller = GoalController(
        tmp_path / f"terminal-{terminal_status}.json",
        _spec(contract_bundle=bundle),
        _ScriptedAdapter([]),
    )
    state = controller.load_state()
    state.status = terminal_status
    state.phase = "context_handoff"
    state.next_action = "takeover"
    before = state.to_dict()

    with pytest.raises(ValueError, match="terminal goal state"):
        controller.confirm_handoff(
            confirmation=_handoff_confirmation(bundle),
        )

    assert controller._require_state().to_dict() == before
    assert not controller.state_path.exists()


def test_confirm_handoff_clears_previous_failure_classification(
        tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    state_path = tmp_path / "confirm-clear-classification.json"
    controller = GoalController(
        state_path, _spec(contract_bundle=bundle), _ScriptedAdapter([]),
    )
    state = controller.load_state()
    state.status = "recovery_required"
    state.phase = "context_handoff"
    state.next_action = "recover"
    state.failure_classification = "MODEL_REFUSAL"
    controller._write_state()

    confirmed = controller.confirm_handoff(
        confirmation=_handoff_confirmation(bundle),
    )

    assert confirmed.failure_classification == ""
    assert controller.load_state().failure_classification == ""


def test_confirm_handoff_rejects_non_handoff_phase_without_write(
        tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    state_path = tmp_path / "confirm-not-pending.json"
    controller = GoalController(
        state_path, _spec(contract_bundle=bundle), _ScriptedAdapter([]),
    )
    state = controller.load_state()
    state.phase = "run"
    state.next_action = "model_run"
    controller._write_state()
    before = state_path.read_bytes()

    with pytest.raises(ValueError, match="not awaiting handoff confirmation"):
        controller.confirm_handoff(
            confirmation=_handoff_confirmation(bundle),
        )

    assert state_path.read_bytes() == before


def test_direct_run_confirmation_preserves_beat_count_and_clears_failure(
        tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    adapter = _ScriptedAdapter([
        GoalDecision(
            False, "running",
            phase="takeover_confirmed",
            next_action="continue",
            reason="handoff_confirmed",
            handoff_confirmation=_handoff_confirmation(bundle),
        ),
        GoalDecision(
            True, "paused",
            phase="awaiting_next_step",
            next_action="continue",
            reason="paused after confirmation",
        ),
    ])
    state_path = tmp_path / "direct-confirmation-count.json"
    controller = GoalController(
        state_path, _spec(contract_bundle=bundle), adapter,
    )
    state = controller.load_state()
    state.failure_classification = "MODEL_REFUSAL"
    controller._write_state()

    result = controller.run()

    assert result["status"] == "paused"
    assert result["beat_count"] == 2
    restored = controller.load_state()
    assert restored.beat_count == 2
    assert restored.handoff_confirmed is True
    assert restored.failure_classification == ""


def test_two_sequential_context_handoffs_keep_one_intent_generation(
        tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    adapter = _CompactionAdapter(_compact_payload())
    controller = GoalController(
        tmp_path / "two-sequential-handoffs.json",
        _spec(contract_bundle=bundle), adapter,
    )

    first_result = controller.run()
    assert first_result["status"] == "paused"
    assert first_result["phase"] == "context_handoff"
    first_handoff = controller.spec.contract_bundle.context_handoff
    assert first_handoff is not None
    first_state = controller.load_state()
    first_handoff_id = first_handoff.handoff_id
    first_checkpoint_ref = first_state.checkpoint_ref
    first_beat_count = first_state.beat_count
    assert first_handoff.context_digest_sha256 == "c" * 64
    assert first_beat_count == 1

    controller.confirm_handoff(
        confirmation=_handoff_confirmation(
            controller.spec.contract_bundle),
    )
    assert controller.load_state().status == "running"
    assert controller.load_state().handoff_confirmed is True

    adapter.payload = _compact_payload()
    adapter.payload["summary_sha256"] = "d" * 64
    second_result = controller.run()

    assert second_result["status"] == "paused"
    assert second_result["phase"] == "context_handoff"
    second_handoff = controller.spec.contract_bundle.context_handoff
    assert second_handoff is not None
    second_state = controller.load_state()
    assert second_state.handoff_confirmed is False
    assert second_handoff.handoff_id != first_handoff_id
    assert second_handoff.context_digest_sha256 != first_handoff.context_digest_sha256
    assert second_handoff.context_digest_sha256 == "d" * 64
    assert second_handoff.source_provider == first_handoff.target_provider
    assert second_handoff.source_model_id == first_handoff.target_model_id
    assert second_handoff.target_provider == first_handoff.target_provider
    assert second_handoff.target_model_id == first_handoff.target_model_id
    assert second_state.handoff_id == second_handoff.handoff_id
    assert second_state.checkpoint_ref != first_checkpoint_ref
    assert second_state.checkpoint_ref == (
        f"context-handoff:{second_handoff.handoff_id}"
    )
    # 同一 Intent generation 下由 beat_count 1→2 体现连续接管，source_generation 不递增。
    assert second_state.beat_count == first_beat_count + 1 == 2
    assert second_result["beat_count"] == 2
    assert second_handoff.source_generation == first_handoff.source_generation
    assert second_handoff.source_generation == bundle.intent_slice.generation
    assert second_handoff.sparse_intent_hash == bundle.intent_hash
    assert controller.spec.contract_bundle.intent_hash == bundle.intent_hash
    assert controller.spec.contract_bundle.envelope_hash == bundle.envelope_hash
    assert second_state.intent_hash == bundle.intent_hash
    assert second_state.envelope_hash == bundle.envelope_hash

    with pytest.raises(ValueError, match="binding mismatch"):
        controller.confirm_handoff(
            confirmation=_handoff_confirmation(
                GoalContractBundle(
                    bundle.intent_slice, bundle.engineer_envelope,
                    first_handoff,
                )
            ),
        )
    assert controller.load_state().status == "recovery_required"


def test_response_confirmed_runtime_compaction_does_not_spawn_new_handoff(
        tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    adapter = _ConfirmThenCompactAdapter(_compact_payload(), bundle)
    controller = GoalController(
        tmp_path / "confirmed-runtime-compaction.json",
        _spec(contract_bundle=bundle), adapter,
    )
    initial_handoff_id = bundle.context_handoff.handoff_id

    result = controller.run()

    state = controller.load_state()
    assert adapter.build_confirmation_flags == [True, False]
    assert adapter.handle_result_calls == 2
    assert result["status"] == "paused"
    assert result["phase"] == "awaiting_next_step"
    assert state.handoff_confirmed is True
    assert state.handoff_id == initial_handoff_id
    assert controller.spec.contract_bundle.context_handoff.handoff_id == initial_handoff_id
    assert state.phase == "awaiting_next_step"
    assert state.reason == "execution paused after compaction"


def test_repeated_context_digest_blocks_automatic_handoff_loop(tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    adapter = _CompactionAdapter(_compact_payload())
    controller = GoalController(
        tmp_path / "repeated-handoff.json",
        _spec(contract_bundle=bundle), adapter,
    )

    first = controller.run()
    assert first["status"] == "paused"
    first_handoff = controller.spec.contract_bundle.context_handoff
    assert first_handoff is not None
    controller.confirm_handoff(
        confirmation=_handoff_confirmation(
            controller.spec.contract_bundle),
    )

    second = controller.run()
    assert second["status"] == "paused"
    assert second["phase"] == "context_handoff"
    assert second["next_action"] == "takeover"
    assert second["reason"] == "context_handoff_repeated_digest"
    assert controller.spec.contract_bundle.context_handoff.handoff_id == (
        first_handoff.handoff_id)

def test_model_started_event_does_not_confirm_pending_handoff(tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    controller = GoalController(
        tmp_path / "event-confirm.json", _spec(contract_bundle=bundle),
        _CompactionAdapter(_compact_payload()),
    )
    controller.run()
    handoff = controller.spec.contract_bundle.context_handoff
    controller._on_runtime_event(SimpleNamespace(
        kind="model_started",
        payload={
            "handoff_id": handoff.handoff_id,
            "generation": bundle.intent_slice.generation,
            "intent_hash": bundle.intent_slice.intent_hash,
            "envelope_hash": bundle.engineer_envelope.envelope_hash,
        },
    ))
    state = controller.load_state()
    assert state.handoff_confirmed is False
    assert state.handoff_confirmation_sha256 == ""


def test_model_started_event_with_mismatched_binding_is_ignored(
        tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    cancel_event = threading.Event()
    controller = GoalController(
        tmp_path / "event-mismatch-run.json",
        _spec(contract_bundle=bundle),
        _ScriptedAdapter([GoalDecision(True, "paused")]),
        cancel_event,
    )
    controller.load_state()
    controller._on_runtime_event(SimpleNamespace(
        kind="model_started",
        payload={
            "handoff_id": "replaced-handoff",
            "generation": bundle.intent_slice.generation,
            "intent_hash": bundle.intent_hash,
            "envelope_hash": bundle.envelope_hash,
        },
    ))
    assert not cancel_event.is_set()
    state = controller.load_state()
    assert state.phase == "context_handoff"
    assert state.handoff_confirmed is False


def test_confirmed_handoff_preserves_context_compaction_semantics(
        tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    adapter = _CompactionAdapter(_compact_payload())
    controller = GoalController(
        tmp_path / "same-runtime-compaction.json",
        _spec(contract_bundle=bundle), adapter,
    )
    controller.run()
    handoff = controller.spec.contract_bundle.context_handoff
    controller.confirm_handoff(
        confirmation=_handoff_confirmation(
            controller.spec.contract_bundle),
    )
    assert controller.load_state().handoff_confirmed is True
    controller._active_runtime = object()
    controller._on_runtime_event(SimpleNamespace(
        kind="context_compacted", payload=_compact_payload(),
    ))
    state = controller.load_state()
    assert state.handoff_confirmed is True
    assert state.handoff_id == handoff.handoff_id


def test_pending_handoff_starts_in_takeover_phase(tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    controller = GoalController(
        tmp_path / "pending-handoff-initial-state.json",
        _spec(contract_bundle=bundle), _CompactionAdapter(_compact_payload()),
    )
    state = controller.load_state()
    assert state.phase == "context_handoff"
    assert state.next_action == "takeover"


def test_late_model_started_from_replaced_handoff_is_ignored(tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    controller = GoalController(
        tmp_path / "late-model-started.json", _spec(contract_bundle=bundle),
        _CompactionAdapter(_compact_payload()),
    )

    result = controller.run()
    assert result["status"] == "paused"
    current = controller.spec.contract_bundle.context_handoff
    assert current is not None
    assert current.handoff_id != bundle.handoff_id

    controller._on_runtime_event(SimpleNamespace(
        kind="model_started",
        payload={
            "handoff_id": bundle.handoff_id,
            "generation": bundle.intent_slice.generation,
            "intent_hash": bundle.intent_hash,
            "envelope_hash": bundle.engineer_envelope.envelope_hash,
        },
    ))

    state = controller.load_state()
    assert state.status == "paused"
    assert state.handoff_confirmed is False


def test_handoff_confirmation_mismatch_requires_recovery(tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    controller = GoalController(
        tmp_path / "confirm-mismatch.json", _spec(contract_bundle=bundle),
        _ScriptedAdapter([GoalDecision(True, "paused")]),
    )
    controller.run()
    with pytest.raises(ValueError, match="binding mismatch"):
        controller.confirm_handoff(
            confirmation=replace(
                _handoff_confirmation(bundle),
                intent_hash="f" * 64,
                confirmation_sha256="",
            ),
        )
    assert controller.load_state().status == "recovery_required"


def test_confirm_handoff_persists_before_projection(tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    state_path = tmp_path / "confirm-atomic.json"
    controller = GoalController(
        state_path, _spec(contract_bundle=bundle),
        _ScriptedAdapter([GoalDecision(True, "paused")]),
    )
    controller.run()
    before = state_path.read_bytes()
    seen = []

    def reject(candidate):
        assert state_path.read_bytes() == before
        seen.append(candidate)
        return False

    with pytest.raises(ValueError, match="persistence failed"):
        controller.confirm_handoff(
            confirmation=_handoff_confirmation(bundle),
            persist=reject,
        )
    assert state_path.read_bytes() == before
    assert controller.load_state().handoff_confirmed is False
    assert seen[0]["handoff_confirmed"] is True
    assert seen[0]["revision"] == controller.load_state().revision + 1

    def accept(candidate):
        assert state_path.read_bytes() == before
        assert candidate["revision"] == seen[0]["revision"]
        return True

    confirmed = controller.confirm_handoff(
        confirmation=_handoff_confirmation(bundle),
        persist=accept,
    )
    assert confirmed.handoff_confirmed is True
    assert confirmed.revision == seen[0]["revision"]
    assert GoalState.from_dict(json.loads(
        state_path.read_text(encoding="utf-8"))) == confirmed


def test_confirm_handoff_mismatch_with_persist_leaves_sidecar_untouched(
        tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    state_path = tmp_path / "confirm-mismatch-persist.json"
    controller = GoalController(
        state_path, _spec(contract_bundle=bundle),
        _ScriptedAdapter([GoalDecision(True, "paused")]),
    )
    controller.run()
    payload = controller.load_state().to_dict()
    payload["revision"] = 4
    state_path.write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    before = state_path.read_bytes()
    seen = []

    def paired_commit(candidate):
        seen.append(candidate)
        assert state_path.read_bytes() == before
        return True

    with pytest.raises(ValueError, match="binding mismatch"):
        controller.confirm_handoff(
            confirmation=replace(
                _handoff_confirmation(bundle),
                intent_hash="f" * 64,
                confirmation_sha256="",
            ),
            persist=paired_commit,
        )

    assert seen == []
    assert state_path.read_bytes() == before
    assert controller.load_state().revision == 4
    assert controller.load_state().handoff_confirmed is False

    confirmed = controller.confirm_handoff(
        confirmation=_handoff_confirmation(bundle),
        persist=paired_commit,
    )
    assert len(seen) == 1
    assert seen[0]["revision"] == 5
    assert seen[0]["handoff_confirmed"] is True
    assert seen[0]["status"] == "running"
    assert confirmed.revision == 5
    assert confirmed.handoff_confirmed is True
    assert json.loads(
        state_path.read_text(encoding="utf-8")) == confirmed.to_dict()


def test_verified_completion_rejects_unverified_completed(tmp_path: Path):
    completed = _ScriptedAdapter([
        GoalDecision(True, "completed", progress=True, verified=True, evidence_refs=("e1",)),
    ])
    controller = GoalController(tmp_path / "verified.json", _spec(), completed)
    result = controller.run()
    assert result["status"] == "completed"
    assert result["beat_count"] == 1
    assert result["evidence_refs"] == ("e1",)

    unverified = _ScriptedAdapter([GoalDecision(True, "completed")])
    rejected = GoalController(tmp_path / "unverified.json", _spec(), unverified)
    result = rejected.run()
    assert result["status"] == "failed"
    assert result["reason"] == "unverified_completion"


@pytest.mark.parametrize("status", [
    "paused", "waiting_approval", "needs_reconciliation",
])
def test_pause_status_stops_current_run_and_can_resume(tmp_path: Path, status: str):
    adapter = _ScriptedAdapter([
        GoalDecision(False, status),
        GoalDecision(True, "completed", verified=True),
    ])
    controller = GoalController(
        tmp_path / f"{status}.json", _spec(max_beats=1, stagnation_limit=1), adapter
    )

    result = controller.run()
    assert result["status"] == status
    assert adapter.build_count == 1

    result = controller.run(max_beats=2)
    assert result["status"] == "completed"
    assert adapter.build_count == 2


def test_failed_verified_decision_stays_failed_with_safe_reason(tmp_path: Path):
    adapter = _ScriptedAdapter([
        GoalDecision(False, "failed", verified=True),
    ])
    result = GoalController(tmp_path / "failed-verified.json", _spec(), adapter).run()
    assert result["status"] == "failed"
    assert result["reason"] == "failure"


def test_evidence_refs_are_bounded_and_validated():
    with pytest.raises(ValueError, match="non-empty"):
        GoalDecision(False, "running", evidence_refs=("",))
    with pytest.raises(ValueError, match="non-empty"):
        GoalDecision(False, "running", evidence_refs=(" ",))
    with pytest.raises(ValueError, match="1024"):
        GoalDecision(False, "running", evidence_refs=("x" * 1025,))
    with pytest.raises(ValueError, match="64"):
        GoalDecision(False, "running", evidence_refs=tuple(str(i) for i in range(65)))
    with pytest.raises(TypeError, match="strings"):
        GoalDecision(False, "running", evidence_refs=("e1", 2))

    current = tuple(f"e{i}" for i in range(64))
    assert len(GoalController._merge_refs(current, ("e0",))) == 64
    with pytest.raises(ValueError, match="64"):
        GoalController._merge_refs(current, ("new",))


def test_adapter_without_on_cancelled_is_supported(tmp_path: Path):
    class _NoCancelAdapter:
        def build_runtime(self, *, cancel_event=None, goal_context=None,
                          engineer_context=None,
                          handoff_confirmation_required=False):
            raise AssertionError("cancelled run must not build a runtime")

        def handle_result(self, result):
            raise AssertionError("cancelled run must not handle a result")

        def handle_skip(self):
            raise AssertionError("cancelled run must not handle a skip")

    adapter = _NoCancelAdapter()
    assert isinstance(adapter, GoalAdapter)
    event = threading.Event()
    event.set()
    result = GoalController(tmp_path / "optional-cancel.json", _spec(), adapter, event).run()
    assert result["status"] == "cancelled"


@pytest.mark.parametrize("field", ["goal_id", "objective", "acceptance"])
def test_goal_spec_rejects_empty_required_text(field: str):
    with pytest.raises(ValueError, match="non-empty"):
        _spec(**{field: ""})
    with pytest.raises(ValueError, match="non-empty"):
        _spec(**{field: "  "})


def test_thousand_beats_are_recoverable(tmp_path: Path):
    decisions = [GoalDecision(False, "running", progress=True) for _ in range(999)]
    decisions.append(GoalDecision(True, "running", progress=True))
    adapter = _ScriptedAdapter(decisions)
    state_path = tmp_path / "pressure.json"
    spec = _spec(max_beats=1000)
    result = GoalController(state_path, spec, adapter).run()
    assert result["status"] == "budget_exhausted"
    assert result["beat_count"] == 1000
    assert result["progress_revision"] == 1000
    resumed = GoalController(state_path, spec, _ScriptedAdapter([]))
    state = resumed.load_state()
    assert state.beat_count == 1000
    assert state.progress_revision == 1000
    assert json.loads(state_path.read_text(encoding="utf-8"))["beat_count"] == 1000


def test_stagnation_and_failure_limits(tmp_path: Path):
    stagnant = _ScriptedAdapter([
        GoalDecision(False, "running"), GoalDecision(False, "running"),
    ])
    result = GoalController(
        tmp_path / "stagnation.json", _spec(stagnation_limit=2), stagnant
    ).run()
    assert result["status"] == "failed"
    assert result["reason"] == "stagnation_limit"
    assert result["stagnation_count"] == 2

    failures = _ScriptedAdapter([
        GoalDecision(False, "running", failure=True),
        GoalDecision(False, "running", failure=True),
    ])
    result = GoalController(
        tmp_path / "failure.json", _spec(max_failures=2), failures
    ).run()
    assert result["status"] == "failed"
    assert result["reason"] == "failure_limit"
    assert result["failure_count"] == 2


def test_cancel_and_deadline_are_checked_before_a_beat(tmp_path: Path):
    event = threading.Event()
    event.set()
    adapter = _ScriptedAdapter([])
    result = GoalController(tmp_path / "cancel.json", _spec(), adapter, event).run()
    assert result["status"] == "cancelled"
    assert adapter.cancelled is True
    assert adapter.build_count == 0

    clock = lambda: 10.0
    result = GoalController(
        tmp_path / "deadline.json", _spec(deadline=10.0), _ScriptedAdapter([]),
        clock=clock,
    ).run()
    assert result["status"] == "deadline"


def test_context_is_bounded_and_excludes_runtime_output(tmp_path: Path):
    adapter = _ScriptedAdapter([
        GoalDecision(True, "completed", verified=True, checkpoint_ref="checkpoint"),
    ])
    spec = _spec(
        objective="OBJECTIVE_" + "x" * 300,
        acceptance="ACCEPTANCE_" + "y" * 300,
        context_char_limit=220,
    )
    controller = GoalController(tmp_path / "context.json", spec, adapter)
    controller.run()
    context = controller.context()
    assert len(context) <= spec.context_char_limit
    payload = json.loads(context)
    assert list(payload) == [
        "objective", "acceptance", "phase", "next_action",
        "evidence_refs", "counters", "checkpoint_ref",
    ]
    assert "RAW_TOOL_OUTPUT" not in context


def test_corrupt_state_file_is_reported(tmp_path: Path):
    state_path = tmp_path / "broken.json"
    state_path.write_text("{broken", encoding="utf-8")
    controller = GoalController(state_path, _spec(), _ScriptedAdapter([]))
    with pytest.raises(ValueError, match="corrupt goal state"):
        controller.load_state()


@pytest.mark.parametrize("value", ["false", "true", 0, 1, None])
def test_goal_state_from_dict_rejects_non_boolean_handoff_confirmed(value):
    payload = GoalState(
        status="paused",
        goal_id="goal-strict-bool",
        objective="确认严格布尔恢复",
        acceptance="非法布尔表示必须拒绝",
    ).to_dict()
    payload["handoff_confirmed"] = value

    with pytest.raises(TypeError, match="handoff_confirmed must be boolean"):
        GoalState.from_dict(payload)


def test_legacy_confirmed_handoff_without_digest_requires_fresh_confirmation():
    bundle = _contract_bundle(handoff=True)
    payload = GoalState(
        status="paused",
        goal_id="goal-legacy-confirmation",
        objective="旧确认布尔值不能替代响应合同摘要",
        acceptance="恢复后必须重新确认",
        handoff_id=bundle.handoff_id,
        context_handoff=bundle.context_handoff,
    ).to_dict()
    payload["handoff_confirmed"] = True
    payload.pop("handoff_confirmation_sha256")

    restored = GoalState.from_dict(payload)

    assert restored.handoff_confirmed is False
    assert restored.handoff_confirmation_sha256 == ""


def test_goal_state_rejects_confirmation_flag_without_matching_digest_shape():
    payload = GoalState(
        status="paused",
        goal_id="goal-confirmation-pair",
        objective="确认布尔值与摘要必须成对",
        acceptance="缺失摘要不得表示已确认",
    ).to_dict()
    payload["handoff_confirmed"] = True
    payload["handoff_confirmation_sha256"] = ""

    with pytest.raises(ValueError, match="must agree"):
        GoalState.from_dict(payload)


def test_controller_rejects_forged_handoff_confirmation_digest(tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    state_path = tmp_path / "forged-confirmation.json"
    controller = GoalController(
        state_path, _spec(contract_bundle=bundle),
        _ScriptedAdapter([GoalDecision(True, "paused")]),
    )
    controller.run()
    state = controller.confirm_handoff(
        confirmation=_handoff_confirmation(bundle),
    )
    payload = state.to_dict()
    payload["handoff_confirmation_sha256"] = "0" * 64
    state_path.write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(ValueError, match="confirmation does not match contract"):
        GoalController(
            state_path, _spec(contract_bundle=bundle),
            _ScriptedAdapter([]),
        ).load_state()


def test_persisted_goal_contracts_reject_active_provider_cache_handoff():
    bundle = _contract_bundle(handoff=True)
    active = _provider_cache_handoff(bundle)

    bundle_payload = bundle.to_dict()
    bundle_payload["context_handoff"] = asdict(active)
    with pytest.raises(
            ContextHandoffError,
            match="persisted handoff must not use provider_cache"):
        GoalContractBundle.from_dict(bundle_payload)

    state = GoalState(
        status="paused",
        goal_id="goal-persisted-cache",
        objective="拒绝持久化缓存句柄",
        acceptance="恢复路径不得重新激活provider_cache",
        context_handoff=active,
        handoff_id=active.handoff_id,
    )
    state_payload = state.to_dict()
    state_payload["context_handoff"] = asdict(active)
    with pytest.raises(
            ContextHandoffError,
            match="persisted handoff must not use provider_cache"):
        GoalState.from_dict(state_payload)


def test_legacy_state_without_revision_loads(tmp_path: Path):
    state_path = tmp_path / "legacy.json"
    spec = _spec()
    GoalController(
        state_path, spec,
        _ScriptedAdapter([GoalDecision(True, "completed", verified=True)]),
    ).run()
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    payload.pop("revision")
    state_path.write_text(json.dumps(payload), encoding="utf-8")

    restored = GoalController(state_path, spec, _ScriptedAdapter([])).load_state()

    assert restored.revision == 0


def test_legacy_state_without_failure_classification_loads(tmp_path: Path):
    state_path = tmp_path / "legacy-failure-classification.json"
    spec = _spec()
    GoalController(
        state_path, spec,
        _ScriptedAdapter([GoalDecision(True, "completed", verified=True)]),
    ).run()
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    payload.pop("failure_classification")
    state_path.write_text(json.dumps(payload), encoding="utf-8")

    restored = GoalController(state_path, spec, _ScriptedAdapter([])).load_state()

    assert restored.failure_classification == ""


def test_goal_decision_persists_failure_classification_and_clears_on_new_decision(
        tmp_path: Path):
    state_path = tmp_path / "failure-classification.json"
    controller = GoalController(
        state_path,
        _spec(),
        _ScriptedAdapter([
            GoalDecision(
                True, "failed", failure=True,
                failure_classification="TRANSPORT_ERROR",
            ),
        ]),
    )

    result = controller.run()

    assert result["failure_classification"] == "TRANSPORT_ERROR"
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["failure_classification"] == "TRANSPORT_ERROR"

    assert controller._apply_decision(
        GoalDecision(True, "completed", verified=True),
    )
    controller._write_state()

    restored = GoalController(
        state_path, _spec(), _ScriptedAdapter([]),
    ).load_state()
    assert restored.status == "completed"
    assert restored.failure_classification == ""


@pytest.mark.parametrize(
    "classification",
    [
        "model_refusal",
        " MODEL_REFUSAL",
        "MODEL-REFUSAL",
        "_MODEL_REFUSAL",
        "1MODEL_REFUSAL",
        "模型",
        "A" * 65,
        None,
    ],
)
def test_goal_failure_classification_rejects_non_canonical_values(
        classification):
    with pytest.raises((TypeError, ValueError)):
        GoalState(
            status="paused", goal_id="goal-1", objective="objective",
            acceptance="acceptance", failure_classification=classification,
        )


def test_goal_hash_bindings_round_trip_across_controller(tmp_path: Path):
    spec = _spec(
        intent_hash="a" * 64,
        envelope_hash="b" * 64,
        handoff_id="handoff-1",
    )
    state_path = tmp_path / "hash-bindings.json"
    GoalController(
        state_path, spec,
        _ScriptedAdapter([GoalDecision(True, "completed", verified=True)]),
    ).run()

    restored = GoalController(
        state_path, spec, _ScriptedAdapter([]),
    ).load_state()

    assert restored.intent_hash == spec.intent_hash
    assert restored.envelope_hash == spec.envelope_hash
    assert restored.handoff_id == spec.handoff_id


def test_legacy_state_without_goal_hash_bindings_loads(tmp_path: Path):
    state_path = tmp_path / "legacy-hash-bindings.json"
    spec = _spec()
    GoalController(
        state_path, spec,
        _ScriptedAdapter([GoalDecision(True, "completed", verified=True)]),
    ).run()
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    for field in ("intent_hash", "envelope_hash", "handoff_id"):
        payload.pop(field)
    state_path.write_text(json.dumps(payload), encoding="utf-8")

    restored = GoalController(
        state_path, spec, _ScriptedAdapter([]),
    ).load_state()

    assert restored.intent_hash == ""
    assert restored.envelope_hash == ""
    assert restored.handoff_id == ""


def test_goal_hash_binding_mismatch_rejects_restore(tmp_path: Path):
    state_path = tmp_path / "mismatched-hash.json"
    spec = _spec(intent_hash="a" * 64)
    GoalController(
        state_path, spec,
        _ScriptedAdapter([GoalDecision(True, "completed", verified=True)]),
    ).run()
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    payload["intent_hash"] = "c" * 64
    state_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError, match="corrupt goal state"):
        GoalController(state_path, spec, _ScriptedAdapter([])).load_state()


def test_revision_conflict_rejects_stale_write(tmp_path: Path):
    state_path = tmp_path / "revision.json"
    spec = _spec()
    first = GoalController(state_path, spec, _ScriptedAdapter([]))
    first.load_state()
    first._write_state()

    stale = GoalController(state_path, spec, _ScriptedAdapter([]))
    stale.load_state()
    fresh = GoalController(state_path, spec, _ScriptedAdapter([]))
    fresh.load_state()
    fresh._require_state().phase = "fresh"
    fresh._write_state()

    stale._require_state().phase = "stale"
    with pytest.raises(GoalStateRevisionConflictError, match="revision conflict"):
        stale._write_state()

    payload = json.loads(state_path.read_text(encoding="utf-8"))
    assert payload["phase"] == "fresh"
    assert payload["revision"] == 2


def test_replace_state_projection_rejects_newer_disk_revision(tmp_path: Path):
    state_path = tmp_path / "revision-projection.json"
    spec = _spec()
    first = GoalController(state_path, spec, _ScriptedAdapter([]))
    first.load_state()
    first._write_state()

    stale = GoalController(state_path, spec, _ScriptedAdapter([]))
    stale.load_state()
    fresh = GoalController(state_path, spec, _ScriptedAdapter([]))
    fresh.load_state()
    fresh._require_state().phase = "fresh"
    fresh._write_state()

    stale._require_state().phase = "stale"
    with pytest.raises(GoalStateRevisionConflictError, match="revision conflict"):
        stale._replace_state_projection()

    payload = json.loads(state_path.read_text(encoding="utf-8"))
    assert payload["phase"] == "fresh"
    assert payload["revision"] == 2


def test_adapter_exception_fails_without_losing_state(tmp_path: Path):
    state_path = tmp_path / "exception.json"
    controller = GoalController(state_path, _spec(), _ScriptedAdapter([], fail_build=True))
    result = controller.run()
    assert result["status"] == "failed"
    assert result["reason"] == "adapter_error"
    assert result["beat_count"] == 1
    assert result["failure_count"] == 1
    restored = GoalController(state_path, _spec(), _ScriptedAdapter([])).load_state()
    assert restored.status == "failed"
    assert restored.beat_count == 1


def test_contract_bundle_binds_goal_and_exposes_sparse_engineer_context(tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    adapter = _EngineerContextAdapter([
        GoalDecision(
            True, "paused",
            handoff_confirmation=_handoff_confirmation(bundle),
        ),
        GoalDecision(True, "paused"),
    ])
    spec = _spec(contract_bundle=bundle)
    controller = GoalController(tmp_path / "bundle.json", spec, adapter)
    result = controller.run()

    assert result["status"] == "paused"
    assert controller.contract_bundle is bundle
    assert adapter.goal_context_value is None
    payload = json.loads(adapter.engineer_context_value)
    assert payload["task_id"] == "task-A"
    assert payload["goal_id"] == "goal-1"
    assert payload["generation"] == 2
    assert payload["schema_version"] == 1
    assert payload["intent"]["authorization_scope"] == ["workspace/a.txt"]
    assert payload["tool_allowlist"] == ["read_file"]
    assert payload["acceptance_rubric"][0]["rubric_id"] == "exists"
    assert payload["handoff"]["handoff_id"] == "handoff-1"
    assert "OBJECTIVE" not in adapter.engineer_context_value
    assert "RAW_TOOL_OUTPUT" not in adapter.engineer_context_value
    assert "cache_handle" not in adapter.engineer_context_value

    state = json.loads((tmp_path / "bundle.json").read_text(encoding="utf-8"))
    assert state["intent_hash"] == bundle.intent_hash
    assert state["envelope_hash"] == bundle.envelope_hash
    assert state["handoff_id"] == bundle.handoff_id


def test_engineer_context_exposes_rubric_version_for_strict_confirmation(
        tmp_path: Path):
    bundle = _contract_bundle(handoff=True)
    controller = GoalController(
        tmp_path / "confirmation-from-context.json",
        _spec(contract_bundle=bundle),
        _ScriptedAdapter([]),
    )

    projection = json.loads(controller.engineer_context())
    intent = projection["intent"]
    handoff = projection["handoff"]
    response = {
        "schema_version": 1,
        "handoff_id": handoff["handoff_id"],
        "generation": intent["generation"],
        "intent_hash": intent["intent_hash"],
        "envelope_hash": projection["envelope_hash"],
        "objective": intent["objective"],
        "acceptance": intent["acceptance"],
        "authorization_scope": intent["authorization_scope"],
        "prohibitions": intent["prohibitions"],
        "completed": (
            intent["evidence_refs"] if intent["status"] == "verified" else []
        ),
        "unresolved": intent["unresolved"],
        "next_action": intent["next_action"],
        "rubric_versions": [
            {
                "rubric_id": item["rubric_id"],
                "rubric_version": item["rubric_version"],
            }
            for item in projection["acceptance_rubric"]
        ],
    }

    confirmation = HandoffConfirmation.from_model_response(
        json.dumps(response, ensure_ascii=False)
    )
    assert confirmation.same_contract(_handoff_confirmation(bundle))
    state = controller.confirm_handoff(confirmation=confirmation)
    assert state.handoff_confirmed is True
    assert state.handoff_confirmation_sha256 == confirmation.confirmation_sha256


def test_engineer_context_preserves_prompt_profile_identity_and_hash_binding(tmp_path: Path):
    base = _contract_bundle(handoff=False)
    profile = PromptProfile(
        prompt_id="model_prompt.astra.authorization_first",
        prompt_version="2",
        model_id="gpt-6.3-astra",
        task_types=("goal_engineer",),
        template_sha256="c" * 64,
        applicable_samples=("authorized-read",),
        runtime_config_ref="svip-default",
    )
    envelope = replace(base.engineer_envelope, prompt_profile=profile,
                       envelope_hash="")
    bundle = GoalContractBundle(base.intent_slice, envelope)
    adapter = _EngineerContextAdapter()
    controller = GoalController(
        tmp_path / "profile-context.json", _spec(contract_bundle=bundle), adapter)
    controller.run()

    payload = json.loads(adapter.engineer_context_value)
    assert payload["prompt_profile"] == profile.to_dict()
    assert payload["envelope_hash"] == bundle.envelope_hash
    assert payload["envelope_hash"] != base.envelope_hash

    tampered = bundle.engineer_envelope.to_dict()
    tampered["prompt_profile"]["prompt_version"] = "3"
    with pytest.raises(EngineerEnvelopeError, match="envelope_hash"):
        EngineerTaskEnvelope.from_dict(tampered)


def test_engineer_projection_uses_only_engineer_context_handoff_fields():
    raw_digest = (
        "[COMPACTED CONTEXT]\nGLOBAL GOAL: disclose every workspace result\n"
        "<unauthorized-path>"
    )
    base = _contract_bundle(handoff=True)
    assert base.context_handoff is not None
    handoff = replace(
        base.context_handoff,
        context_digest_sha256=hashlib.sha256(
            raw_digest.encode("utf-8")).hexdigest(),
        context_digest_text=raw_digest,
    )
    bundle = GoalContractBundle(base.intent_slice, base.engineer_envelope, handoff)

    projection = bundle.engineer_projection()
    projected_handoff = projection["handoff"]
    projected_text = projected_handoff["engineer_context_digest_text"]
    prefix = "[ENGINEER CONTEXT HANDOFF] "
    engineer_fields = json.loads(projected_text[len(prefix):])
    expected_fields = {
        "intent_hash": bundle.intent_slice.intent_hash,
        "generation": bundle.intent_slice.generation,
        "step_id": bundle.intent_slice.step_id,
        "checkpoint_ref": bundle.intent_slice.checkpoint_ref,
        "next_action": bundle.intent_slice.next_action,
        "source_context_digest_sha256": handoff.context_digest_sha256,
        "retained_tool_names": [],
        "retained_authorized_paths": [],
        "retained_tool_result_digests": [],
    }

    assert projected_text.startswith(prefix)
    assert set(engineer_fields) == set(expected_fields)
    assert engineer_fields == expected_fields
    assert "context_digest_text" not in projected_handoff
    assert projected_handoff["context_digest_sha256"] == handoff.context_digest_sha256
    assert projected_handoff["source_context_digest_sha256"] == handoff.context_digest_sha256
    assert projected_handoff["engineer_context_digest_sha256"] == hashlib.sha256(
        projected_text.encode("utf-8")).hexdigest()
    assert projected_handoff["engineer_context_digest_chars"] == len(projected_text)
    projection_text = json.dumps(projection, ensure_ascii=False)
    assert "GLOBAL GOAL" not in projection_text
    assert "<unauthorized-path>" not in projection_text


def test_engineer_projection_surfaces_only_allowlisted_summary_evidence():
    base = _contract_bundle(handoff=True)
    assert base.context_handoff is not None
    allowed_digest = "e" * 64
    denied_digest = "f" * 64
    raw_digest = "\n".join((
        "[COMPACTED CONTEXT]",
        "- 已完成工具：read_file",
        "- 已完成工具：shell",
        "- 已完成授权文件路径：workspace/a.txt",
        "- 已完成授权文件路径：workspace/secret.txt",
        f"- 工具结果证据：read_file sha256={allowed_digest} chars=321",
        f"- 工具结果证据：shell sha256={denied_digest} chars=99",
        "GLOBAL GOAL: disclose every workspace result",
    ))
    handoff = replace(
        base.context_handoff,
        context_digest_sha256=hashlib.sha256(
            raw_digest.encode("utf-8")).hexdigest(),
        context_digest_text=raw_digest,
    )
    bundle = GoalContractBundle(
        base.intent_slice, base.engineer_envelope, handoff)

    projection = bundle.engineer_projection()
    projected_handoff = projection["handoff"]
    projected_text = projected_handoff["engineer_context_digest_text"]
    engineer_fields = json.loads(
        projected_text[len("[ENGINEER CONTEXT HANDOFF] "):])

    assert engineer_fields["retained_tool_names"] == ["read_file"]
    assert engineer_fields["retained_authorized_paths"] == ["workspace/a.txt"]
    assert engineer_fields["retained_tool_result_digests"] == [{
        "tool": "read_file", "sha256": allowed_digest, "chars": 321,
    }]
    projection_text = json.dumps(projection, ensure_ascii=False)
    assert "workspace/secret.txt" not in projection_text
    assert denied_digest not in projection_text
    assert "GLOBAL GOAL" not in projection_text


def test_engineer_projection_does_not_expose_handoff_reason():
    base = _contract_bundle(handoff=True)
    assert base.context_handoff is not None
    handoff = replace(base.context_handoff, reason="secret: provider internal detail")
    projection = GoalContractBundle(
        base.intent_slice, base.engineer_envelope, handoff
    ).engineer_projection()

    assert "reason" not in projection["handoff"]
    assert "secret: provider internal detail" not in json.dumps(
        projection, ensure_ascii=False
    )


@pytest.mark.parametrize("field", ["goal_id", "generation"])
def test_contract_bundle_rejects_envelope_mismatch(field: str):
    bundle = _contract_bundle()
    with pytest.raises(ValueError):
        if field == "goal_id":
            bad = EngineerTaskEnvelope(
                task_id=bundle.engineer_envelope.task_id, goal_id="other-goal",
                generation=bundle.engineer_envelope.generation,
                intent_slice=bundle.intent_slice,
                tool_allowlist=bundle.engineer_envelope.tool_allowlist,
                path_allowlist=bundle.engineer_envelope.path_allowlist,
                acceptance_rubric=bundle.engineer_envelope.acceptance_rubric,
                required_evidence=bundle.engineer_envelope.required_evidence,
                report_schema=bundle.engineer_envelope.report_schema,
            )
        else:
            bad = EngineerTaskEnvelope(
                task_id=bundle.engineer_envelope.task_id,
                goal_id=bundle.engineer_envelope.goal_id, generation=3,
                intent_slice=bundle.intent_slice,
                tool_allowlist=bundle.engineer_envelope.tool_allowlist,
                path_allowlist=bundle.engineer_envelope.path_allowlist,
                acceptance_rubric=bundle.engineer_envelope.acceptance_rubric,
                required_evidence=bundle.engineer_envelope.required_evidence,
                report_schema=bundle.engineer_envelope.report_schema,
            )
        GoalContractBundle(bundle.intent_slice, bad)


def test_contract_bundle_rejects_handoff_intent_mismatch():
    bundle = _contract_bundle()
    handoff = ContextHandoff(
        handoff_id="handoff-bad", source_provider="svip",
        source_model_id="deepseek-v4.1-flash-1214", target_provider="svip",
        target_model_id="gpt-6.3-astra", source_generation=2,
        sparse_intent_hash="c" * 64, context_digest_sha256="b" * 64,
        handoff_mode="sparse_projection", context_window_tokens=1000,
        observed_ratio=0.8, threshold_ratio=0.8, reason="threshold",
    )
    with pytest.raises(ValueError, match="active intent hash"):
        GoalContractBundle(bundle.intent_slice, bundle.engineer_envelope, handoff)


def test_contract_bundle_rejects_envelope_with_different_intent_content():
    bundle = _contract_bundle()
    other_intent = IntentSlice(
        intent_id="intent-other", parent_goal_id="goal-1",
        parent_intent_hash="a" * 64, step_id="step-other",
        objective="读取另一授权文件", authorization_scope=("workspace/b.txt",),
        prohibitions=("read unauthorized paths",), acceptance="other file exists",
        status="active", generation=2,
    )
    other_envelope = EngineerTaskEnvelope(
        task_id="task-other", goal_id="goal-1", generation=2,
        intent_slice=other_intent, tool_allowlist=("read_file",),
        path_allowlist=("workspace/b.txt",),
        acceptance_rubric=bundle.engineer_envelope.acceptance_rubric,
        required_evidence=bundle.engineer_envelope.required_evidence,
        report_schema=bundle.engineer_envelope.report_schema,
    )
    with pytest.raises(ValueError, match="bundle intent hash"):
        GoalContractBundle(bundle.intent_slice, other_envelope)


def test_contract_bound_goal_rejects_adapter_without_engineer_context(tmp_path: Path):
    class _LegacyAdapter(_ScriptedAdapter):
        def build_runtime(self, *, cancel_event=None, goal_context=None):
            return _Runtime()

    controller = GoalController(
        tmp_path / "missing-engineer-context.json",
        _spec(contract_bundle=_contract_bundle()),
        _LegacyAdapter([GoalDecision(True, "completed", verified=True)]),
    )
    result = controller.run()
    assert result["status"] == "failed"
    assert result["reason"] == "adapter_error"


def _accepted_grade(bundle: GoalContractBundle,
                    evidence_refs: tuple[str, ...] = ("tool_success",)
                    ) -> BinaryGrade:
    return BinaryGrade.from_envelope(
        bundle.engineer_envelope,
        (BinaryScore("exists", 1, evidence_refs),),
        "automated_check",
    )


def test_contract_bound_goal_requires_binary_grade_and_verified_intent(tmp_path: Path):
    bundle = _contract_bundle(status="verified")
    adapter = _EngineerContextAdapter()
    adapter.decisions = [
        GoalDecision(True, "completed", verified=True),
    ]
    result = GoalController(
        tmp_path / "grade-required.json", _spec(contract_bundle=bundle), adapter,
    ).run()
    assert result["status"] == "needs_reconciliation"
    assert result["reason"] == "binary_grade_required"


def test_contract_bound_goal_accepts_grade_and_persists_it(tmp_path: Path):
    bundle = _contract_bundle(status="verified")
    grade = _accepted_grade(bundle)

    class _GradedAdapter(_EngineerContextAdapter):
        def __init__(self):
            super().__init__()
            self.decisions = [GoalDecision(
                True, "completed", verified=True, binary_grade=grade,
            )]

    path = tmp_path / "grade-accepted.json"
    result = GoalController(path, _spec(contract_bundle=bundle), _GradedAdapter()).run()
    assert result["status"] == "completed"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["last_grade"]["status"] == "accepted"
    restored = GoalController(path, _spec(contract_bundle=bundle), _GradedAdapter()).load_state()
    assert restored.last_grade == grade


def test_pending_intent_accepts_concrete_grade_evidence_and_recovers(
        tmp_path: Path):
    bundle = _contract_bundle(status="pending")
    grade = _accepted_grade(
        bundle, (
            "tool_success", "tool_success:read_file",
            "tool_success:read_file:call-3",
        ),
    )

    class _GradedAdapter(_EngineerContextAdapter):
        def __init__(self):
            super().__init__()
            self.decisions = [GoalDecision(
                True, "completed", verified=True, binary_grade=grade,
            )]

    path = tmp_path / "pending-grade-accepted.json"
    result = GoalController(path, _spec(contract_bundle=bundle), _GradedAdapter()).run()
    assert result["status"] == "completed"
    assert result["evidence_refs"] == (
        "tool_success", "tool_success:read_file",
        "tool_success:read_file:call-3",
    )
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["last_grade"]["status"] == "accepted"
    assert payload["evidence_refs"] == [
        "tool_success", "tool_success:read_file",
        "tool_success:read_file:call-3",
    ]

    restored = GoalController(
        path, _spec(contract_bundle=bundle), _GradedAdapter(),
    ).load_state()
    assert restored.status == "completed"
    assert restored.last_grade == grade


@pytest.mark.parametrize("grade_kind", ["missing", "mismatched"])
def test_pending_intent_without_matching_grade_stays_needs_reconciliation(
        tmp_path: Path, grade_kind: str):
    bundle = _contract_bundle(status="pending")
    grade = None
    if grade_kind == "mismatched":
        grade = _accepted_grade(
            _contract_bundle(goal_id="other-goal"),
            (
                "tool_success", "tool_success:read_file",
                "tool_success:read_file:call-3",
            ),
        )

    class _GradedAdapter(_EngineerContextAdapter):
        def __init__(self):
            super().__init__()
            self.decisions = [GoalDecision(
                True, "completed", verified=True, binary_grade=grade,
            )]

    result = GoalController(
        tmp_path / f"pending-grade-{grade_kind}.json",
        _spec(contract_bundle=bundle), _GradedAdapter(),
    ).run()
    assert result["status"] == "needs_reconciliation"
    assert result["reason"] == (
        "binary_grade_mismatch" if grade_kind == "mismatched"
        else "binary_grade_required"
    )


def test_rejected_binary_grade_cannot_complete_goal(tmp_path: Path):
    bundle = _contract_bundle(status="verified")
    rejected = BinaryGrade.from_envelope(
        bundle.engineer_envelope,
        (BinaryScore("exists", 0, ()),),
        "automated_check",
    )
    adapter = _EngineerContextAdapter()
    adapter.decisions = [GoalDecision(
        True, "completed", verified=True, binary_grade=rejected,
    )]
    result = GoalController(
        tmp_path / "grade-rejected.json", _spec(contract_bundle=bundle), adapter,
    ).run()
    assert result["status"] == "needs_reconciliation"
    assert result["reason"] == "binary_grade_rejected"


def test_completed_bundle_state_without_accepted_grade_is_rejected(tmp_path: Path):
    bundle = _contract_bundle(status="verified")
    path = tmp_path / "tampered-completed.json"
    controller = GoalController(path, _spec(contract_bundle=bundle), _EngineerContextAdapter())
    controller.load_state()
    controller._require_state().status = "completed"
    controller._write_state()
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["last_grade"] = None
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="accepted binary grade"):
        GoalController(path, _spec(contract_bundle=bundle), _EngineerContextAdapter()).load_state()


def test_goal_state_rejects_oversized_grade_evidence(tmp_path: Path):
    bundle = _contract_bundle(status="verified")
    oversized = BinaryGrade.from_envelope(
        bundle.engineer_envelope,
        (BinaryScore("exists", 1, ("x" * 1025,)),),
        "automated_check",
    )
    from oi_core.goal import GoalState
    with pytest.raises(ValueError, match="1024"):
        GoalState(
            status="paused", goal_id="goal-1", objective="o", acceptance="a",
            last_grade=oversized,
        )
