from __future__ import annotations

import copy
import json
import os
import sys
import threading
import unittest
from unittest.mock import Mock, patch

from agent_runtime.state import RuntimeState
from agent_runtime.storage import SQLiteRuntimeStore
from agent_runtime.contracts import ModelResponse, SessionSpec, ToolCall, ToolResult
from agent_runtime.domains.ctf_journal import CTFRunJournal
from test_champion_agent import agent, setup_env


class ChampionAgentCoreRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.root = setup_env(self)
        agent._exhausted_questions.clear()
        agent._attempt_counts.clear()

    def tearDown(self):
        agent.WORK_DIR = self.old_work
        agent.RESULT_PATH = self.old_work / "result.json"
        agent.BLACKBOARD = self.old_work / "blackboard.json"
        agent._tool_history.clear()
        agent._exhausted_questions.clear()
        agent._attempt_counts.clear()
        self.tmp.cleanup()

    def test_submission_history_is_not_read_by_the_harness(self):
        """Submission history is a platform contract, not a harness concern."""
        with patch.dict(os.environ, {
            "CORTEX_AGENT_URL": "https://gateway.invalid",
            "CORTEX_AGENT_TOKEN": "short-lived", "CTFY_PLATFORM_URL": "",
            "CTFY_TOKEN": "",
        }, clear=False), patch.object(agent, "request_json") as request:
            blocked = agent.list_submissions("C1 /flag")
        self.assertTrue(blocked["not_started"])
        self.assertEqual(blocked["error"], "no_platform")
        request.assert_not_called()

        with patch.dict(os.environ, {
            "CORTEX_AGENT_URL": "", "CTFY_PLATFORM_URL": "https://platform.invalid/",
            "CTFY_TOKEN": "platform-token",
        }, clear=False), patch.object(agent, "request_json") as request:
            response = agent.list_submissions("C1 /flag")

        # The platform endpoint and receipt format are runtime contracts, so
        # the harness does not read them; the model queries the platform.
        self.assertEqual(response["error"], "no_platform")
        self.assertTrue(response["not_started"])
        request.assert_not_called()

    def test_core_restores_wrong_submission_attempt_caps_from_journal(self):
        task = {"questions": [{"id": "flag"}]}
        invocations = [{
            "name": "submit_flag", "arguments": {"flag": "FLAG{wrong}"},
            "result": {"output": "❌ WRONG — platform confirmed rejection"},
        } for _ in range(3)]

        agent._restore_ctf_submission_attempts(task, invocations)

        self.assertEqual(agent._attempt_counts, {"flag": 3})
        self.assertIn("flag", agent._exhausted_questions)

    def test_core_session_metadata_fingerprints_model_without_storing_secrets(self):
        task = {"challenge": {"id": "C1"}, "target_instance": "inst-1"}
        base_config = {
            "CORTEX_AGENT_URL": "", "LLM_MODEL": "fixture-model",
            "OPENAI_MODEL": "", "LLM_BASE_URL": "https://model.invalid/v1",
            "OPENAI_BASE_URL": "", "LLM_REASONING_EFFORT": "medium",
            "LLM_API_KEY": "secret-one",
        }
        with patch.dict(os.environ, base_config, clear=False):
            metadata = agent._ctf_core_session_metadata(task)
            spec = SessionSpec.from_dict(metadata)
            with patch.dict(os.environ, {"LLM_API_KEY": "secret-two"}):
                rotated_key = agent._ctf_core_session_metadata(task)
            with patch.dict(os.environ, {"LLM_MODEL": "different-model"}):
                changed_model = agent._ctf_core_session_metadata(task)

        self.assertEqual(spec.domain, "ctf")
        self.assertEqual(spec.model_config_id, "openai-compatible:fixture-model")
        self.assertEqual(spec.execution_profile, "local")
        self.assertEqual(metadata["challenge_id"], "C1")
        self.assertEqual(metadata["target_instance"], "inst-1")
        self.assertEqual(metadata["model_config_fingerprint"],
                         rotated_key["model_config_fingerprint"])
        self.assertNotEqual(metadata["model_config_fingerprint"],
                            changed_model["model_config_fingerprint"])
        self.assertNotIn("secret", json.dumps(metadata))

    def test_core_session_metadata_binds_gateway_execution_id(self):
        task = {"challenge": {"id": "C1"}, "target_instance": "inst-1"}
        with patch.dict(os.environ, {
                "CORTEX_AGENT_TOKEN": "scoped-token",
                "CHAMPION_EXECUTION_ID": "job-20261111-a1b2c3d4",
        }, clear=False):
            metadata = agent._ctf_core_session_metadata(task)
        self.assertEqual(metadata["execution_id"], "job-20261111-a1b2c3d4")

        with patch.dict(os.environ, {
                "CORTEX_AGENT_TOKEN": "scoped-token", "CHAMPION_EXECUTION_ID": "",
        }, clear=False), self.assertRaisesRegex(ValueError, "execution ID"):
            agent._ctf_core_session_metadata(task)

    def test_hosted_core_run_without_execution_id_stops_before_model_call(self):
        task = json.loads((self.root / "task.json").read_text(encoding="utf-8"))
        with patch.dict(os.environ, {
                "CHAMPION_RUNTIME": "core", "CORTEX_AGENT_TOKEN": "scoped-token",
                "CHAMPION_EXECUTION_ID": "",
        }, clear=False), patch.object(agent, "llm") as model:
            result = agent.run_agent(task)

        model.assert_not_called()
        self.assertEqual(result["stop_reason"], "runtime_journal_invalid")

    def test_core_session_metadata_binds_the_context_window_setting(self):
        task = {"challenge": {"id": "C1"}, "target_instance": "inst-1"}
        with patch.dict(os.environ, {"CHAMPION_CONTEXT_WINDOW_TOKENS": "4096"}):
            metadata = agent._ctf_core_session_metadata(task)
            with patch.dict(os.environ, {"CHAMPION_CONTEXT_WINDOW_TOKENS": "8192"}):
                changed = agent._ctf_core_session_metadata(task)

        self.assertEqual(metadata["context_window_tokens"], 4096)
        self.assertNotEqual(metadata["model_config_fingerprint"],
                            changed["model_config_fingerprint"])
        with patch.dict(os.environ):
            os.environ.pop("CHAMPION_CONTEXT_WINDOW_TOKENS", None)
            self.assertEqual(
                agent.context_window_limit({"context_window_tokens": 3072}), 3072)
        for invalid in (0, True, "1.5", "-2"):
            with self.subTest(invalid=invalid), patch.dict(
                    os.environ, {"CHAMPION_CONTEXT_WINDOW_TOKENS": str(invalid)}):
                with self.assertRaises(ValueError):
                    agent.context_window_limit(task)

    def test_core_session_metadata_binds_task_content_but_ignores_live_question_state(self):
        task = {
            "challenge": {"id": "C1", "description": "service challenge"},
            "target_instance": "inst-1",
            "target_endpoints": ["http://target.invalid"],
            "questions": [{"id": "flag", "prompt": "submit flag", "choices": ["A", "B"],
                           "attempts_remaining": 3, "answered_correctly": False,
                           "unlocked": True}],
        }
        live_update = copy.deepcopy(task)
        live_update["questions"][0].update(
            attempts_remaining=1, answered_correctly=True, unlocked=False)
        changed_task = copy.deepcopy(task)
        changed_task["questions"][0]["prompt"] = "different question"

        with patch.dict(os.environ, {"LLM_API_KEY": "secret"}, clear=False):
            original = agent._ctf_core_session_metadata(task)
            refreshed = agent._ctf_core_session_metadata(live_update)
            changed = agent._ctf_core_session_metadata(changed_task)

        self.assertRegex(original["task_fingerprint"], r"^[0-9a-f]{64}$")
        self.assertEqual(original["task_fingerprint"], refreshed["task_fingerprint"])
        self.assertNotEqual(original["task_fingerprint"], changed["task_fingerprint"])
        self.assertNotIn("service challenge", json.dumps(original))

    def test_core_run_timeout_uses_environment_override_and_rejects_invalid_values(self):
        task = {"run_timeout_seconds": 90}
        with patch.dict(os.environ, {"CHAMPION_RUN_TIMEOUT_SECONDS": "12.5"}):
            self.assertEqual(agent.run_timeout_limit(task), 12.5)
        with patch.dict(os.environ, {"CHAMPION_RUN_TIMEOUT_SECONDS": ""}):
            self.assertEqual(agent.run_timeout_limit(task), 90)
            self.assertEqual(agent.run_timeout_limit({"run_timeout_seconds": 0}), 0.0)
            with self.assertRaisesRegex(ValueError, "non-negative finite"):
                agent.run_timeout_limit({"run_timeout_seconds": -1})
        self.assertEqual(agent.run_timeout_limit({}),
                         agent.DEFAULT_CTF_RUN_TIMEOUT_SECONDS)

    def test_core_unlimited_run_persists_zero_sentinel_and_survives_resume(self):
        state = RuntimeState(challenge_id="C1", budget_accounting_version=1)
        with patch.dict(os.environ, {"CHAMPION_RUN_TIMEOUT_SECONDS": "0"}):
            timeout, deadline = agent.prepare_ctf_run_deadline(
                {}, state, self.root / "runtime_state.json")
        self.assertEqual((timeout, deadline), (0.0, 0.0))

        resumed = RuntimeState.from_dict(json.loads(
            (self.root / "runtime_state.json").read_text(encoding="utf-8")))
        resumed.turn = 3
        resumed.model_calls = 2
        with patch.dict(os.environ, {"CHAMPION_RUN_TIMEOUT_SECONDS": "0"}):
            timeout, deadline = agent.prepare_ctf_run_deadline(
                {}, resumed, self.root / "runtime_state.json")
        self.assertEqual((timeout, deadline), (0.0, 0.0))

    def test_core_run_deadline_persists_across_resume_and_can_only_tighten(self):
        state = RuntimeState(
            challenge_id="C1", turn=2, model_calls=1,
            budget_accounting_version=1,
            budget_max_request_attempts=agent.LLM_RETRIES,
            run_timeout_seconds=100, run_deadline_epoch=1000,
        )
        with patch.object(agent.time, "time", return_value=950), \
                patch.dict(os.environ, {"CHAMPION_RUN_TIMEOUT_SECONDS": "30"}):
            timeout, deadline = agent.prepare_ctf_run_deadline(
                {}, state, self.root / "runtime_state.json")
        self.assertEqual(timeout, 30)
        self.assertEqual(deadline, 980)

        resumed = RuntimeState.from_dict(json.loads(
            (self.root / "runtime_state.json").read_text(encoding="utf-8")))
        with patch.object(agent.time, "time", return_value=965), \
                patch.dict(os.environ, {"CHAMPION_RUN_TIMEOUT_SECONDS": ""}):
            timeout, deadline = agent.prepare_ctf_run_deadline(
                {"run_timeout_seconds": 1800}, resumed,
                self.root / "runtime_state.json")
        self.assertEqual(timeout, 30)
        self.assertEqual(deadline, 980)

    def test_core_resume_refuses_prior_work_without_a_saved_run_deadline(self):
        task = json.loads((self.root / "task.json").read_text())
        RuntimeState(
            challenge_id=str(task["challenge"]["id"]), runtime="core",
            budget_accounting_version=1, request_attempts=1,
            budget_max_request_attempts=agent.LLM_RETRIES,
            turn=1, model_calls=1, stop_reason="max_turns",
        ).write(self.root / "runtime_state.json")
        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "llm") as model:
            result = agent.run_agent(task)
        model.assert_not_called()
        self.assertEqual(result["stop_reason"], "runtime_deadline_unknown")

    def test_core_deadline_stops_active_model_request_and_is_reported(self):
        task = json.loads((self.root / "task.json").read_text())
        task["run_timeout_seconds"] = 0.08
        calls = []

        def wait_for_deadline(_messages, *, attempt_guard=None, cancel_event=None,
                              deadline=None, **_kwargs):
            self.assertTrue(attempt_guard())
            self.assertIsNotNone(deadline)
            calls.append(True)
            self.assertTrue(cancel_event.wait(1))
            return "", "[CANCELLED]"

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 3), \
                patch.object(agent, "llm", side_effect=wait_for_deadline):
            result = agent.run_agent(task)

        self.assertEqual(len(calls), 1)
        self.assertEqual(result["stop_reason"], "deadline_exceeded")
        self.assertEqual(result["run_timeout_seconds"], 0.08)
        saved = json.loads((self.root / "runtime_state.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["stop_reason"], "deadline_exceeded")
        self.assertGreater(saved["run_deadline_epoch"], 0)

    def test_core_deadline_during_shell_preserves_unknown_side_effect_status(self):
        task = json.loads((self.root / "task.json").read_text())
        task["run_timeout_seconds"] = 0.08
        calls = []

        def reply(*_args, attempt_guard=None, **_kwargs):
            self.assertTrue(attempt_guard())
            calls.append(True)
            return '{"tool":"bash","command":"touch result.txt","timeout":10}', None

        def wait_for_deadline(_command, _timeout=60, *, cancel_event=None):
            self.assertTrue(cancel_event.wait(1))
            return "[CANCELLED]\npartial output"

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 3), \
                patch.object(agent, "llm", side_effect=reply), \
                patch.object(agent, "run_bash", side_effect=wait_for_deadline):
            result = agent.run_agent(task)

        self.assertEqual(len(calls), 1)
        # The deadline outranks the reconciliation terminal, and the unknown
        # side effect is still recorded so it can be reconciled by hand.
        self.assertEqual(result["stop_reason"], "deadline_exceeded")
        saved = json.loads((self.root / "runtime_state.json").read_text(encoding="utf-8"))
        pending = saved["pending_reconciliation"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["tool_name"], "bash")
        self.assertEqual(result["model_calls"], 1)

    def test_core_flag_submission_leaves_the_platform_call_to_the_model(self):
        task = json.loads((self.root / "task.json").read_text())

        def reply(*_args, attempt_guard=None, **_kwargs):
            self.assertTrue(attempt_guard())
            return '{"tool":"submit_flag","flag":"FLAG{uct_wins_2026}",' \
                '"question_id":"flag"}', None

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 3), \
                patch.object(agent, "llm", side_effect=reply) as llm, \
                patch.object(agent, "ctfy_api", return_value={"error": "read timed out"}) as api:
            result = agent.run_agent(task)

        # The harness does not post submissions any more: nothing was sent,
        # so there is no ambiguous transport outcome to reconcile. The refusal
        # is a known outcome and the run keeps going.
        api.assert_not_called()
        self.assertNotEqual(result["stop_reason"], "needs_reconciliation")
        saved = json.loads((self.root / "runtime_state.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["pending_reconciliation"], [])
        self.assertGreaterEqual(llm.call_count, 1)

    def test_core_recovers_unknown_tool_outcome_from_sqlite_after_state_checkpoint_gap(self):
        task = json.loads((self.root / "task.json").read_text())
        deadline = agent.time.time() + 1800
        state = RuntimeState(
            challenge_id="C1", runtime="core", model_calls=1, turn=1,
            budget_accounting_version=1, request_attempts=1,
            budget_max_request_attempts=3, run_timeout_seconds=1800,
            run_deadline_epoch=deadline,
        )
        journal = CTFRunJournal.open(
            self.root / "runtime.sqlite3", state, self.root / "runtime_state.json",
            agent._ctf_core_session_metadata(task),
            [{"role": "system", "content": "initial"}], prior_work=False,
        )
        call = ToolCall("call-unknown", "submit_flag", {"question_id": "flag",
                                                            "flag": "FLAG{candidate}"})
        journal.store.begin_run(journal.session_id, "run-unknown")
        journal.store.commit_model_response(
            journal.session_id, "run-unknown", "turn-unknown",
            ModelResponse(text="submit", tool_calls=(call,),
                          history_items=({"role": "assistant", "content": "submit"},)),
        )
        journal.store.start_tool_calls("run-unknown", [call])
        unknown = ToolResult("call-unknown", "submit_flag", "read timed out", "failed",
                             "submission outcome unknown", True)
        journal.store.finish_tool_call("run-unknown", unknown)
        journal.store.commit_tool_results(
            journal.session_id, "run-unknown", [unknown],
            [{"role": "user", "content": "submission outcome unknown"}],
        )
        journal.store.finish_run(journal.session_id, "run-unknown", "completed", {})
        journal.close()

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 1), \
                patch.object(agent, "llm") as model:
            result = agent.run_agent(task)

        model.assert_not_called()
        self.assertEqual(result["stop_reason"], "needs_reconciliation")
        self.assertEqual(result["pending_reconciliation"][0]["call_id"], "call-unknown")
        saved = json.loads((self.root / "runtime_state.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["pending_reconciliation"][0]["tool_name"], "submit_flag")

    def test_core_runtime_uses_shared_engine_and_preserves_ctf_receipt_rules(self):
        task = json.loads((self.root / "task.json").read_text())
        admitted_attempts = []
        output_limits = []
        script = iter([
            '{"tool":"bash","command":"cat attachments/flag.txt"}'
            "\n[TRIAL] authentication-jwt assigned=uct reward=0.5",
            '{"tool":"submit_flag","flag":"FLAG{uct_wins_2026}","question_id":"flag"}',
            "DONE",
        ])

        def admitted_reply(*_args, attempt_guard=None, **_kwargs):
            self.assertTrue(attempt_guard())
            output_limit = _kwargs.get("max_tokens")
            self.assertIsInstance(output_limit, int)
            self.assertGreaterEqual(output_limit, 1)
            self.assertLessEqual(output_limit, 30000)
            output_limits.append(output_limit)
            admitted_attempts.append(len(admitted_attempts) + 1)
            saved_checkpoint = json.loads(
                (self.root / "runtime_state.json").read_text(encoding="utf-8"))
            self.assertEqual(saved_checkpoint["request_attempts"], len(admitted_attempts))
            return next(script), None

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core",
                                     "CHAMPION_CONTEXT_WINDOW_TOKENS": "30000"}), \
                patch.object(agent, "MAX_TURNS", 3), \
                patch.object(agent, "llm", side_effect=admitted_reply), \
                patch.object(agent, "submit_flag", return_value="✅ CORRECT — {\"correct\": true}"), \
                patch.object(agent, "run_bash", return_value="FLAG{uct_wins_2026}\n"):
            result = agent.run_agent(task)
        self.assertEqual(result["runtime"], "core")
        self.assertEqual(result["solved"], ["flag"])
        self.assertTrue(result["fully_solved"])
        self.assertEqual(result["model_calls"], 2)
        self.assertEqual(result["tool_calls_made"], 2)
        self.assertEqual(result["stop_reason"], "done")
        self.assertEqual(result["request_attempts"], 2)
        self.assertEqual(len(output_limits), 2)
        self.assertEqual(result["max_request_attempts"], 3 * agent.LLM_RETRIES)
        self.assertIsNone(result["input_tokens"])
        self.assertFalse(result["usage_complete"])
        saved = json.loads((self.root / "runtime_state.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["budget_accounting_version"], 1)
        self.assertEqual(saved["request_attempts"], 2)
        self.assertEqual(saved["budget_max_request_attempts"], 3 * agent.LLM_RETRIES)
        store = SQLiteRuntimeStore(self.root / "runtime.sqlite3")
        try:
            session_id = saved["runtime_journal_session_id"]
            self.assertEqual(store.get_session(session_id)["status"], "idle")
            runs = store.list_runs(session_id)
            self.assertEqual(len(runs), 2)
            calls = [call for run in runs
                     for call in store.list_tool_invocations(run["run_id"])]
            self.assertEqual({call["name"] for call in calls}, {"bash", "submit_flag"})
            markers = [event for event in store.list_events(session_id)
                       if event["kind"] == "ctf_tool_results_applied"]
            self.assertEqual(len(markers), 2)
        finally:
            store.close()

    def test_core_run_records_a_durable_task_queryable_by_request_identity(self):
        task = json.loads((self.root / "task.json").read_text())
        script = iter([
            '{"tool":"bash","command":"ls"}',
            '{"tool":"submit_flag","flag":"FLAG{ok}","question_id":"flag"}',
            "DONE",
        ])

        def reply(*_args, attempt_guard=None, **_kwargs):
            self.assertTrue(attempt_guard())
            return next(script), None

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 3), \
                patch.object(agent, "llm", side_effect=reply), \
                patch.object(agent, "submit_flag",
                             return_value="✅ CORRECT — {\"correct\": true}"), \
                patch.object(agent, "run_bash", return_value="README.md"):
            result = agent.run_agent(task)
        self.assertEqual(result["stop_reason"], "done")

        store = SQLiteRuntimeStore(self.root / "runtime.sqlite3")
        try:
            session_id = json.loads(
                (self.root / "runtime_state.json").read_text(encoding="utf-8")
            )["runtime_journal_session_id"]
            task_record = store.task_by_request(session_id, session_id)
            self.assertIsNotNone(task_record)
            self.assertEqual(task_record["status"], "completed")
            self.assertEqual(task_record["generation"], 1)
            self.assertIsNotNone(task_record["deadline"])
            self.assertEqual(
                task_record["budget"]["max_model_tokens"],
                result["max_model_tokens"])

            runs = store.list_task_runs(task_record["task_id"])
            self.assertEqual(len(runs), 2)
            names = {call["name"] for run in runs
                     for call in store.list_tool_invocations(run["run_id"])}
            self.assertEqual(names, {"bash", "submit_flag"})
        finally:
            store.close()

    def test_core_rejects_workspace_escape_without_reconciliation(self):
        task = json.loads((self.root / "task.json").read_text(encoding="utf-8"))
        reply = json.dumps({
            "tool": "write_file", "path": "../outside.txt", "content": "blocked",
            "expected_sha256": "missing",
        })

        def model_reply(_messages, *, attempt_guard=None, **_kwargs):
            self.assertTrue(attempt_guard())
            return reply, None

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 1), \
                patch.object(agent, "llm", side_effect=model_reply):
            result = agent.run_agent(task)

        self.assertEqual(result["tool_calls_made"], 1)
        self.assertNotEqual(result["stop_reason"], "needs_reconciliation")
        self.assertEqual(result["pending_reconciliation"], [])

    def test_core_does_not_repeat_a_platform_confirmed_solved_task(self):
        task = json.loads((self.root / "task.json").read_text())
        reply = '{"tool":"submit_flag","question_id":"flag",' \
            '"flag":"FLAG{accepted}"}'
        submissions = []

        def model_reply(_messages, *, attempt_guard=None, **_kwargs):
            self.assertTrue(attempt_guard())
            return reply, None

        def submit(flag, question_id="flag", **_kwargs):
            submissions.append((flag, question_id))
            return "✅ CORRECT — {\"correct\": true}"

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 4), \
                patch.object(agent, "llm", side_effect=model_reply), \
                patch.object(agent, "submit_flag", side_effect=submit):
            first = agent.run_agent(task)

        self.assertEqual(first["stop_reason"], "done")
        self.assertEqual(first["model_calls"], 1)
        self.assertEqual(submissions, [("FLAG{accepted}", "flag")])

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 4), \
                patch.object(agent, "llm") as model, \
                patch.object(agent, "submit_flag", side_effect=submit):
            repeated = agent.run_agent(task)

        model.assert_not_called()
        self.assertEqual(repeated["stop_reason"], "runtime_journal_unknown")
        self.assertEqual(submissions, [("FLAG{accepted}", "flag")])

    def test_core_refuses_resume_when_task_content_changes_for_same_instance(self):
        task = json.loads((self.root / "task.json").read_text())

        def admitted_done(_messages, *, attempt_guard=None, **_kwargs):
            self.assertTrue(attempt_guard())
            return "DONE", None

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 1), \
                patch.object(agent, "llm", side_effect=admitted_done):
            first = agent.run_agent(task)
        self.assertEqual(first["stop_reason"], "max_turns")

        changed_task = copy.deepcopy(task)
        changed_task["questions"][0]["prompt"] = "a different question"
        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 2), \
                patch.object(agent, "llm") as resumed_model:
            resumed = agent.run_agent(changed_task)

        resumed_model.assert_not_called()
        self.assertEqual(resumed["stop_reason"], "runtime_journal_invalid")

    def test_core_resume_restores_journaled_messages_before_next_model_call(self):
        task = json.loads((self.root / "task.json").read_text())
        task["max_turns"] = 4
        task["questions"].append({"id": "key", "prompt": "second answer?"})
        first_script = iter([
            '{"tool":"bash","command":"cat attachments/flag.txt"}',
            '{"tool":"submit_flag","question_id":"flag",'
            '"flag":"FLAG{candidate}"}',
        ])

        def first_reply(_messages, *, attempt_guard=None, **_kwargs):
            self.assertTrue(attempt_guard())
            return next(first_script), None

        submission_calls = []

        def record_submission(flag, question_id="flag", **_kwargs):
            submission_calls.append((flag, question_id))
            return "✅ CORRECT — {\"correct\": true}"

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 2), \
                patch.object(agent, "llm", side_effect=first_reply), \
                patch.object(agent, "run_bash", return_value="FLAG{candidate}\n"), \
                patch.object(agent, "submit_flag", side_effect=record_submission):
            first = agent.run_agent(task)
        self.assertEqual(first["stop_reason"], "max_turns")
        self.assertEqual(first["solved"], ["flag"])

        seen_histories = []

        def resume_reply(messages, *, attempt_guard=None, **_kwargs):
            self.assertTrue(attempt_guard())
            seen_histories.append([dict(message) for message in messages])
            if len(seen_histories) == 1:
                return '{"tool":"submit_flag","question_id":"key",' \
                    '"flag":"FLAG{second}"}', None
            return "DONE", None

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 4), \
                patch.object(agent, "llm", side_effect=resume_reply), \
                patch.object(agent, "submit_flag", side_effect=record_submission):
            resumed = agent.run_agent(task)

        self.assertEqual(resumed["stop_reason"], "done")
        self.assertEqual(resumed["answers"], {"flag": "FLAG{candidate}",
                                               "key": "FLAG{second}"})
        self.assertEqual(len(seen_histories), 1)
        self.assertTrue(any("FLAG{candidate}" in str(message.get("content", ""))
                            for message in seen_histories[0]))
        self.assertTrue(any("CORRECT" in str(message.get("content", ""))
                            for message in seen_histories[0]))
        self.assertEqual(submission_calls, [("FLAG{candidate}", "flag"),
                                            ("FLAG{second}", "key")])

    def test_core_runtime_blocks_provider_attempt_when_budget_checkpoint_fails(self):
        task = json.loads((self.root / "task.json").read_text())
        guard_results = []
        writes = []

        def fail_after_deadline_checkpoint(*_args, **_kwargs):
            writes.append(True)
            if len(writes) > 1:
                raise OSError("disk full")

        def denied_reply(*_args, attempt_guard=None, **_kwargs):
            guard_results.append(attempt_guard())
            return "", "attempt denied"

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 2), \
                patch.object(agent, "llm", side_effect=denied_reply), \
                patch.object(RuntimeState, "write", side_effect=fail_after_deadline_checkpoint):
            result = agent.run_agent(task)

        self.assertEqual(guard_results, [])
        self.assertEqual(result["stop_reason"], "runtime_journal_error")

    def test_core_entry_claims_workspace_before_loading_or_mutating_state(self):
        task = json.loads((self.root / "task.json").read_text())
        lease = agent.CTFWorkspaceLease.acquire(self.root / "runtime.sqlite3")
        self.assertIsNotNone(lease)
        try:
            with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                    patch.object(agent, "_run_agent") as run:
                result = agent.run_agent(task)
            run.assert_not_called()
            self.assertEqual(result["stop_reason"], "runtime_journal_busy")
            self.assertFalse((self.root / "runtime_state.json").exists())
        finally:
            lease.close()

    def test_v2_entry_is_refused_after_removal(self):
        task = json.loads((self.root / "task.json").read_text())
        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "v2"}), \
                patch.object(agent, "_run_agent_core") as core, \
                patch.object(agent, "llm",
                             side_effect=RuntimeError("model-called")) as llm:
            result = agent.run_agent(task)
        core.assert_not_called()
        llm.assert_not_called()
        self.assertEqual(result["stop_reason"], "runtime_v2_retired")
        self.assertNotEqual(result["runtime"], "v2")
        self.assertFalse((self.root / "runtime_state.json").exists())

    def test_core_resume_refuses_legacy_checkpoint_with_unknown_budget_usage(self):
        task = json.loads((self.root / "task.json").read_text())
        (self.root / "runtime_state.json").write_text(json.dumps({
            "challenge_id": str(task["challenge"]["id"]), "runtime": "v2",
            "turn": 2, "model_calls": 1, "stop_reason": "max_turns",
        }))

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 3), \
                patch.object(agent, "llm") as model:
            result = agent.run_agent(task)

        model.assert_not_called()
        self.assertEqual(result["stop_reason"], "budget_state_unknown")

    def test_core_resume_does_not_replace_an_unreadable_checkpoint(self):
        task = json.loads((self.root / "task.json").read_text())
        (self.root / "runtime_state.json").write_text("{broken json", encoding="utf-8")

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "llm") as model:
            result = agent.run_agent(task)

        model.assert_not_called()
        self.assertEqual(result["stop_reason"], "runtime_state_invalid")
        self.assertEqual((self.root / "runtime_state.json").read_text(encoding="utf-8"),
                         "{broken json")

    def test_core_resume_refuses_a_different_unfinished_challenge(self):
        task = json.loads((self.root / "task.json").read_text())
        RuntimeState(challenge_id="another-challenge", turn=1,
                     stop_reason="max_turns").write(self.root / "runtime_state.json")

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "llm") as model:
            result = agent.run_agent(task)

        model.assert_not_called()
        self.assertEqual(result["stop_reason"], "runtime_state_invalid")

    def test_core_resume_keeps_previously_accounted_tokens(self):
        task = json.loads((self.root / "task.json").read_text())
        task["max_model_tokens"] = 1000
        saved = RuntimeState(
            challenge_id=str(task["challenge"]["id"]), runtime="core",
            budget_accounting_version=1, accounted_model_tokens=100,
            budget_max_request_attempts=agent.LLM_RETRIES,
            budget_max_model_tokens=100, stop_reason="max_turns",
            run_timeout_seconds=1800,
            run_deadline_epoch=agent.time.time() + 1800,
        )
        saved.write(self.root / "runtime_state.json")

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 1), \
                patch.object(agent, "llm") as model:
            result = agent.run_agent(task)

        model.assert_not_called()
        self.assertEqual(result["stop_reason"], "runtime_journal_unknown")
        self.assertEqual(result["max_model_tokens"], 100)
        self.assertEqual(result["accounted_model_tokens"], 100)

    def test_core_resume_keeps_request_attempt_budget_and_saved_cap(self):
        task = json.loads((self.root / "task.json").read_text())
        saved = RuntimeState(
            challenge_id=str(task["challenge"]["id"]), runtime="core",
            budget_accounting_version=1, request_attempts=agent.LLM_RETRIES,
            budget_max_request_attempts=agent.LLM_RETRIES,
            stop_reason="max_turns",
            run_timeout_seconds=1800,
            run_deadline_epoch=agent.time.time() + 1800,
        )
        saved.write(self.root / "runtime_state.json")

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 5), \
                patch.object(agent, "llm") as model:
            result = agent.run_agent(task)

        model.assert_not_called()
        self.assertEqual(result["stop_reason"], "runtime_journal_unknown")
        self.assertEqual(result["max_request_attempts"], agent.LLM_RETRIES)

    def test_core_replanning_consumes_the_cumulative_model_call_limit(self):
        task = json.loads((self.root / "task.json").read_text())

        def admitted_empty_plan(_messages, *, attempt_guard=None, **_kwargs):
            self.assertTrue(attempt_guard())
            return "", None

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 1), \
                patch.object(agent, "should_replan", return_value=True), \
                patch.object(agent, "llm", side_effect=admitted_empty_plan) as model:
            result = agent.run_agent(task)

        self.assertEqual(model.call_count, 1)
        self.assertEqual(result["model_calls"], 1)
        self.assertEqual(result["request_attempts"], 1)

    def test_core_planner_stops_when_token_budget_cannot_fit_its_prompt(self):
        task = json.loads((self.root / "task.json").read_text(encoding="utf-8"))
        task["max_model_tokens"] = 1

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 1), \
                patch.object(agent, "should_replan", return_value=True), \
                patch.object(agent, "llm") as model:
            result = agent.run_agent(task)

        model.assert_not_called()
        self.assertEqual(result["stop_reason"], "model_token_budget_exceeded")
        self.assertEqual(result["request_attempts"], 0)

    def test_core_resume_uses_journaled_plan_without_replanning_again(self):
        task = json.loads((self.root / "task.json").read_text(encoding="utf-8"))
        with patch.dict(os.environ, {"CORTEX_AGENT_URL": "", "CORTEX_AGENT_TOKEN": ""}):
            metadata = agent._ctf_core_session_metadata(task)
        database = self.root / "runtime.sqlite3"
        session_id = CTFRunJournal._fresh_session_id(database, metadata)
        state = RuntimeState(
            challenge_id=str(task["challenge"]["id"]), runtime="core", turn=13,
            model_calls=1, budget_accounting_version=1, request_attempts=1,
            budget_max_request_attempts=100,
            runtime_journal_session_id=session_id,
            run_timeout_seconds=1800,
            run_deadline_epoch=agent.time.time() + 1800,
        )
        state.write(self.root / "runtime_state.json")
        store = SQLiteRuntimeStore(database)
        store.create_session(session_id, metadata, [{"role": "system", "content": "test"}])
        marker_message = agent.ctf_planner_message(session_id, 12, "resume the probe")
        store.append_messages(session_id, [marker_message], source="planner")
        store.close()

        replies = iter([
            '{"tool":"record_answer","question_id":"flag","answer":"draft"}',
            "DONE",
        ])

        def admitted_reply(_messages, *, attempt_guard=None, **_kwargs):
            self.assertTrue(attempt_guard())
            return next(replies), None

        with patch.object(agent, "run_ctf_planner",
                             side_effect=AssertionError("journaled plan was rerun")), \
                patch.object(agent, "llm", side_effect=admitted_reply):
            adapter = agent.build_ctf_run_adapter(
                task, state,
                [{"role": "system", "content": "test"}],
                agent.time.monotonic())
            agent.TaskDriver(adapter.journal.store, adapter).run()
            result = adapter.ctf_result()

        self.assertEqual(result["model_calls"], 2)
        self.assertEqual(state.model_calls, 3)
        self.assertEqual(state.last_replan_turn, 12)
        reopened = SQLiteRuntimeStore(database)
        try:
            messages = reopened.load_messages(session_id)
        finally:
            reopened.close()
        planner_messages = [message for message in messages
                            if "<!-- ctf-planner-session:" in
                            str(message.get("content") or "")]
        self.assertEqual(planner_messages, [marker_message])

    def test_core_runtime_parallelizes_complete_read_only_batch(self):
        task = json.loads((self.root / "task.json").read_text())
        seen = []
        script = iter([
            '[{"tool":"read_file","path":"attachments/flag.txt"},'
            '{"tool":"kb_search","query":"jwt"}]',
            '{"tool":"record_answer","question_id":"flag","answer":"draft"}',
            "DONE",
        ])

        def record_read(name, value):
            seen.append(name)
            return value

        def versioned_read(_path, include_version=False):
            self.assertTrue(include_version)
            return record_read("read_file", "body")

        def admitted_reply(*_args, attempt_guard=None, **_kwargs):
            # The provider callback owns the attempt reservation: the adapter
            # rejects a reply that never asked for a budget slot.
            self.assertIsNotNone(attempt_guard)
            self.assertTrue(attempt_guard())
            return next(script), None

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 3), \
                patch.object(agent, "llm", side_effect=admitted_reply), \
                patch.object(agent, "read_file", side_effect=versioned_read), \
                patch.object(agent._ctf_tools_knowledge, "kb_search_tool",
                             side_effect=lambda *_a, **_k: record_read("kb_search", "hit")):
            result = agent.run_agent(task)
        self.assertCountEqual(seen, ["read_file", "kb_search"])
        self.assertEqual(result["runtime"], "core")
        self.assertEqual(result["answers"], {"flag": "draft"})

    def test_ctf_browser_resources_are_scoped_to_each_run_and_closed_on_failure(self):
        sessions = []

        def use_browser(_action, *, browser_state=None, **_kwargs):
            self.assertIsInstance(browser_state, dict)
            browser, driver = Mock(), Mock()
            browser_state.update({"browser": browser, "pw": driver, "page": Mock()})
            sessions.append((browser_state, browser, driver))
            return "page text"

        def run_once(_task, *, browser_state, **_kwargs):
            agent.browser("text", browser_state=browser_state)
            return {"stop_reason": "done"}

        def fail_after_browser(_task, *, browser_state, **_kwargs):
            agent.browser("text", browser_state=browser_state)
            raise RuntimeError("run failed")

        with patch.object(agent, "browser", side_effect=use_browser), \
                patch.object(agent, "_run_agent", side_effect=run_once):
            first = agent.run_agent({})
            second = agent.run_agent({})
        self.assertEqual(first["stop_reason"], "done")
        self.assertEqual(second["stop_reason"], "done")

        with patch.object(agent, "browser", side_effect=use_browser), \
                patch.object(agent, "_run_agent", side_effect=fail_after_browser):
            with self.assertRaisesRegex(RuntimeError, "run failed"):
                agent.run_agent({})

        self.assertEqual(len(sessions), 3)
        self.assertIsNot(sessions[0][0], sessions[1][0])
        self.assertIsNot(sessions[1][0], sessions[2][0])
        for _state, browser, driver in sessions:
            browser.close.assert_called_once()
            driver.stop.assert_called_once()

    def test_core_runtime_rejects_mixed_batch_before_any_tool_runs(self):
        task = json.loads((self.root / "task.json").read_text())
        submit = []
        script = iter([
            '[{"tool":"read_file","path":"attachments/flag.txt"},'
            '{"tool":"submit_flag","flag":"FLAG{never_submit}"}]',
            "DONE",
        ])

        def admitted_reply(*_args, attempt_guard=None, **_kwargs):
            self.assertTrue(attempt_guard())
            return next(script), None

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 2), \
                patch.object(agent, "llm", side_effect=admitted_reply), \
                patch.object(agent, "read_file", return_value="body"), \
                patch.object(agent, "submit_flag", side_effect=lambda *_a: submit.append(True)):
            result = agent.run_agent(task)
        self.assertEqual(submit, [])
        self.assertEqual(result["runtime"], "core")

    def test_core_runtime_stops_after_a_timed_out_shell_with_unknown_effect(self):
        task = json.loads((self.root / "task.json").read_text())
        replies = iter([
            '{"tool":"bash","command":"touch result.txt","timeout":1}',
            '{"tool":"read_file","path":"result.txt"}',
        ])

        def admitted_reply(*_args, attempt_guard=None, **_kwargs):
            self.assertTrue(attempt_guard())
            return next(replies), None

        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 3), \
                patch.object(agent, "llm", side_effect=admitted_reply) as llm, \
                patch.object(agent, "run_bash", return_value="[TIMEOUT 1s]"):
            result = agent.run_agent(task)
        self.assertEqual(result["stop_reason"], "needs_reconciliation")
        self.assertEqual(result["model_calls"], 1)
        self.assertEqual(llm.call_count, 1)

    def test_core_runtime_propagates_cancellation_to_shell_and_records_the_outcome(self):
        task = json.loads((self.root / "task.json").read_text())
        cancel_event = threading.Event()
        replies = iter(['{"tool":"bash","command":"touch result.txt","timeout":10}',
                        "DONE"])

        def admitted_reply(*_args, attempt_guard=None, **_kwargs):
            self.assertTrue(attempt_guard())
            return next(replies), None

        def cancel_shell(_command, _timeout=60, *, cancel_event=None):
            # A6 起 shell 拿到的是 scoped 取消句柄；验证它观察全局且 set 能向上汇到全局。
            self.assertFalse(cancel_event.is_set())
            cancel_event.set()
            self.assertTrue(expected_event.is_set())
            return "[CANCELLED]\npartial command output"

        expected_event = cancel_event
        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "MAX_TURNS", 3), \
                patch.object(agent, "llm", side_effect=admitted_reply) as llm, \
                patch.object(agent, "run_bash", side_effect=cancel_shell):
            result = agent.run_agent(task, cancel_event=cancel_event)

        self.assertTrue(cancel_event.is_set())
        # Cancellation outranks the reconciliation terminal in the decision
        # table, so the run stops as cancelled. The unknown side effect is
        # still recorded durably, so it can be reconciled by hand.
        self.assertEqual(result["stop_reason"], "cancelled")
        state = json.loads((self.root / "runtime_state.json").read_text())
        pending = state["pending_reconciliation"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["tool_name"], "bash")
        self.assertIn("[CANCELLED]", pending[0]["output"])
        self.assertEqual(result["model_calls"], 1)
        self.assertEqual(llm.call_count, 1)

    def test_core_runtime_stops_before_model_when_already_cancelled(self):
        task = json.loads((self.root / "task.json").read_text())
        cancel_event = threading.Event()
        cancel_event.set()
        with patch.dict(os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.object(agent, "llm") as llm:
            result = agent.run_agent(task, cancel_event=cancel_event)

        self.assertEqual(result["stop_reason"], "cancelled")
        self.assertEqual(result["model_calls"], 0)
        llm.assert_not_called()

    def test_shell_cancel_terminates_the_command_process_tree(self):
        cancel_event = threading.Event()
        timer = threading.Timer(0.15, cancel_event.set)
        timer.start()
        try:
            command = f'"{sys.executable}" -c "import time; time.sleep(20)"'
            output = agent.run_bash(command, timeout=5, cancel_event=cancel_event)
        finally:
            timer.cancel()
            timer.join(timeout=1)
        self.assertIn("[CANCELLED]", output)


if __name__ == "__main__":
    unittest.main()
