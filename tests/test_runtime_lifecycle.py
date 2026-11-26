from __future__ import annotations

import unittest

from agent_runtime.contracts import (
    Checkpoint, Lifecycle, LifecycleState, Message, ModelEvent, ProtocolError,
    RunOutcome, RunStatus,
)
from agent_runtime.engine import AgentRuntime


class RecordingModel:
    def complete(self, _messages):
        from agent_runtime.contracts import ModelResponse
        return ModelResponse(text="done", history_items=({"role": "assistant", "content": "done"},))


class LifecycleContractTests(unittest.TestCase):
    def test_new_records_and_reexports_keep_one_definition(self):
        from agent_runtime.contracts import PolicyDecision, ToolSpec
        from agent_runtime.policy import PolicyDecision as PolicyDecisionSource
        from agent_runtime.tools import ToolSpec as ToolSpecSource

        self.assertIs(ToolSpec, ToolSpecSource)
        self.assertIs(PolicyDecision, PolicyDecisionSource)
        self.assertEqual(Message("user", "hello").role, "user")
        self.assertEqual(ModelEvent("text_delta", "x").kind, "text_delta")
        self.assertEqual(RunOutcome(RunStatus.COMPLETED).status, RunStatus.COMPLETED)
        snapshot = Checkpoint(1, 2, ("call-1",), ("call-2",), {"remaining": 1}, ("task-1",))
        self.assertEqual(snapshot.pending_approvals, ("call-2",))
        with self.assertRaises(ProtocolError):
            Message("narrator", "no")

    def test_illegal_lifecycle_transition_fails_closed(self):
        life = Lifecycle()
        with self.assertRaises(ProtocolError):
            life.transition(LifecycleState.COMPLETED)
        life.transition(LifecycleState.PREPARING)
        life.arrive(LifecycleState.CANCELLED)
        self.assertEqual(life.state, LifecycleState.CANCELLED)
        with self.assertRaises(ProtocolError):
            life.transition(LifecycleState.PREPARING)

    def test_engine_records_completed_after_a_text_turn(self):
        runtime = AgentRuntime(RecordingModel(), type("Tools", (), {"execute": lambda self, call: ""})(), [])
        result = runtime.run()
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(runtime.lifecycle.state, LifecycleState.COMPLETED)


if __name__ == "__main__":
    unittest.main()
