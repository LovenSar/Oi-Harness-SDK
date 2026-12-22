"""A3 状态模型：显式枚举 + 不可变 frozen 快照 + 迁移关系完整性。"""
from __future__ import annotations

import dataclasses
import unittest
from typing import Any

from hypothesis import given, settings, strategies as st

from oi_core.contracts import (
    Lifecycle,
    LifecycleState,
    ProtocolError,
    RunStateSnapshot,
    RunStatus,
    TERMINAL_LIFECYCLE_STATES,
    legal_lifecycle_targets,
)
from oi_core.engine import AgentRuntime
from oi_core.policy import AllowAllPolicy
from oi_core.tools import TOOL_SPECS


STATES = list(LifecycleState)


class FrozenSnapshotTests(unittest.TestCase):
    def test_all_fields_are_frozen_and_hashable(self) -> None:
        snap = RunStateSnapshot(run_id="r1", session_id="s1", turn=2,
                                lifecycle=LifecycleState.MODEL_PENDING,
                                status=RunStatus.COMPLETED,
                                pending_tool_ids=["a", "b"],
                                active_tool_ids=("a",), last_error="", version=3)
        self.assertEqual(snap.pending_tool_ids, ("a", "b"))
        self.assertIsInstance(snap.pending_tool_ids, tuple)
        self.assertEqual(hash(snap), hash(snap))
        self.assertEqual(snap.to_dict()["lifecycle"], "ModelPending")
        for field in dataclasses.fields(RunStateSnapshot):
            with self.assertRaises(dataclasses.FrozenInstanceError):
                setattr(snap, field.name, "changed")
        with self.assertRaises(AttributeError):
            snap.pending_tool_ids.append("c")  # type: ignore[attr-defined]
        self.assertEqual(len(dataclasses.astuple(snap)[5]), 2)

    def test_transition_returns_new_snapshot_without_mutating_old(self) -> None:
        original = RunStateSnapshot(run_id="r", version=0)
        nxt = original.transition(LifecycleState.PREPARING, turn=1)
        self.assertIsNot(original, nxt)
        self.assertEqual(original.lifecycle, LifecycleState.QUEUED)
        self.assertEqual(original.version, 0)
        self.assertEqual(nxt.lifecycle, LifecycleState.PREPARING)
        self.assertEqual(nxt.version, 1)
        self.assertEqual(nxt.turn, 1)
        self.assertEqual(nxt.run_id, "r")

    def test_illegal_transition_raises_and_leaves_snapshot_intact(self) -> None:
        snap = RunStateSnapshot(lifecycle=LifecycleState.QUEUED)
        with self.assertRaises(ProtocolError):
            snap.transition(LifecycleState.COMPLETED)
        self.assertEqual(snap.lifecycle, LifecycleState.QUEUED)
        self.assertEqual(snap.version, 0)
        with self.assertRaises(ProtocolError):
            snap.transition("Preparing")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            snap.transition(LifecycleState.PREPARING, version=99)
        with self.assertRaises(TypeError):
            snap.transition(LifecycleState.PREPARING, lifecycle=LifecycleState.FAILED)

    def test_validation_of_snapshot_inputs(self) -> None:
        with self.assertRaises(ProtocolError):
            RunStateSnapshot(lifecycle="Queued")  # type: ignore[arg-type]
        with self.assertRaises(ProtocolError):
            RunStateSnapshot(status="completed")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            RunStateSnapshot(turn=-1)
        with self.assertRaises(ValueError):
            RunStateSnapshot(version=-1)
        with self.assertRaises(TypeError):
            RunStateSnapshot(pending_tool_ids="abc")  # type: ignore[arg-type]

    def test_terminal_states_have_no_legal_successor(self) -> None:
        self.assertEqual(TERMINAL_LIFECYCLE_STATES, frozenset({
            LifecycleState.COMPLETED, LifecycleState.FAILED,
            LifecycleState.CANCELLED}))
        for state in STATES:
            targets = legal_lifecycle_targets(state)
            if state in TERMINAL_LIFECYCLE_STATES:
                self.assertEqual(targets, frozenset())
                snap = RunStateSnapshot(lifecycle=state, version=4)
                self.assertTrue(snap.terminal)
                for target in STATES:
                    with self.assertRaises(ProtocolError):
                        snap.transition(target)
            else:
                self.assertTrue(targets, f"{state} must have a legal exit")
                self.assertNotIn(state, targets, "no self loops in lifecycle table")

    def test_every_lifecycle_edge_is_exercised_by_transition(self) -> None:
        exercised = 0
        for state in STATES:
            for target in legal_lifecycle_targets(state):
                snap = RunStateSnapshot(lifecycle=state, version=2)
                nxt = snap.transition(target)
                self.assertEqual(nxt.lifecycle, target)
                self.assertEqual(nxt.version, 3)
                exercised += 1
        self.assertGreater(exercised, 30)

    def test_lifecycle_snapshot_and_runtime_accessor(self) -> None:
        lifecycle = Lifecycle()
        lifecycle.transition(LifecycleState.PREPARING)
        snap = lifecycle.snapshot(run_id="abc", turn=1)
        self.assertEqual(snap.lifecycle, LifecycleState.PREPARING)
        self.assertEqual(snap.run_id, "abc")

        class DummyTools:
            def execute(self, call: Any) -> str:
                return ""
            def format_tool_results(self, results: Any) -> tuple[dict[str, Any], ...]:
                return ()

        class DummyModel:
            def complete(self, messages: Any) -> Any:
                from oi_core.contracts import ModelResponse
                return ModelResponse(text="done", history_items=(
                    {"role": "assistant", "content": "done"},))
            def complete_with_context(self, messages: Any, ctx: Any = None) -> Any:
                return self.complete(messages)

        runtime = AgentRuntime(DummyModel(), DummyTools(),
                               [{"role": "user", "content": "hi"}],
                               policy=AllowAllPolicy(), tool_specs=TOOL_SPECS)
        runtime.run()
        state = runtime.state_snapshot(status=RunStatus.COMPLETED)
        self.assertEqual(state.lifecycle, LifecycleState.COMPLETED)
        self.assertTrue(state.terminal)
        self.assertEqual(state.run_id, runtime.run_id)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            state.turn = 99  # type: ignore[misc]


