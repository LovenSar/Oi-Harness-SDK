"""CTF 运行级 adapter 测试：一次 TaskDriver 驱动整个多轮。

用 mock LLM（不耗真模型），验证 driver 拥有长生命周期 task，
中间轮提交 running、终轮提交最终状态，planner 走旁路轮。
"""
from __future__ import annotations

import json
import os
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from oi_core.contracts import ToolCall
from adapters.ctf.ctf_run_adapter import CTFRunAdapter, pending_flag_reminder
from oi_core.task_driver import TaskDriver
from oi_core.storage import SQLiteRuntimeStore
from test_champion_agent import agent, setup_env


class SubmitPreflightClassificationTests(unittest.TestCase):
    def test_refused_submit_is_failed_with_known_no_side_effect(self):
        adapter = CTFRunAdapter.__new__(CTFRunAdapter)
        adapter.services = SimpleNamespace(redact=lambda value: value,
                                           spill_output=None)
        adapter.tool_specs = agent.TOOL_SPECS
        adapter.active_turn = {"number": 1}
        adapter.turn_artifacts = {}
        call = ToolCall("submit-1", "submit_flag", {"question_id": "flag"})

        result = adapter._classify(
            call, "Error: [not started] Worker submission is disabled.")

        self.assertEqual(result.status, "failed")
        self.assertFalse(result.side_effect_unknown)

    def test_router_managed_submit_flag_is_refused_without_platform_call(self):
        with patch.dict(os.environ, {"CTF_ROUTER_MANAGED_SUBMISSION": "1"}):
            with patch.object(agent, "read_task", return_value={}), \
                    patch.object(agent, "answer_shape_error", return_value=""):
                output = agent.submit_flag("FLAG{candidate}", "flag")

        self.assertTrue(output.startswith("Error: [not started]"))
        self.assertIn("Router-managed Worker cannot submit", output)
        self.assertIn("record_answer", output)
        adapter = CTFRunAdapter.__new__(CTFRunAdapter)
        adapter.services = SimpleNamespace(redact=lambda value: value,
                                           spill_output=None)
        adapter.tool_specs = agent.TOOL_SPECS
        adapter.active_turn = {"number": 1}
        adapter.turn_artifacts = {}
        result = adapter._classify(
            ToolCall("submit-router-managed", "submit_flag",
                     {"question_id": "flag"}), output)
        self.assertEqual(result.status, "failed")
        self.assertFalse(result.side_effect_unknown)


class MCPFailureClassificationTests(unittest.TestCase):
    """A rejected MCP call is a known failure, not an uncertain side effect."""

    def _classify(self, text):
        adapter = CTFRunAdapter.__new__(CTFRunAdapter)
        adapter.services = SimpleNamespace(
            redact=lambda value: value, spill_output=None)
        adapter.tool_specs = agent.TOOL_SPECS
        adapter.active_turn = {"number": 1}
        adapter.turn_artifacts = {}
        call = ToolCall("call-1", "mcp", {"name": "get_instance", "arguments": {}})
        return adapter._classify(call, text)

    def test_rejected_tool_call_keeps_the_run_moving(self):
        for text in (
            "Error: MCP tool failed: Error calling tool 'get_instance': instance_not_found",
            "Error: MCP call failed: Error calling tool 'get_instance': instance_not_found",
            "Error: MCP tool failed: unknown tool: get_instances",
        ):
            with self.subTest(text=text):
                result = self._classify(text)
                self.assertEqual(result.status, "failed")
                self.assertFalse(result.side_effect_unknown)

    def test_transport_failure_still_needs_reconciliation(self):
        result = self._classify("Error: MCP call failed: MCP session invalidated: timed out")
        self.assertTrue(result.side_effect_unknown)


class RecordAnswerPublishTests(unittest.TestCase):
    def test_text_answer_is_published_to_the_router(self):
        captured = {}

        def publish_candidate(question_id, answer, evidence="",
                              allow_text=False):
            captured.update(question_id=question_id, answer=answer,
                            allow_text=allow_text)
            return True

        adapter = CTFRunAdapter.__new__(CTFRunAdapter)
        adapter.services = SimpleNamespace(
            redact=lambda value: value,
            submission_text=lambda call: call.get("answer", ""),
            publish_candidate=publish_candidate,
            worker_mode=None)
        adapter.tool_specs = agent.TOOL_SPECS
        adapter.task = {"questions": [{"id": "gate_field"}]}
        adapter.work_dir = None
        adapter.browser_state = {}
        adapter.deadline = None

        output = adapter._run_record_answer(None, {
            "tool": "record_answer", "question_id": "gate_field",
            "answer": "requires"})

        self.assertIn("Recorded answer", output)
        self.assertEqual(captured, {"question_id": "gate_field",
                                    "answer": "requires",
                                    "allow_text": True})


class ReadOnlyTimeoutClassificationTests(unittest.TestCase):
    """A slow grep is not an uncertain write side effect."""

    def _classify(self, name, arguments, text):
        adapter = CTFRunAdapter.__new__(CTFRunAdapter)
        adapter.services = SimpleNamespace(
            redact=lambda value: value, spill_output=None)
        adapter.tool_specs = agent.TOOL_SPECS
        adapter.active_turn = {"number": 1}
        adapter.turn_artifacts = {}
        return adapter._classify(ToolCall("call-1", name, arguments), text)

    def test_read_only_search_timeout_keeps_the_run_moving(self):
        result = self._classify(
            "bash", {"command": "grep -rl flag /e/WorkSpace"},
            "[TIMEOUT 60s]")
        self.assertEqual(result.status, "failed")
        self.assertFalse(result.side_effect_unknown)

    def test_read_only_batch_timeout_keeps_the_run_moving(self):
        result = self._classify(
            "bash_batch",
            {"commands": [{"command": "ls -la"}, {"command": "cat notes.md"}]},
            "[TIMEOUT 60s]")
        self.assertFalse(result.side_effect_unknown)

    def test_mutating_timeout_still_needs_reconciliation(self):
        for name, arguments in (
            ("bash", {"command": "rm -rf /tmp/x"}),
            ("bash", {"command": "grep flag /e/WorkSpace > out"}),
            ("bash", {"command": "sed -i s/a/b/ notes.md"}),
            ("bash_batch", {"commands": [{"command": "ls"}, {"command": "rm -f x"}]}),
        ):
            with self.subTest(arguments=arguments):
                result = self._classify(name, arguments, "[TIMEOUT 60s]")
                self.assertTrue(result.side_effect_unknown)


