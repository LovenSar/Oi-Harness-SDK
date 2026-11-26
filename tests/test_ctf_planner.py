from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from agent_runtime.budget import RequestAttemptBudget
from agent_runtime.contracts import SessionSpec
from agent_runtime.domains.ctf_planner import (
    build_planner_prompt, ctf_planner_message, ctf_planner_metadata,
    ctf_planner_session_id, has_ctf_planner_message, run_ctf_planner,
)
from agent_runtime.storage import SQLiteRuntimeStore


class PlannerPromptTests(unittest.TestCase):
    def test_prompt_carries_challenge_and_executed_commands(self):
        messages = [
            {"role": "system", "content": "**Challenge** demo\nURL http://x"},
            {"role": "assistant", "content":
             '<|DSML|invoke name="bash"><|DSML|parameter name="command">'
             'nmap -sV target</|DSML|parameter></|DSML|invoke>'},
            {"role": "user", "content": "Result:\n80/tcp open http"},
        ]
        prompt = build_planner_prompt(messages)
        self.assertIn("**Challenge** demo", prompt[1]["content"])
        self.assertIn("nmap -sV target", prompt[1]["content"])
        self.assertIn("80/tcp open http", prompt[1]["content"])
        self.assertIn("No tool calls, plan only", prompt[0]["content"])


class CTFPlannerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.store = SQLiteRuntimeStore(Path(self.temporary.name) / "runtime.sqlite3")
        spec = SessionSpec(
            domain="ctf", workspace=str(Path(self.temporary.name)),
            model_config_id="fixture", model_config_fingerprint="a" * 64,
            policy_version="ctf-core-v1", capabilities=(),
            config_version="ctf-core-v1",
        )
        self.metadata = {**spec.to_dict(), "runtime": "core-v1",
                         "challenge_id": "C1", "target_instance": "inst-1"}
        self.parent_session = "ctf-main"
        self.store.create_session(self.parent_session, self.metadata)

    def tearDown(self):
        self.store.close()
        self.temporary.cleanup()

    def run_planner(self, complete, *, turn=12, request_budget=None, **kwargs):
        return run_ctf_planner(
            store=self.store, parent_session_id=self.parent_session,
            session_metadata=self.metadata, planner_turn=turn,
            prompt=[{"role": "system", "content": "plan only"},
                    {"role": "user", "content": "avoid prior failures"}],
            complete=complete, max_output_tokens=200,
            request_budget=request_budget or RequestAttemptBudget(max_attempts=5),
            **kwargs,
        )

    def test_planner_runs_in_shared_engine_and_reuses_persisted_response(self):
        complete = Mock(side_effect=lambda _messages, *, attempt_guard=None, **_kwargs: (
            ("three concrete steps", None) if attempt_guard() else ("", "budget")
        ))

        first = self.run_planner(complete)
        second = self.run_planner(Mock(side_effect=AssertionError("planner was called twice")))

        session_id = ctf_planner_session_id(self.parent_session, 12)
        self.assertEqual(first.plan, "three concrete steps")
        self.assertEqual(first.status, "completed")
        self.assertEqual(first.request_attempts, 1)
        self.assertEqual(second.plan, first.plan)
        self.assertTrue(second.recovered)
        self.assertEqual(self.store.get_session(session_id)["status"], "idle")
        self.assertEqual(len(self.store.list_runs(session_id)), 1)
        self.assertEqual(self.store.load_messages(session_id)[-1]["content"],
                         "three concrete steps")

    def test_planner_output_is_never_dispatched_as_a_tool_call(self):
        output = '{"tool":"submit_flag","flag":"FLAG{must_not_submit}"}'

        def complete(_messages, *, attempt_guard=None, **_kwargs):
            return (output, None) if attempt_guard() else ("", "budget")

        outcome = self.run_planner(complete)

        session_id = ctf_planner_session_id(self.parent_session, 12)
        run = self.store.list_runs(session_id)[0]
        self.assertEqual(outcome.plan, output)
        self.assertEqual(self.store.list_tool_invocations(run["run_id"]), [])

    def test_planner_message_marker_is_unique_to_parent_and_turn(self):
        message = ctf_planner_message(self.parent_session, 12, "three concrete steps")
        history = [{"role": "system", "content": "test"}, message]

        self.assertTrue(has_ctf_planner_message(history, self.parent_session, 12))
        self.assertFalse(has_ctf_planner_message(history, self.parent_session, 13))
        self.assertFalse(has_ctf_planner_message(history, "another-session", 12))

    def test_interrupted_planner_is_not_reissued_after_restart(self):
        session_id = ctf_planner_session_id(self.parent_session, 12)
        metadata = ctf_planner_metadata(self.metadata, self.parent_session, 12)
        budget = RequestAttemptBudget(max_attempts=5)
        metadata["request_attempts_before"] = budget.attempts_used
        self.store.create_session(session_id, metadata)
        self.store.begin_run(session_id, "planner-run-1", [
            {"role": "system", "content": "plan only"},
            {"role": "user", "content": "avoid prior failures"},
        ])
        self.assertTrue(budget.reserve_attempt())
        self.store._leases.release(session_id)
        recovered = self.store.recover_interrupted(session_id)
        self.assertEqual(recovered[0]["status"], "interrupted")

        complete = Mock(side_effect=AssertionError("ambiguous request must not replay"))
        outcome = self.run_planner(complete, request_budget=budget)

        complete.assert_not_called()
        self.assertEqual(outcome.status, "interrupted")
        self.assertEqual(outcome.request_attempts, 1)
        self.assertIsNone(outcome.plan)
        self.assertFalse(outcome.usage_complete)
        self.assertTrue(outcome.recovered)

    def test_planner_closes_its_usage_context_in_a_finally(self):
        timeline = []
        calls = {"n": 0}

        def complete(_messages, *, attempt_guard=None, **_kwargs):
            calls["n"] += 1
            if not attempt_guard():
                return "", "budget"
            return ("step one", None) if calls["n"] == 1 else ("", "budget")

        begin = Mock(side_effect=lambda: timeline.append("begin"))
        end = Mock(side_effect=lambda: timeline.append("end"))

        outcome = self.run_planner(
            complete, begin_usage=begin, end_usage=end)

        begin.assert_called_once()
        end.assert_called_once()
        self.assertEqual(timeline, ["begin", "end"])
        self.assertEqual(outcome.status, "completed")


if __name__ == "__main__":
    unittest.main()
