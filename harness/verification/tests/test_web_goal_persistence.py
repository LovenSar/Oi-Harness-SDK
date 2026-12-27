"""Web Goal projection persistence and restart recovery gates."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
import unittest

from oi_core.contracts import ModelResponse
from harness.tools.web_chat.server import ChatSession


class _Model:
    output_token_limit = 1024

    def complete(self, messages):
        return ModelResponse(
            text="done",
            history_items=({"role": "assistant", "content": "done"},),
        )

    def complete_with_context(self, messages, request_context):
        return self.complete(messages)

    def estimate_request_tokens(self, messages, output_tokens: int = 0) -> int:
        return 16

    def format_tool_results(self, results):
        return []


class _Executor:
    def execute(self, call):
        return "ok"


def _wait_idle(session: ChatSession) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not session.busy:
            return
        time.sleep(0.01)
    raise AssertionError("session did not become idle")


class WebGoalPersistenceTests(unittest.TestCase):
    def test_unverified_goal_survives_new_chat_session(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            first = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                result = first.goal_action({
                    "action": "start",
                    "objective": "persist goal",
                    "acceptance": "response is recorded",
                })
                self.assertTrue(result["ok"])
                _wait_idle(first)
                goal_path = workspace / "journal" / "goal.json"
                self.assertTrue(goal_path.is_file())
                self.assertNotIn("RAW_TOOL_OUTPUT", goal_path.read_text(encoding="utf-8"))
            finally:
                first.close()

            second = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                goal = second.goal_snapshot()["goal"]
                self.assertIsNotNone(goal)
                self.assertEqual(goal["objective"], "persist goal")
                self.assertEqual(goal["status"], "paused")
                self.assertEqual(goal["next_action"], "verify")
            finally:
                second.close()

    def test_active_goal_becomes_recovery_required_after_restart(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            first = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                first._goal = {
                    "goal_id": "goal-restart",
                    "objective": "resume goal",
                    "acceptance": "checkpoint exists",
                    "status": "running",
                    "phase": "run",
                    "next_action": "model_run",
                    "beat_count": 1,
                    "generation": 2,
                    "checkpoint_ref": "cp-1",
                    "evidence_refs": ["evidence:1"],
                    "owner": "advisor",
                    "run_id": "run-1",
                    "reason": "",
                    "can_resume": False,
                }
                first._publish_goal_state()
                payload = json.loads(
                    (workspace / "journal" / "goal.json").read_text(encoding="utf-8")
                )
                self.assertEqual(payload["goal"]["goal_id"], "goal-restart")
            finally:
                first.close()

            second = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                goal = second.goal_snapshot()["goal"]
                self.assertEqual(goal["status"], "recovery_required")
                self.assertEqual(goal["next_action"], "recover")
                self.assertTrue(goal["can_resume"])
            finally:
                second.close()


if __name__ == "__main__":
    unittest.main()