class SendMessageClassificationTests(unittest.TestCase):
    """A rejected message never reached the mailbox, so it has no side effect."""

    def _classify(self, text):
        adapter = CTFRunAdapter.__new__(CTFRunAdapter)
        adapter.services = SimpleNamespace(
            redact=lambda value: value, spill_output=None)
        adapter.tool_specs = agent.TOOL_SPECS
        adapter.active_turn = {"number": 1}
        adapter.turn_artifacts = {}
        call = ToolCall("call-1", "send_message", {"to": "router", "text": "hi"})
        return adapter._classify(call, text)

    def test_rejected_message_keeps_the_run_moving(self):
        for text in (
            "Error: no agent mailbox is configured for this run",
            "Error: this run reached its send_message limit",
            "Error: message text exceeds 800 characters.",
        ):
            with self.subTest(text=text):
                result = self._classify(text)
                self.assertEqual(result.status, "failed")
                self.assertFalse(result.side_effect_unknown)


class BashStartFailureClassificationTests(unittest.TestCase):
    """A bash process that never started has no side effect to reconcile."""

    def _classify(self, text):
        adapter = CTFRunAdapter.__new__(CTFRunAdapter)
        adapter.services = SimpleNamespace(
            redact=lambda value: value, spill_output=None)
        adapter.tool_specs = agent.TOOL_SPECS
        adapter.active_turn = {"number": 1}
        adapter.turn_artifacts = {}
        call = ToolCall("call-1", "bash", {"command": "echo hi"})
        return adapter._classify(call, text)

    def test_start_failure_keeps_the_run_moving(self):
        result = self._classify("Error: [not started] [WinError 5] Access is denied.")
        self.assertEqual(result.status, "not_started")
        self.assertFalse(result.side_effect_unknown)

    def test_failure_after_start_still_needs_reconciliation(self):
        result = self._classify("Error: connection reset by peer")
        self.assertEqual(result.status, "failed")
        self.assertTrue(result.side_effect_unknown)


class PendingFlagReminderTests(unittest.TestCase):
    def test_newest_observed_flag_is_reported_with_the_unanswered_question(self):
        messages = [
            {"role": "user", "content": "Result: FLAG{oldvalue}"},
            {"role": "assistant", "content": "still looking"},
            {"role": "user", "content": "Result: FLAG{cad5f52c4863291f}"},
        ]

        reminder = pending_flag_reminder(
            messages, [{"id": "flag"}], [], set())

        self.assertIn("FLAG{cad5f52c4863291f}", reminder)
        self.assertIn("question_id='flag'", reminder)
        self.assertIn("record_answer", reminder)
        self.assertNotIn("submit_flag", reminder)

    def test_router_managed_worker_reminder_routes_candidate_to_router(self):
        messages = [{"role": "user", "content": "Result: FLAG{candidate}"}]
        reminder = pending_flag_reminder(
            messages, [{"id": "flag"}], [], set(),
            router_managed_worker=True)
        self.assertIn("Router submits candidates", reminder)
        self.assertIn("Do not use bash/curl", reminder)
        self.assertIn("record_answer", reminder)
        self.assertIn("platform acceptance", reminder)
        self.assertNotIn("submit_flag", reminder)

    def test_solved_question_or_submitted_value_does_not_remind(self):
        messages = [{"role": "user", "content": "Result: FLAG{cad5f52c}"}]

        self.assertIsNone(pending_flag_reminder(
            messages, [{"id": "flag"}], ["flag"], set()))
        self.assertIsNone(pending_flag_reminder(
            messages, [{"id": "flag"}], [], {"FLAG{cad5f52c}"}))

    def test_search_patterns_are_not_reported(self):
        messages = [{"role": "user", "content": "grep -oE 'FLAG{[^}]+}'"}]

        self.assertIsNone(pending_flag_reminder(
            messages, [{"id": "flag"}], [], set()))


class BrowserFailureClassificationTests(unittest.TestCase):
    """A failed local navigation did not reach the target, so the run can continue."""

    def _classify(self, action, text):
        adapter = CTFRunAdapter.__new__(CTFRunAdapter)
        adapter.services = SimpleNamespace(
            redact=lambda value: value, spill_output=None)
        adapter.tool_specs = agent.TOOL_SPECS
        adapter.active_turn = {"number": 1}
        adapter.turn_artifacts = {}
        call = ToolCall("call-1", "browser", {"action": action, "url": "file:///flag"})
        return adapter._classify(call, text)

    def test_failed_navigation_keeps_the_run_moving(self):
        result = self._classify(
            "navigate",
            'Browser error: Page.goto: net::ERR_FILE_NOT_FOUND at file:///flag')
        self.assertEqual(result.status, "failed")
        self.assertFalse(result.side_effect_unknown)

    def test_failed_click_still_needs_reconciliation(self):
        result = self._classify(
            "click", "Browser error: Page.click: Target page, context or browser has closed")
        self.assertTrue(result.side_effect_unknown)