class SnapshotHypothesisProperties(unittest.TestCase):
    @settings(max_examples=120, deadline=None)
    @given(st.lists(st.sampled_from(STATES), max_size=15))
    def test_any_target_sequence_either_raises_or_yields_new_legal_snapshot(
            self, targets: list[LifecycleState]) -> None:
        snap = RunStateSnapshot(run_id="prop", turn=0, version=0)
        expected_version = 0
        for target in targets:
            before = snap
            allowed = target in legal_lifecycle_targets(before.lifecycle)
            if allowed:
                snap = before.transition(target)
                expected_version += 1
                self.assertEqual(snap.lifecycle, target)
                self.assertEqual(snap.version, expected_version)
                self.assertEqual(before.version, expected_version - 1)
                self.assertIsNot(before, snap)
            else:
                with self.assertRaises(ProtocolError):
                    before.transition(target)
                self.assertEqual(snap, before)

    @settings(max_examples=120, deadline=None)
    @given(st.text(max_size=20), st.integers(min_value=0, max_value=10**6),
           st.lists(st.text(min_size=1, max_size=8), max_size=6))
    def test_snapshot_fields_are_normalized_and_preserve_value_semantics(
            self, run_id: str, version: int, ids: list[str]) -> None:
        snap = RunStateSnapshot(run_id=run_id, version=version,
                                pending_tool_ids=ids, active_tool_ids=tuple(ids))
        self.assertEqual(snap.pending_tool_ids, tuple(snap.active_tool_ids))
        self.assertEqual(snap.run_id, run_id)
        self.assertEqual(snap.version, version)
        self.assertEqual(hash(snap), hash(dataclasses.replace(snap)))


if __name__ == "__main__":
    unittest.main()