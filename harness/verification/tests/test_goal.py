"""SDK GoalController 的离线确定性回归。"""
from __future__ import annotations

import json
from pathlib import Path
import threading

import pytest

from oi_core import GoalAdapter, GoalController, GoalDecision, GoalSpec
from oi_core.goal import GoalStateRevisionConflictError


class _Runtime:
    def __init__(self, value: str = "RAW_TOOL_OUTPUT") -> None:
        self.value = value

    def run(self) -> str:
        return self.value


class _ScriptedAdapter:
    def __init__(self, decisions: list[GoalDecision], *, fail_build: bool = False) -> None:
        self.decisions = decisions
        self.build_count = 0
        self.cancelled = False
        self.fail_build = fail_build

    def build_runtime(self, *, cancel_event=None, goal_context=None):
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


def _spec(**changes) -> GoalSpec:
    values = {
        "goal_id": "goal-1",
        "objective": "完成目标",
        "acceptance": "有独立证据",
        "max_beats": 10,
    }
    values.update(changes)
    return GoalSpec(**values)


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
        def build_runtime(self, *, cancel_event=None, goal_context=None):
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