class CTFRunAdapterTests(unittest.TestCase):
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

    def _core_env(self):
        return patch.dict(os.environ, {
            "CHAMPION_RUNTIME": "core",
            "CORTEX_AGENT_URL": "", "CORTEX_AGENT_TOKEN": "",
        }, clear=False)

    def test_champion_llm_wrappers_forward_reasoning_override(self):
        received = []

        class FakeModelClient:
            def complete(self, messages, **kwargs):
                return kwargs["once_fn"](
                    messages, kwargs.get("max_tokens") or 1,
                    kwargs.get("timeout") or 1,
                    reasoning_effort=kwargs.get("reasoning_effort"))

            def once(self, _messages, _max_tokens, _timeout, *,
                     reasoning_effort=None):
                received.append(reasoning_effort)
                return "answer", None

        client = FakeModelClient()
        with patch.object(agent, "_default_model_client", return_value=client):
            self.assertEqual(agent.llm([], reasoning_effort=""), ("answer", None))
        with patch.object(agent, "_fallback_model_client", return_value=client):
            self.assertEqual(
                agent.llm_fallback([], reasoning_effort=""), ("answer", None))

        self.assertEqual(received, ["", ""])

    def test_planner_uses_independent_budget_and_omits_worker_reasoning_effort(self):
        planner_limits = []
        llm_requests = []

        def mock_llm(_messages, *, attempt_guard=None, cancel_event=None,
                     deadline=None, max_tokens=None, timeout=None,
                     reasoning_effort=None):
            llm_requests.append({
                "max_tokens": max_tokens,
                "reasoning_effort": reasoning_effort,
            })
            return "a short plan", None

        def run_planner(**kwargs):
            planner_limits.append(kwargs["max_output_tokens"])
            kwargs["complete"]([], max_tokens=kwargs["max_output_tokens"])
            return SimpleNamespace(
                status="completed", request_attempts=1, usage_complete=True,
                input_tokens=5, output_tokens=4, turns=1, plan="a short plan")

        adapter = CTFRunAdapter.__new__(CTFRunAdapter)
        adapter.services = SimpleNamespace(
            estimate_tokens=lambda _messages, _output: 0,
            llm=mock_llm,
            run_planner=run_planner,
            begin_model_usage=lambda: None,
            usage_snapshot=lambda: {},
            end_model_usage=lambda: None,
            log=lambda _message: None,
            planner_message=lambda _session, _turn, plan: {
                "role": "assistant", "content": plan},
        )
        adapter.messages = [{"role": "user", "content": "solve"}]
        adapter.request_budget = SimpleNamespace(
            max_tokens=None, tokens_remaining=None)
        adapter.limits = SimpleNamespace(llm_max_tokens=128_000)
        adapter.session_id = "planner-test-session"
        adapter.journal = SimpleNamespace(store=object())
        adapter.journal_metadata = {}
        adapter.context_tokens = 128_000
        adapter.cancel_event = threading.Event()
        adapter.deadline = None
        adapter.work_dir = self.root
        adapter.request_attempts = 0
        adapter.input_usage_complete = True
        adapter.input_tokens = 0
        adapter.output_usage_complete = True
        adapter.output_tokens = 0
        adapter.model_calls = 0
        adapter.base_model_calls = 0
        adapter.state = SimpleNamespace(
            model_calls=0, last_replan_turn=-1, replan_count=0,
            note_observation=lambda _text: None)
        adapter.checkpointed_budget = SimpleNamespace(
            checkpoint=lambda: True, error=False)
        adapter.limit = 0
        adapter._advance = lambda: None

        adapter._planner_side_path(1)

        self.assertEqual(planner_limits, [4096])
        self.assertGreater(planner_limits[0], 1400)
        self.assertEqual(llm_requests, [{
            "max_tokens": 4096,
            "reasoning_effort": "",
        }])

    def test_driver_runs_whole_ctf_run_to_completed(self):
        script = iter([
            '{"tool": "bash", "command": "cat attachments/flag.txt", "timeout": 10}'
            "\n[TRIAL] authentication-jwt assigned=uct reward=0.5",
            '{"tool": "submit_flag", "flag": "FLAG{uct_wins_2026}", "question_id": "flag"}',
            "DONE",
        ])

        def mock_llm(messages, max_tokens=None, timeout=None, cancel_event=None,
                     attempt_guard=None, **kwargs):
            self.assertTrue(attempt_guard())
            return next(script), None

        with self._core_env(), \
                patch.object(agent, "MAX_TURNS", 3), \
                patch.object(agent, "llm", mock_llm), \
                patch.object(agent, "submit_flag",
                             return_value="✅ CORRECT — {\"correct\": true}"), \
                patch.object(agent, "run_bash",
                             return_value="FLAG{uct_wins_2026}\n"):
            task = agent.read_task()
            seed = agent.load_seed()
            bb = agent.load_bb()
            state = agent.RuntimeState(
                challenge_id=str(task["challenge"]["id"]))
            state.plan = agent.initial_plan(task)
            messages = [{"role": "system",
                         "content": agent.build_system_prompt(task, seed, bb)}]
            started = agent.time.monotonic()
            adapter = agent.build_ctf_run_adapter(
                task, state, messages, started, cancel_event=threading.Event())
            outcome = TaskDriver(adapter.journal.store, adapter).run()
            result = adapter.ctf_result()

        self.assertEqual(outcome["status"], "completed")
        self.assertEqual(result["stop_reason"], "done")
        self.assertEqual(result["solved"], ["flag"])
        self.assertTrue(result["fully_solved"])
        self.assertEqual(result["model_calls"], 2)

        store = SQLiteRuntimeStore(self.root / "runtime.sqlite3")
        try:
            task_record = store.task_by_request(
                adapter.session_id, adapter.request_id)
            self.assertEqual(task_record["status"], "completed")
            self.assertEqual(task_record["generation"], 1)
            self.assertEqual(len(store.list_task_runs(task_record["task_id"])), 2)
        finally:
            store.close()

    def test_existing_nonterminal_task_resumes_and_stale_status_is_kept(self):
        with self._core_env():
            task = agent.read_task()
            seed = agent.load_seed()
            bb = agent.load_bb()
            state = agent.RuntimeState(challenge_id=str(task["challenge"]["id"]))
            state.plan = agent.initial_plan(task)
            adapter = agent.build_ctf_run_adapter(
                task, state, [{"role": "system", "content": "test"}],
                agent.time.monotonic(), cancel_event=threading.Event())
            adapter.journal.store.create_task(
                adapter.session_id, adapter.task_id, adapter.request_id,
                adapter.task_budget(), status="running")
            seen = {}

            class RecordingDriver:
                def __init__(self, store, wrapped):
                    self.store = store
                    self.wrapped = wrapped

                def run(self, *, resume=False):
                    seen["resume"] = resume
                    return {"status": "needs_reconciliation",
                            "reason": "stale_generation"}

            with patch.object(agent, "TaskDriver", RecordingDriver):
                result = agent._drive_ctf_task(adapter)

        self.assertTrue(seen["resume"])
        self.assertEqual(result["stop_reason"], "needs_reconciliation")


if __name__ == "__main__":
    unittest.main()


class TrialPolicyTests(unittest.TestCase):
    def _adapter(self, techniques):
        import re
        from adapters.ctf import ctf_strategy
        from oi_core.state import RuntimeState

        adapter = CTFRunAdapter.__new__(CTFRunAdapter)
        adapter.bb = {"hints": []}
        adapter.techniques = techniques
        adapter.current_tech = None
        adapter.current_assigned = None
        adapter._turn_index = 1
        adapter.commands_tried = []
        adapter.answers = {}
        adapter.solved = []
        adapter.tool_calls_made = 0
        adapter.state = RuntimeState()
        adapter.turn_artifacts = {}
        adapter.active_run_id = {"value": "run-1"}
        adapter.blackboard = SimpleNamespace(
            data=adapter.bb, save=lambda: None,
            as_dict=lambda: adapter.bb)
        adapter.messages = []
        adapter.model_calls = 1
        adapter._conn_fail_streak = 0
        adapter._liveness_warned = False
        adapter._stagnant_streak = 0
        adapter._no_action_streak = 0
        adapter.services = SimpleNamespace(
            harvest=lambda _bb, _out: None,
            log=lambda _message: None,
            redact=lambda text: text,
            worker_mode=None,
            trial_re=re.compile(r"\[TRIAL\]\s+(\w+)"),
            signal=lambda _before, _output, _tool: 0.5,
            pick_technique=ctf_strategy.pick_technique,
            record_trial=lambda bb, pattern, assigned, reward, worked="":
                ctf_strategy.record_trial(bb, pattern, assigned, reward, worked),
        )
        return adapter, SimpleNamespace

    def test_uct_policy_records_a_trial_when_techniques_are_enabled(self):
        adapter, namespace = self._adapter([{"pattern": "sqli", "confidence": 0.9}])
        call = namespace(name="bash", arguments={"command": "sqlmap"}, id="call-1")
        result = namespace(output="injectable", status="ok",
                           side_effect_unknown=False)
        adapter._process_results([call], [result], "plain answer")
        self.assertEqual(adapter.bb["trials"]["sqli"]["n"], 1)
        self.assertEqual(adapter.bb["trials"]["sqli"]["reward"], 0.5)

    def test_disabled_policy_does_not_invent_a_trial(self):
        adapter, namespace = self._adapter([])
        call = namespace(name="bash", arguments={"command": "id"}, id="call-2")
        result = namespace(output="uid=0", status="ok",
                           side_effect_unknown=False)
        adapter._process_results([call], [result], "plain answer")
        self.assertEqual(adapter.bb.get("trials", {}), {})

    def test_positive_signal_marks_state_progress(self):
        adapter, namespace = self._adapter([])
        adapter.state.turn = 3
        adapter.state.plan = agent.initial_plan(
            {"challenge": {"name": "Demo", "tags": ["jwt"]}})
        call = namespace(name="bash", arguments={"command": "id"}, id="call-p")
        result = namespace(output="200 OK injectable", status="ok",
                           side_effect_unknown=False)
        adapter._process_results([call], [result], "plain answer")
        self.assertEqual(adapter.state.last_progress_turn, 3)
        self.assertEqual(adapter.state.plan[0].status, "done")

    def test_zero_signal_does_not_advance_progress(self):
        adapter, namespace = self._adapter([])
        adapter.services.signal = lambda _before, _output, _tool: 0.0
        adapter.state.turn = 3
        adapter.state.plan = agent.initial_plan(
            {"challenge": {"name": "Demo", "tags": ["jwt"]}})
        before = adapter.state.last_progress_turn
        call = namespace(name="bash", arguments={"command": "id"}, id="call-q")
        result = namespace(output="hello", status="ok",
                           side_effect_unknown=False)
        adapter._process_results([call], [result], "plain answer")
        self.assertEqual(adapter.state.last_progress_turn, before)
        self.assertNotEqual(adapter.state.plan[0].status, "done")

    def test_spilled_output_does_not_reset_command_stall_score(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from oi_core.resources.spill import spill_output

        adapter, namespace = self._adapter([])
        adapter.services.signal = lambda _before, _output, _tool: 0.0
        adapter.services.spill_output = spill_output
        adapter.tool_specs = {}
        adapter.active_turn = {"number": 1}
        states = []
        adapter._apply_command_state = states.append
        baseline = ToolCall("before-spill", "bash", {"command": "pwd"})
        result = namespace(output="first output", status="ok",
                           side_effect_unknown=False)
        adapter._process_results([baseline], [result], "")

        with TemporaryDirectory() as temporary:
            adapter.work_dir = Path(temporary)
            call = ToolCall("with-spill", "bash", {"command": "ls"})
            output = "plain output " * 1_000
            spilled = adapter._classify(call, output)
            path = adapter.turn_artifacts[call.id]
            self.assertEqual(Path(path).read_text(encoding="utf-8"), output)

            adapter._process_results([call], [spilled], "")

            self.assertNotIn(call.id, adapter.turn_artifacts)
            self.assertIn(f"artifact: {path}", adapter.state.observations)
        self.assertEqual(states[-1]["progress_kind"], "none")
        self.assertGreater(states[-1]["stall_score"], states[0]["stall_score"])
        self.assertGreater(states[0]["stall_score"], 0)

    def test_bash_batch_does_not_call_signal_or_reset_command_stall_score(self):
        adapter, namespace = self._adapter([])
        adapter.services.signal = lambda _before, _output, _tool: 0.0
        states = []
        adapter._apply_command_state = states.append
        baseline = ToolCall("before-batch", "bash", {"command": "pwd"})
        result = namespace(output="first output", status="ok",
                           side_effect_unknown=False)
        adapter._process_results([baseline], [result], "")

        batch = ToolCall("batch", "bash_batch", {"commands": [{"command": "ls"}]})
        batch_result = namespace(output="new batch output", status="ok",
                                 side_effect_unknown=False)
        with patch.object(adapter.services, "signal", return_value=1.0) as signal:
            adapter._process_results([batch], [batch_result], "")

        signal.assert_not_called()
        self.assertEqual(states[-1]["progress_kind"], "none")
        self.assertGreater(states[-1]["stall_score"], states[0]["stall_score"])
        self.assertGreater(states[0]["stall_score"], 0)

    def test_command_callback_bypasses_worker_update_throttle(self):
        import tempfile
        from pathlib import Path
        from oi_core.orchestration import MailboxStore

        with tempfile.TemporaryDirectory() as temporary:
            adapter, namespace = self._adapter([])
            adapter.services.signal = lambda _before, _output, _tool: 0.0
            adapter.work_dir = Path(temporary)
            db = Path(temporary) / "mailbox.sqlite3"
            adapter._mailbox = (str(db), "C1")
            adapter._update_interval = 45.0
            adapter._last_update_at = 10**20
            generation = "a" * 32
            with patch.dict(os.environ, {"CTF_WORKER_ID": "worker-1",
                                         "CTF_WORKER_GENERATION": generation}):
                for index in range(3):
                    call = namespace(
                        name="bash",
                        arguments={"command": "printf COMMAND_SECRET_MARKER"},
                        id=f"call-{index}")
                    result = namespace(
                        output="empty OUTPUT_SECRET_MARKER", status="ok",
                        side_effect_unknown=False)
                    adapter._process_results([call], [result], "")

            reviews = [
                item for item in adapter.messages
                if item["content"].startswith("[COMMAND STAGNATION REVIEW]")]
            self.assertEqual(len(reviews), 1)
            # 普通更新仍受节流限制，命令状态回调应立即写入。
            adapter._post_update("normal update", "running")
            store = MailboxStore(db)
            try:
                messages = store.poll("router")["messages"]
            finally:
                store.close()
            self.assertEqual([item["kind"] for item in messages],
                             ["command_state"])
            payload = messages[0]["payload"]
            self.assertEqual(payload["worker_generation"], generation)
            self.assertEqual(payload["command_state"]["action"], "handoff")
            serialized = json.dumps(payload, sort_keys=True)
            self.assertNotIn("COMMAND_SECRET_MARKER", serialized)
            self.assertNotIn("OUTPUT_SECRET_MARKER", serialized)

    def test_local_command_review_and_handoff_are_written_to_runtime_events(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as temporary:
            adapter, namespace = self._adapter([])
            adapter.services.signal = lambda _before, _output, _tool: 0.0
            adapter.work_dir = Path(temporary)
            adapter._mailbox = None
            for index in range(3):
                call = namespace(
                    name="bash", arguments={"command": "printf private"},
                    id=f"local-{index}")
                result = namespace(output="empty", status="ok",
                                   side_effect_unknown=False)
                adapter._process_results([call], [result], "")

            events = [
                json.loads(line) for line in
                (Path(temporary) / "runtime_events.jsonl").read_text(
                    encoding="utf-8").splitlines()
            ]
        states = [event["command_state"] for event in events]
        self.assertEqual([state["action"] for state in states],
                         ["review", "handoff"])
        self.assertNotIn("private", json.dumps(events))


class LocalEventStreamTests(unittest.TestCase):
    def test_local_directive_reaches_the_next_turn_and_is_consumed(self):
        import tempfile
        from pathlib import Path

        adapter = CTFRunAdapter.__new__(CTFRunAdapter)
        adapter._mailbox = None
        adapter.messages = []
        adapter.state = None
        with tempfile.TemporaryDirectory() as temporary:
            work_dir = Path(temporary)
            (work_dir / "directives.txt").write_text(
                "do not touch the production host\n", encoding="utf-8")
            adapter.work_dir = work_dir
            adapter.services = SimpleNamespace(log=lambda _message: None)
            adapter._inject_directives()
            self.assertIn("do not touch the production host",
                          adapter.messages[0]["content"])
            adapter._inject_directives()
            self.assertEqual(len(adapter.messages), 1)

    def test_local_update_is_written_to_the_event_stream(self):
        import json
        import tempfile
        from pathlib import Path

        adapter = CTFRunAdapter.__new__(CTFRunAdapter)
        adapter._mailbox = None
        adapter._last_update_at = 0.0
        adapter._update_interval = 0.0
        adapter.turns_used = 4
        adapter.tool_calls_made = 3
        with tempfile.TemporaryDirectory() as temporary:
            work_dir = Path(temporary)
            adapter.work_dir = work_dir
            adapter.services = SimpleNamespace(log=lambda _message: None)
            adapter._post_update("done", "completed", ())
            lines = (work_dir / "runtime_events.jsonl").read_text(
                encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        event = json.loads(lines[0])
        self.assertEqual(event["turn"], 4)
        self.assertEqual(event["status"], "completed")


class StagnationCheckpointTests(unittest.TestCase):
    def _adapter(self, tmp_path):
        import time
        adapter = CTFRunAdapter.__new__(CTFRunAdapter)
        adapter.messages = []
        adapter.state = None
        adapter.bb = {"findings": [], "credentials": [], "hints": [],
                      "failed_paths": []}
        adapter.model_calls = 1
        adapter._conn_fail_streak = 0
        adapter._liveness_warned = False
        adapter._stagnant_streak = 0
        adapter._no_action_streak = 0
        adapter.blackboard = SimpleNamespace(
            data=adapter.bb, save=lambda: None, as_dict=lambda: adapter.bb)
        adapter.answers = {}
        adapter.solved = []
        adapter.commands_tried = []
        adapter.work_dir = tmp_path
        adapter.started = time.monotonic() - 601
        adapter._checkpoint_seconds = 600
        adapter._checkpoint_interval = 300
        adapter._next_checkpoint = 600
        adapter._checkpoint_count = 0
        adapter._checkpoint_signature = adapter._progress_signature()
        return adapter

    def test_checkpoint_classifies_stagnation_and_advances(self, tmp_path=None):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as temporary:
            adapter = self._adapter(Path(temporary))
            adapter._inject_stagnation_checkpoint()
            self.assertEqual(len(adapter.messages), 1)
            self.assertIn("STAGNANT", adapter.messages[0]["content"])
            self.assertEqual(adapter._next_checkpoint, 900)

            adapter._inject_stagnation_checkpoint()
            self.assertEqual(len(adapter.messages), 1)

    def test_checkpoint_reports_progress_when_evidence_changes(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as temporary:
            adapter = self._adapter(Path(temporary))
            adapter.bb["findings"].append({"value": "new"})
            adapter._inject_stagnation_checkpoint()
            self.assertIn("PROGRESS", adapter.messages[0]["content"])


class LocalRecordAnswerTests(unittest.TestCase):
    """record_answer shares adjudication, answers and solved with submit_flag."""

    def _adapter(self, workdir, *, worker=False, expected=True):
        import tempfile  # noqa: F401  (kept local for fixture symmetry)
        from unittest.mock import Mock

        adapter = CTFRunAdapter.__new__(CTFRunAdapter)
        captured = {}

        def publish_candidate(question_id, answer, evidence="",
                              allow_text=False):
            captured["published"] = (question_id, answer)
            return True

        adapter.bb = {"hints": [], "findings": [], "credentials": [],
                      "failed_paths": []}
        adapter.blackboard = SimpleNamespace(
            data=adapter.bb,
            save=lambda: captured.__setitem__("saved", adapter.bb),
            as_dict=lambda: adapter.bb)
        adapter.messages = []
        adapter.model_calls = 1
        adapter._conn_fail_streak = 0
        adapter._liveness_warned = False
        adapter._stagnant_streak = 0
        adapter._no_action_streak = 0
        adapter.services = SimpleNamespace(
            redact=lambda value: value,
            submission_text=lambda call: call.get("answer", ""),
            log=lambda _message: None,
            publish_candidate=publish_candidate,
            worker_mode=(lambda: True) if worker else None,
            trial_re=agent.TRIAL_RE,
            signal=lambda _before, _output, _tool: 0.0,
            harvest=lambda _bb, _out: None,
            record_trial=lambda *_a, **_k: None,
            pick_technique=lambda *_a, **_k: None)
        adapter.tool_specs = agent.TOOL_SPECS
        adapter.work_dir = workdir
        question = {"id": "flag", "answer_type": "flag"}
        if expected:
            question["expected_answer"] = "FLAG{local_2026}"
        adapter.task = {"questions": [question]}
        adapter.answers = {}
        adapter.solved = []
        adapter.state = Mock()
        adapter.state.pending_reconciliation = []
        adapter.turn_artifacts = {}
        adapter.active_run_id = {"value": "run"}
        adapter._turn_index = 1
        adapter.techniques = []
        adapter.current_tech = None
        adapter.current_assigned = None
        adapter.commands_tried = []
        adapter._recorded = {}
        adapter._submitted_values = set()
        adapter.tool_calls_made = 0
        adapter.browser_state = {}
        adapter.deadline = None
        return adapter, captured

    def _run_record(self, adapter, answer):
        from oi_core.contracts import ToolResult
        arguments = {"question_id": "flag", "answer": answer}
        output = adapter._run_record_answer(None, {"tool": "record_answer",
                                                    **arguments})
        call = ToolCall("c1", "record_answer", arguments)
        adapter._process_results(
            [call], [ToolResult("c1", "record_answer", output)], "")
        return output

    def test_local_acceptance_writes_answers_and_solved(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as temporary:
            adapter, _captured = self._adapter(Path(temporary))
            output = self._run_record(adapter, "FLAG{local_2026}")
            self.assertTrue(output.startswith("✅ CORRECT (local verifier)"))
            self.assertNotIn("Router", output)
            self.assertEqual(adapter.answers, {"flag": "FLAG{local_2026}"})
            self.assertEqual(adapter.solved, ["flag"])

    def test_local_rejection_keeps_answers_empty(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as temporary:
            adapter, _captured = self._adapter(Path(temporary))
            output = self._run_record(adapter, "FLAG{wrong}")
            self.assertTrue(output.startswith("Error:"))
            self.assertEqual(adapter.answers, {})
            self.assertEqual(adapter.solved, [])

    def test_worker_record_completes_answers_without_local_solved(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as temporary:
            with patch.dict(os.environ, {"CTF_ROUTER_MANAGED_SUBMISSION": ""}):
                adapter, captured = self._adapter(
                    Path(temporary), worker=True, expected=False)
                output = self._run_record(adapter, "requires")
                self.assertIn("kept in result.json", output)
                self.assertEqual(captured["published"], ("flag", "requires"))
                self.assertEqual(adapter.answers, {"flag": "requires"})
                self.assertEqual(adapter.solved, [])
                self.assertTrue(adapter._worker_answers_complete())

    def test_router_managed_worker_local_acceptance_stays_candidate_only(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
                os.environ, {"CTF_ROUTER_MANAGED_SUBMISSION": "1"}, clear=False):
            adapter, captured = self._adapter(
                Path(temporary), worker=True, expected=True)
            output = self._run_record(adapter, "FLAG{local_2026}")
            self.assertIn("Router owns platform submission", output)
            self.assertIn("does not mean the platform accepted it", output)
            self.assertEqual(captured["published"], ("flag", "FLAG{local_2026}"))
            self.assertEqual(adapter.answers, {"flag": "FLAG{local_2026}"})
            self.assertEqual(adapter.solved, [])
            self.assertFalse(adapter._worker_answers_complete())

    def test_process_results_fallback_restores_recorded_candidate(self):
        import tempfile
        from pathlib import Path
        from oi_core.contracts import ToolResult
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
                os.environ, {"CTF_ROUTER_MANAGED_SUBMISSION": "1"}, clear=False):
            adapter, _captured = self._adapter(
                Path(temporary), worker=True, expected=True)
            adapter._recorded = {}
            arguments = {"question_id": "flag", "answer": "FLAG{local_2026}"}
            call = ToolCall("candidate-fallback", "record_answer", arguments)
            result = ToolResult(
                "candidate-fallback", "record_answer",
                "Recorded candidate for 'flag'; local evidence only.")
            adapter._process_results([call], [result], "")
        self.assertEqual(adapter.answers, {"flag": "FLAG{local_2026}"})
        self.assertEqual(adapter.solved, [])

    def test_router_managed_candidate_does_not_complete_the_worker(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
                os.environ, {"CTF_ROUTER_MANAGED_SUBMISSION": "1"}):
            adapter, captured = self._adapter(
                Path(temporary), worker=True, expected=False)
            output = self._run_record(adapter, "requires")

        self.assertIn("does not mean the platform accepted it", output)
        self.assertEqual(captured["published"], ("flag", "requires"))
        self.assertEqual(adapter.answers, {"flag": "requires"})
        self.assertEqual(adapter.solved, [])
        with patch.dict(os.environ, {"CTF_ROUTER_MANAGED_SUBMISSION": "1"}):
            self.assertFalse(adapter._worker_answers_complete())


class InvocationRestoreTests(unittest.TestCase):
    def _adapter(self, invocations, *, worker_mode=None):
        adapter = CTFRunAdapter.__new__(CTFRunAdapter)
        adapter.task = {"questions": [{"id": "flag"}, {"id": "q2"}]}
        adapter.answers = {}
        adapter.solved = []
        adapter._submitted_values = set()
        adapter.services = SimpleNamespace(
            worker_mode=worker_mode,
            restore_submissions=lambda _task, _calls: None,
            submission_text=lambda arguments: arguments.get("answer", ""))
        adapter.journal = SimpleNamespace(
            applied_tool_invocations=lambda: invocations)
        return adapter

    def test_router_managed_worker_restores_candidates_without_local_solve(self):
        invocations = [{
            "name": "record_answer",
            "arguments": {"question_id": "flag", "answer": "FLAG{candidate}"},
            "result": {"output": "Recorded candidate for 'flag'; local evidence only."},
        }]
        with patch.dict(os.environ, {"CTF_ROUTER_MANAGED_SUBMISSION": "1"}, clear=False):
            adapter = self._adapter(invocations, worker_mode=lambda: True)
            adapter._restore_invocations()
        self.assertEqual(adapter.answers, {"flag": "FLAG{candidate}"})
        self.assertEqual(adapter.solved, [])

    def test_router_managed_worker_legacy_local_acceptance_is_not_solved(self):
        invocations = [{
            "name": "record_answer",
            "arguments": {"question_id": "flag", "answer": "FLAG{candidate}"},
            "result": {"output": "✅ CORRECT (local verifier) — accepted answer"},
        }]
        with patch.dict(os.environ, {"CTF_ROUTER_MANAGED_SUBMISSION": "1"}, clear=False):
            adapter = self._adapter(invocations, worker_mode=lambda: True)
            adapter._restore_invocations()
        self.assertEqual(adapter.answers, {"flag": "FLAG{candidate}"})
        self.assertEqual(adapter.solved, [])

    def test_local_restore_keeps_legacy_local_solved_semantics(self):
        invocations = [{
            "name": "record_answer",
            "arguments": {"question_id": "flag", "answer": "FLAG{candidate}"},
            "result": {"output": "✅ CORRECT (local verifier) — accepted answer"},
        }]
        adapter = self._adapter(invocations)
        adapter._restore_invocations()
        self.assertEqual(adapter.answers, {"flag": "FLAG{candidate}"})
        self.assertEqual(adapter.solved, ["flag"])


class TurnCompletionMappingTests(unittest.TestCase):
    """DONE is accepted for any verifier-confirmed solve, not only receipts."""

    def _adapter(self, solved, *, worker_mode=None):
        from types import SimpleNamespace
        adapter = CTFRunAdapter.__new__(CTFRunAdapter)
        adapter.services = SimpleNamespace(format_reminder="format",
                                           worker_mode=worker_mode)
        adapter.task = {"questions": [{"id": "flag"}]}
        adapter.solved = solved
        adapter.messages = []
        adapter.model = SimpleNamespace(invalid_batch=False)
        adapter._stop_decision = lambda reason: ("stop", reason)
        adapter._advance = lambda: None
        return adapter

    def _result(self):
        from types import SimpleNamespace
        from oi_core.contracts import RunStatus
        return SimpleNamespace(status=RunStatus.COMPLETED, tool_calls=[],
                               retryable=None, error="", error_kind="")

    def test_local_verifier_solve_maps_done_to_completion(self):
        adapter = self._adapter(["flag"])
        self.assertEqual(adapter._map_turn_status(self._result(), "DONE"),
                         ("stop", "done"))

    def test_unsolved_done_keeps_running_without_platform_wording(self):
        adapter = self._adapter([])
        decision = adapter._map_turn_status(self._result(), "DONE")
        self.assertFalse(decision.stop)
        self.assertEqual(decision.reason, "done_pending")
        self.assertIn("verifier-confirmed", adapter.messages[-1]["content"])
        self.assertNotIn("platform-confirmed", adapter.messages[-1]["content"])


    def test_router_managed_worker_done_keeps_running_without_router_receipt(self):
        adapter = self._adapter([], worker_mode=lambda: True)
        with patch.dict(os.environ, {"CTF_ROUTER_MANAGED_SUBMISSION": "1"}, clear=False):
            decision = adapter._map_turn_status(self._result(), "DONE")
        self.assertFalse(decision.stop)
        self.assertEqual(decision.reason, "done_pending")

    def test_router_managed_worker_runtime_ignores_stale_local_solved_state(self):
        from types import SimpleNamespace
        adapter = self._adapter(["flag"], worker_mode=lambda: True)
        adapter._turn_index = 0
        adapter.deadline = None
        adapter.cancel_event = threading.Event()
        adapter.limit = 1
        adapter.base_model_calls = 0
        adapter.model_calls = 1
        adapter.request_budget = SimpleNamespace(exhausted=False)
        adapter._stop_turn = lambda reason: ("stop", reason)
        with patch.dict(os.environ, {"CTF_ROUTER_MANAGED_SUBMISSION": "1"}, clear=False):
            decision = adapter.build_runtime()
        self.assertEqual(decision, ("stop", "max_turns"))


class ResumeBudgetSeedTests(unittest.TestCase):
    """续跑计划的预算已用计数真回补进准入预算：只增不减、按有效上限夹取。"""

    def _state(self, *, attempts=0, tokens=0, reserved=0,
               saved_attempts=10, saved_tokens=5000):
        from oi_core.state import RuntimeState
        return RuntimeState(
            challenge_id="t1",
            budget_accounting_version=1,
            request_attempts=attempts,
            accounted_model_tokens=tokens,
            reserved_model_tokens=reserved,
            budget_max_request_attempts=saved_attempts,
            budget_max_model_tokens=saved_tokens,
        )

    def _adapter(self, tmp_path, *, state, resume_plan,
                 max_attempts, max_tokens):
        adapter = CTFRunAdapter.__new__(CTFRunAdapter)
        adapter.state = state
        adapter.work_dir = tmp_path
        adapter.max_request_attempts = max_attempts
        adapter.max_model_tokens = max_tokens
        adapter.resume_plan = resume_plan
        adapter._budget_reseeded = False
        adapter._seed_state_from_resume_plan()
        if resume_plan is not None:
            adapter._rebuild_checkpointed_budget()
        return adapter

    def test_plan_budget_seeds_used_counters(self):
        import tempfile
        from pathlib import Path
        from oi_core.budget import RequestAttemptBudget
        with tempfile.TemporaryDirectory() as temporary:
            state = self._state()
            plan = {"budget": RequestAttemptBudget(
                10, 5000, initial_attempts=4, initial_tokens_used=1200)}
            adapter = self._adapter(
                Path(temporary), state=state, resume_plan=plan,
                max_attempts=10, max_tokens=5000)
            self.assertEqual(adapter.request_budget.attempts_used, 4)
            self.assertEqual(adapter.request_budget.tokens_used, 1200)

    def test_seeded_attempts_clamped_to_effective_limit(self):
        import tempfile
        from pathlib import Path
        from oi_core.budget import RequestAttemptBudget
        with tempfile.TemporaryDirectory() as temporary:
            # 配置上限 3、快照保存上限 10，有效上限取小 3；计划已用 10 夹到 3。
            state = self._state(saved_attempts=10)
            plan = {"budget": RequestAttemptBudget(
                10, 5000, initial_attempts=10, initial_tokens_used=0)}
            adapter = self._adapter(
                Path(temporary), state=state, resume_plan=plan,
                max_attempts=3, max_tokens=5000)
            self.assertEqual(adapter.request_budget.attempts_used, 3)

    def test_seeded_tokens_clamped_to_effective_limit(self):
        import tempfile
        from pathlib import Path
        from oi_core.budget import RequestAttemptBudget
        with tempfile.TemporaryDirectory() as temporary:
            # 配置令牌上限 1000、快照保存 4000，有效上限取小 1000；计划已用 4000 夹到 1000。
            state = self._state(saved_tokens=4000)
            plan = {"budget": RequestAttemptBudget(
                10, 4000, initial_attempts=0, initial_tokens_used=4000)}
            adapter = self._adapter(
                Path(temporary), state=state, resume_plan=plan,
                max_attempts=10, max_tokens=1000)
            self.assertEqual(adapter.request_budget.tokens_used, 1000)

    def test_no_plan_leaves_state_counters_untouched(self):
        state = self._state(attempts=2, tokens=300, reserved=50)
        adapter = CTFRunAdapter.__new__(CTFRunAdapter)
        adapter.state = state
        adapter.max_request_attempts = 10
        adapter.max_model_tokens = 5000
        adapter.resume_plan = None
        adapter._seed_state_from_resume_plan()
        self.assertEqual(state.request_attempts, 2)
        self.assertEqual(state.accounted_model_tokens, 300)
        self.assertEqual(state.reserved_model_tokens, 50)
