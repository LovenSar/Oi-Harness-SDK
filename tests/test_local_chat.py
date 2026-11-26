"""local_chat prints thinking and tool steps without feeding thinking back."""
from __future__ import annotations

import io
import importlib.util
import argparse
import json
import os
import re
import sys
import threading
import time
import tempfile
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "tools"))
import local_chat
import local_chat_web
import local_chat_cli
from local_chat_fakes import AmbiguousToolAgent, FakeAgent
from agent_runtime.contracts import ToolCall
from agent_runtime.context import SUMMARY_PREFIX, compact_messages
from agent_runtime.policy import CapabilityPolicy
from agent_runtime.storage import RuntimeStoreError, SQLiteRuntimeStore

_agent_spec = importlib.util.spec_from_file_location(
    "local_chat_workspace_agent", Path(__file__).parent.parent / "champion_agent.py")
workspace_agent = importlib.util.module_from_spec(_agent_spec)
_agent_spec.loader.exec_module(workspace_agent)

class ChatToolStartFailureTests(unittest.TestCase):
    """A tool that never started must not halt the run as an unknown outcome."""

    @staticmethod
    def _execute(output):
        class Chat:
            def _execute_tool(self, call, cancel_event=None):
                return output

        return local_chat.ChatToolExecutor(Chat()).execute(
            ToolCall("call-1", "bash", {"command": "echo hi"}))

    def test_start_failure_is_not_an_unknown_side_effect(self):
        result = self._execute("Error: [not started] [WinError 5] Access is denied.")
        self.assertEqual(result.status, "not_started")
        self.assertFalse(result.side_effect_unknown)

    def test_failure_after_start_still_needs_reconciliation(self):
        result = self._execute("Error: connection reset by peer")
        self.assertEqual(result.status, "failed")
        self.assertTrue(result.side_effect_unknown)

    def test_local_submit_refusal_is_not_started(self):
        chat = local_chat.Chat(FakeAgent(), Path("."), None)
        chat.execute({"tool": "submit_flag", "flag": "FLAG{one}"})
        result = local_chat.ChatToolExecutor(chat).execute(
            ToolCall("call-2", "submit_flag", {"flag": "FLAG{two}"}))
        self.assertEqual(result.status, "not_started")
        self.assertFalse(result.side_effect_unknown)


class LocalChatTraceTests(unittest.TestCase):

    def test_prompt_file_is_loaded_before_starting_a_one_shot_session(self):
        with tempfile.TemporaryDirectory() as temporary:
            prompt_file = Path(temporary) / "task.md"
            prompt_file.write_text("\ufeff检查工作区并给出结论", encoding="utf-8")
            captured = {}

            def run_session(args):
                captured["args"] = args
                return 0

            with mock.patch.object(local_chat_cli, "configure_standard_streams"), \
                    mock.patch.object(local_chat_cli, "_with_shutdown_signals",
                                      side_effect=lambda callback: callback()), \
                    mock.patch.object(local_chat_cli, "_run_session",
                                      side_effect=run_session), \
                    mock.patch.object(sys, "argv", [
                        "main.py", "--prompt-file", str(prompt_file),
                        "--domain", "programming",
                    ]):
                self.assertEqual(local_chat_cli.main(), 0)

            self.assertEqual(captured["args"].prompt_text, "检查工作区并给出结论")
            self.assertFalse(captured["args"].keep_router)

    def test_prompt_file_rejects_empty_input_before_starting_a_session(self):
        with tempfile.TemporaryDirectory() as temporary:
            prompt_file = Path(temporary) / "empty.md"
            prompt_file.write_text(" \n\t", encoding="utf-8")
            with mock.patch.object(local_chat_cli, "configure_standard_streams"), \
                    mock.patch.object(local_chat_cli, "_run_session") as run_session, \
                    mock.patch.object(sys, "argv", [
                        "main.py", "--prompt-file", str(prompt_file),
                    ]):
                with self.assertRaises(SystemExit) as raised:
                    local_chat_cli.main()

            self.assertEqual(raised.exception.code, 2)
            run_session.assert_not_called()

    def test_prompt_file_rejects_invalid_utf8_before_starting_a_session(self):
        with tempfile.TemporaryDirectory() as temporary:
            prompt_file = Path(temporary) / "invalid.md"
            prompt_file.write_bytes(b"\xff\xfe\xfa")
            with mock.patch.object(local_chat_cli, "configure_standard_streams"), \
                    mock.patch.object(local_chat_cli, "_run_session") as run_session, \
                    mock.patch.object(sys, "argv", [
                        "main.py", "--prompt-file", str(prompt_file),
                    ]):
                with self.assertRaises(SystemExit) as raised:
                    local_chat_cli.main()

            self.assertEqual(raised.exception.code, 2)
            run_session.assert_not_called()

    def test_one_shot_request_uses_task_driver_and_reports_persisted_status(self):
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary) / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(Path(temporary) / "runtime.sqlite3")
            try:
                chat = local_chat.Chat(FakeAgent(), work, None, store=store)
                output = io.StringIO()
                with redirect_stdout(output):
                    status = local_chat_cli._run_prompt_file(
                        chat, "检查工作区并给出结论")

                line = next(line for line in output.getvalue().splitlines()
                            if line.startswith("[run_result] "))
                result = json.loads(line.removeprefix("[run_result] "))
                task = store.task_by_request(chat.session_id, result["request_id"])
                saved_input = store.get_session_input(chat.session_id,
                                                      result["request_id"])
            finally:
                store.close()

        self.assertEqual(status, 0)
        self.assertEqual(result["session_id"], chat.session_id)
        self.assertEqual(result["domain"], "ctf")
        self.assertEqual(result["runtime_status"], "completed")
        self.assertEqual(task["status"], "completed")
        self.assertEqual(saved_input["request"]["input_text"], "检查工作区并给出结论")

    def test_placeholder_retry_is_persisted_and_included_in_one_shot_result(self):
        class PlaceholderRetryAgent(FakeAgent):
            def llm(self, messages):
                self.seen.append(json.dumps(messages, ensure_ascii=False))
                if len(self.seen) == 1:
                    return '{"tool":"bash","command":"ls"}', None
                if len(self.seen) == 2:
                    return "<tsb-result>echoed tool result</tsb-result>", None
                return "continued after the durable retry", None

        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary) / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(Path(temporary) / "runtime.sqlite3")
            try:
                chat = local_chat.Chat(PlaceholderRetryAgent(), work, None, store=store)
                output = io.StringIO()
                with redirect_stdout(output):
                    status = local_chat_cli._run_prompt_file(chat, "完成任务并验证结果")

                line = next(line for line in output.getvalue().splitlines()
                            if line.startswith("[run_result] "))
                result = json.loads(line.removeprefix("[run_result] "))
                retry_id = result["tasks"][1]["request_id"]
                retry_input = store.get_session_input(chat.session_id, retry_id)
            finally:
                store.close()

        self.assertEqual(status, 0)
        self.assertEqual(result["runtime_status"], "completed")
        self.assertEqual(len(result["tasks"]), 2)
        self.assertTrue(all(task["runtime_status"] == "completed"
                            for task in result["tasks"]))
        self.assertEqual(retry_input["request"]["input_text"],
                         local_chat.PLACEHOLDER_RETRY_PROMPT)

    def test_restored_prompt_run_ignores_historical_error_events(self):
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary) / "work"
            work.mkdir()
            database = Path(temporary) / "runtime.sqlite3"
            store = SQLiteRuntimeStore(database)
            chat = local_chat.Chat(FakeAgent(), work, None, store=store)
            session_id = chat.session_id
            chat._emit({"kind": "error", "text": "historical failure"})
            self.assertTrue(chat.shutdown())
            store.close()

            store = SQLiteRuntimeStore(database)
            try:
                resumed = local_chat.Chat(FakeAgent(), work, None, store=store,
                                          session_id=session_id)
                output = io.StringIO()
                with redirect_stdout(output):
                    status = local_chat_cli._run_prompt_file(
                        resumed, "在恢复会话中完成当前任务")
                line = next(line for line in output.getvalue().splitlines()
                            if line.startswith("[run_result] "))
                result = json.loads(line.removeprefix("[run_result] "))
            finally:
                store.close()

        self.assertEqual(status, 0)
        self.assertEqual(result["runtime_status"], "completed")

    def test_failed_continuation_cannot_be_reported_as_completed(self):
        class FollowupStore:
            def __init__(self):
                self.reads = 0

            def list_tasks(self, _session_id):
                self.reads += 1
                if self.reads == 1:
                    return []
                return [
                    {"task_id": "request-1", "request_id": self.primary_request_id,
                     "status": "completed"},
                    {"task_id": "request-2", "request_id": "request-2",
                     "status": "failed"},
                ]

            def ui_events_after(self, _session_id, after, limit):
                return {"events": [], "cursor": after, "has_more": False}

            def latest_ui_event_sequence(self, _session_id):
                return 0

            def list_runs(self, _session_id):
                return []

            def get_session_input(self, _session_id, _request_id):
                return None

        class FollowupChat:
            session_id = "session-1"
            domain = "ctf"
            _event_sequence = 0

            def __init__(self):
                self.store = FollowupStore()

            def submit(self, _text, request_id):
                self.request_id = request_id
                self.store.primary_request_id = request_id
                return "started"

            def wait_until_idle(self, timeout):
                return True

        chat = FollowupChat()
        output = io.StringIO()
        with redirect_stdout(output):
            status = local_chat_cli._run_prompt_file(chat, "完成任务")

        line = next(line for line in output.getvalue().splitlines()
                    if line.startswith("[run_result] "))
        result = json.loads(line.removeprefix("[run_result] "))
        self.assertEqual(status, 1)
        self.assertEqual(result["runtime_status"], "failed")
        self.assertEqual([task["runtime_status"] for task in result["tasks"]],
                         ["completed", "failed"])

    def test_one_shot_timeout_reports_a_non_success_runtime_outcome(self):
        class SlowAgent(FakeAgent):
            def llm(self, _messages):
                time.sleep(0.04)
                return "late response", None

        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary) / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(Path(temporary) / "runtime.sqlite3")
            try:
                chat = local_chat.Chat(SlowAgent(), work, None,
                                       run_timeout_seconds=0.01, store=store)
                output = io.StringIO()
                with redirect_stdout(output):
                    status = local_chat_cli._run_prompt_file(chat, "检查并完成任务")
                line = next(line for line in output.getvalue().splitlines()
                            if line.startswith("[run_result] "))
                result = json.loads(line.removeprefix("[run_result] "))
            finally:
                store.close()

        self.assertEqual(status, 1)
        self.assertEqual(result["runtime_status"], "failed")
        self.assertEqual(result["stop_reason"], "deadline_exceeded", result)

    def test_one_shot_cancellation_reports_a_non_success_runtime_outcome(self):
        entered = threading.Event()
        release = threading.Event()

        class BlockingAgent(FakeAgent):
            def llm(self, _messages, cancel_event=None, deadline=None):
                entered.set()
                release.wait(2)
                return "late response", None

        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary) / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(Path(temporary) / "runtime.sqlite3")
            try:
                chat = local_chat.Chat(BlockingAgent(), work, None, store=store)
                output = io.StringIO()
                statuses = []
                with redirect_stdout(output):
                    worker = threading.Thread(target=lambda: statuses.append(
                        local_chat_cli._run_prompt_file(chat, "完成当前任务")))
                    worker.start()
                    self.assertTrue(entered.wait(2))
                    chat.cancel()
                    release.set()
                    worker.join(3)
                self.assertFalse(worker.is_alive())
                line = next(line for line in output.getvalue().splitlines()
                            if line.startswith("[run_result] "))
                result = json.loads(line.removeprefix("[run_result] "))
            finally:
                release.set()
                store.close()

        self.assertEqual(statuses, [1])
        self.assertEqual(result["runtime_status"], "cancelled")
        self.assertEqual(result["stop_reason"], "cancelled")

    def test_run_timeout_option_accepts_only_positive_finite_values(self):
        self.assertEqual(local_chat_cli._positive_finite_float("2.5"), 2.5)
        for value in ("0", "-1", "nan", "inf", "invalid"):
            with self.subTest(value=value), self.assertRaises(argparse.ArgumentTypeError):
                local_chat_cli._positive_finite_float(value)

    def test_platform_env_overrides_an_inherited_stale_token(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / ".env"
            path.write_text(
                "CTFY_TOKEN=fresh-token\n"
                "CTFY_PLATFORM_URL=https://fresh.example\n"
                "CTFY_COMPETITION_ID=fresh-competition\n"
                "UNRELATED_SETTING=not-exported\n",
                encoding="utf-8")
            with mock.patch.dict(os.environ, {
                    "CTFY_TOKEN": "stale-token",
                    "CTFY_PLATFORM_URL": "https://stale.example"},
                    clear=False):
                local_chat_cli._load_platform_env(path)
                self.assertEqual(os.environ["CTFY_TOKEN"], "fresh-token")
                self.assertEqual(os.environ["CTFY_PLATFORM_URL"],
                                 "https://fresh.example")
                self.assertEqual(os.environ["CTFY_COMPETITION_ID"],
                                 "fresh-competition")
                self.assertNotIn("UNRELATED_SETTING", os.environ)

    def test_journal_workspace_uses_the_latest_directory_that_still_exists(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            work = root / "work"
            work.mkdir()
            removed = root / "removed"
            database = root / "runtime.sqlite3"
            store = SQLiteRuntimeStore(database)
            try:
                store.create_session("older", {"workspace": str(removed)})
                time.sleep(0.01)
                store.create_session("newer", {"workspace": str(work)})
            finally:
                store.close()

            self.assertEqual(local_chat_cli._journal_workspace(str(database)), str(work))
            self.assertEqual(local_chat_cli._journal_workspace(
                str(database), "newer"), str(work))
            self.assertEqual(local_chat_cli._journal_workspace(
                str(database), "older"), "")

    def test_a_resumed_run_reattaches_to_its_own_router_tree(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_root = root / "_temp" / "runs" / "20261114-1103-515c7c"
            work = run_root / "chat"
            work.mkdir(parents=True)
            with mock.patch.object(local_chat_cli, "ROOT", root):
                local_chat_cli._restore_run_workspace(work)
            self.assertEqual(os.environ["CTF_ROUTER_DB"],
                             str(run_root / "ctf_router.sqlite3"))
            self.assertEqual(os.environ["CTF_ROUTER_STATUS"],
                             str(run_root / "router_status.json"))
            self.assertEqual(os.environ["CTF_ROUTER_WORK_ROOT"],
                             str(run_root / "work"))
            self.assertEqual(os.environ["CTF_MAILBOX_DB"],
                             str(run_root / "mailbox.sqlite3"))

    def test_a_workspace_outside_a_run_tree_keeps_the_default_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary) / "work"
            work.mkdir()
            os.environ.pop("CTF_ROUTER_DB", None)
            local_chat_cli._restore_run_workspace(work)
            self.assertNotIn("CTF_ROUTER_DB", os.environ)

    def test_request_attempt_budget_exhaustion_is_visible_to_the_chat_user(self):
        agent = FakeAgent()
        chat = local_chat.Chat(agent, Path("."), None, max_request_attempts=0)

        events = chat.run_turn("start")

        self.assertEqual(agent.seen, [])
        self.assertTrue(any(event["kind"] == "error"
                            and "request budget exhausted" in event["text"]
                            for event in events))

    def test_zero_model_token_budget_stops_before_the_model(self):
        agent = FakeAgent()
        chat = local_chat.Chat(agent, Path("."), None, max_model_tokens=0)

        events = chat.run_turn("start")

        self.assertEqual(agent.seen, [])
        self.assertTrue(any(event["kind"] == "error"
                            and "request budget exhausted" in event["text"]
                            for event in events))

    def test_run_timeout_is_passed_to_the_model_and_reported(self):
        class SlowAgent(FakeAgent):
            def llm(self, _messages, cancel_event=None, deadline=None):
                self.cancel_event = cancel_event
                self.deadline = deadline
                time.sleep(0.04)
                return "", "model response arrived after deadline"

        agent = SlowAgent()
        chat = local_chat.Chat(agent, Path("."), None, run_timeout_seconds=0.01)

        events = chat.run_turn("start")

        self.assertIsNotNone(agent.deadline)
        self.assertTrue(agent.cancel_event.is_set())
        self.assertTrue(any(event["kind"] == "error"
                            and "Run time limit exceeded" in event["text"]
                            for event in events))

    def test_turn_shows_thinking_and_the_tool_then_the_answer(self):
        agent = FakeAgent()
        chat = local_chat.Chat(agent, Path("."), None)
        output = io.StringIO()
        with redirect_stdout(output):
            chat.turn("看看目录")
        text = output.getvalue()
        self.assertIn("[think]", text)
        self.assertIn("目录里可能有附件", text)
        self.assertIn("[tool] bash", text)
        self.assertIn("ls", text)
        self.assertIn("README.md", text)
        self.assertIn("[answer]", text)
        self.assertIn("目录里有 README.md", text)
        self.assertNotIn("目录里可能有附件", agent.seen[1])
        self.assertNotIn("只有说明文件", agent.seen[1])

    def test_driven_turn_is_queryable_by_request_identity(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        store = None
        try:
            root = Path(temp.name)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            chat = local_chat.Chat(FakeAgent(), work, None, store=store)
            session_id = chat.session_id
            with redirect_stdout(io.StringIO()):
                events = chat.run_turn("看看目录")

            tasks = store.list_tasks(session_id)
            self.assertEqual(len(tasks), 1)
            task = tasks[0]
            self.assertEqual(task["status"], "completed")
            self.assertEqual(task["generation"], 1)

            by_request = store.task_by_request(session_id, task["request_id"])
            self.assertEqual(by_request["task_id"], task["task_id"])

            runs = store.list_task_runs(task["task_id"])
            self.assertEqual(len(runs), 1)
            invocations = store.list_tool_invocations(runs[0]["run_id"])
            self.assertEqual([item["name"] for item in invocations], ["bash"])

            self.assertTrue(any(event["kind"] == "tool" for event in events))
            self.assertTrue(any(event["kind"] == "answer" for event in events))
        finally:
            if store is not None:
                store.close()
            temp.cleanup()

    def test_each_chat_uses_its_own_workspace_without_mutating_agent_globals(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first, second = root / "first", root / "second"
            for workspace, attachment in ((first, "first-only.txt"),
                                          (second, "second-only.txt")):
                (workspace / "attachments").mkdir(parents=True)
                (workspace / "attachments" / attachment).write_text(attachment)
                (workspace / "task.json").write_text(json.dumps({
                    "challenge": {"name": workspace.name}, "questions": []}))

            original_work = workspace_agent.WORK_DIR
            original_result = workspace_agent.RESULT_PATH
            original_blackboard = workspace_agent.BLACKBOARD
            original_env = os.environ.get("CTFY_WORK_DIR")
            original_history = list(workspace_agent._tool_history)
            workspace_agent._tool_history.clear()
            try:
                first_chat = local_chat.Chat(workspace_agent, first, None)
                second_chat = local_chat.Chat(workspace_agent, second, None)
                first_chat.load_task(first / "task.json")
                second_chat.load_task(second / "task.json")

                self.assertIn("first-only.txt", first_chat.messages[0]["content"])
                self.assertNotIn("second-only.txt", first_chat.messages[0]["content"])
                self.assertIn("second-only.txt", second_chat.messages[0]["content"])
                self.assertNotIn("first-only.txt", second_chat.messages[0]["content"])

                first_chat.execute({"tool": "write_file", "path": "same.txt", "content": "one",
                                    "expected_sha256": "missing"})
                second_chat.execute({"tool": "write_file", "path": "same.txt", "content": "two",
                                     "expected_sha256": "missing"})
                self.assertRegex(first_chat.execute({"tool": "read_file", "path": "same.txt"}),
                                 r"^\[file-version sha256=[0-9a-f]{64}\]\none$")
                self.assertRegex(second_chat.execute({"tool": "read_file", "path": "same.txt"}),
                                 r"^\[file-version sha256=[0-9a-f]{64}\]\ntwo$")

                command = f'"{sys.executable}" -c "import os; print(os.getcwd())"'
                self.assertIn(str(first.resolve()), first_chat.execute({"tool": "bash", "command": command}))
                self.assertIn(str(second.resolve()), second_chat.execute({"tool": "bash", "command": command}))

                repeated = {"tool": "bash", "command": "echo session-history"}
                for _ in range(3):
                    first_chat.execute(repeated)
                for _ in range(2):
                    second_chat.execute(repeated)
                self.assertNotIn("LOOP", first_chat.execute(repeated))
                self.assertIn("LOOP", first_chat.execute(repeated))

                self.assertEqual(workspace_agent.WORK_DIR, original_work)
                self.assertEqual(workspace_agent.RESULT_PATH, original_result)
                self.assertEqual(workspace_agent.BLACKBOARD, original_blackboard)
                self.assertEqual(os.environ.get("CTFY_WORK_DIR"), original_env)
            finally:
                workspace_agent._tool_history[:] = original_history

    def test_file_version_precondition_prevents_a_stale_chat_overwrite(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            target = work / "shared.txt"
            target.write_text("base", encoding="utf-8")
            first = local_chat.Chat(workspace_agent, work, None)
            second = local_chat.Chat(workspace_agent, work, None)

            observed = first.execute({"tool": "read_file", "path": "shared.txt"})
            match = re.search(r"\[file-version sha256=([0-9a-f]{64})\]", observed)
            self.assertIsNotNone(match)
            original_version = match.group(1)
            updated = second.execute({
                "tool": "write_file", "path": "shared.txt", "content": "second",
                "expected_sha256": original_version,
            })
            stale = local_chat.ChatToolExecutor(first).execute(ToolCall(
                "stale-write", "write_file", {
                    "path": "shared.txt", "content": "first",
                    "expected_sha256": original_version,
                }))

            self.assertIn("file-version sha256=", updated)
            self.assertIn("file changed since it was read", stale.output)
            self.assertEqual(stale.status, "not_started")
            self.assertFalse(stale.side_effect_unknown)
            self.assertEqual(target.read_text(encoding="utf-8"), "second")

    def test_input_with_a_replacement_character_is_rejected(self):
        chat = local_chat.Chat(FakeAgent(), Path("."), None)
        broken = "任务" + chr(0xFFFD) + "描述"
        self.assertEqual(chat.submit(broken), "invalid_text")
        self.assertEqual(chat.steer("方向" + chr(0xFFFD)), "invalid_text")

    def test_repeated_local_submit_is_rejected_after_the_first_record(self):
        chat = local_chat.Chat(FakeAgent(), Path("."), None)
        call = {"tool": "submit_flag", "flag": "FLAG{local_record}"}
        self.assertIn("Recorded locally", chat.execute(call))
        self.assertIn("Do not call it again", chat.execute(call))
        self.assertIn("Do not call it again",
                      chat.execute({"tool": "submit_flag", "flag": "FLAG{other}"}))

    def test_submit_flag_accepts_unique_code_as_question_key(self):
        chat = local_chat.Chat(FakeAgent(), Path("."), None)
        result = chat.execute({"tool": "submit_flag", "unique_code": "c-07",
                               "flag": "FLAG{unique_code}"})
        self.assertIn("Recorded locally", result)
        self.assertIn("question=c-07", result)

    def test_default_chat_does_not_stop_after_twelve_tool_rounds(self):
        agent = FakeAgent()
        calls = {"n": 0}

        def llm(messages):
            calls["n"] += 1
            agent.last_reasoning = ""
            if calls["n"] < 13:
                return '{"tool":"bash","command":"ls %d"}' % calls["n"], None
            return "done", None

        agent.llm = llm
        chat = local_chat.Chat(agent, Path("."), None)
        events = chat.run_turn("继续查")
        self.assertEqual(calls["n"], 13)
        self.assertEqual(events[-1]["kind"], "answer")
        self.assertNotIn("too many tool steps", json.dumps(events))

    def test_placeholder_answer_triggers_one_continuation(self):
        class PlaceholderAgent(FakeAgent):
            def __init__(self):
                super().__init__()
                self.calls = 0

            def llm(self, messages):
                self.calls += 1
                self.seen.append(json.dumps(messages, ensure_ascii=False))
                if self.calls == 1:
                    return '{"tool":"bash","command":"ls"}', None
                if self.calls == 2:
                    return "<system>You are a helpful assistant.</system>", None
                return "完成", None

            def parse_tool_calls(self, reply):
                if str(reply).startswith("{"):
                    return [{"tool": "bash", "command": "ls"}]
                return []

            def run_bash(self, command, timeout=60):
                return "README.md"

        agent = PlaceholderAgent()
        chat = local_chat.Chat(agent, Path("."), None)
        self.assertEqual(chat.submit("开始"), "started")
        self.assertTrue(chat.wait_until_idle(5))
        self.assertEqual(agent.calls, 3)
        self.assertIn("占位文本", agent.seen[-1])

    def test_tool_result_echo_triggers_one_continuation(self):
        class EchoAgent(FakeAgent):
            def __init__(self):
                super().__init__()
                self.calls = 0

            def llm(self, messages):
                self.calls += 1
                self.seen.append(json.dumps(messages, ensure_ascii=False))
                if self.calls == 1:
                    return '{"tool":"bash","command":"ls"}', None
                if self.calls == 2:
                    return ("<tsb-result>Tool results:\n"
                            "bash [call_id=call-1] status=completed ->\n"
                            "README.md</tsb-result>"), None
                return "完成", None

            def parse_tool_calls(self, reply):
                if str(reply).startswith("{"):
                    return [{"tool": "bash", "command": "ls"}]
                return []

            def run_bash(self, command, timeout=60):
                return "README.md"

        agent = EchoAgent()
        chat = local_chat.Chat(agent, Path("."), None)
        self.assertEqual(chat.submit("开始"), "started")
        self.assertTrue(chat.wait_until_idle(5))
        self.assertEqual(agent.calls, 3)
        self.assertIn("工具结果回显", agent.seen[-1])

    def test_busy_send_queues_and_empty_steer_promotes_the_newest(self):
        agent = FakeAgent()
        agent.entered = threading.Event()
        agent.release = threading.Event()
        agent.calls = []

        def llm(messages):
            agent.calls.append([item["content"] for item in messages if item["role"] == "user"])
            agent.last_reasoning = ""
            if len(agent.calls) == 1:
                agent.entered.set()
                agent.release.wait(5)
                return '{"tool":"bash","command":"ls"}', None
            return "ok", None

        agent.llm = llm
        chat = local_chat.Chat(agent, Path("."), None)
        self.assertEqual(chat.submit("开始"), "started")
        self.assertTrue(agent.entered.wait(2))
        self.assertEqual(chat.submit("第一"), "queued")
        self.assertEqual(chat.submit("第二"), "queued")
        self.assertEqual(chat.steer("改方向"), "steered")
        self.assertEqual(chat.steer(""), "promoted")
        agent.release.set()
        self.assertTrue(chat.wait_until_idle(5))
        self.assertEqual(agent.calls[0], ["开始"])
        self.assertNotIn("改方向", agent.calls[0])
        self.assertNotIn("第二", agent.calls[0])
        self.assertEqual(agent.calls[1][-2:], ["改方向", "第二"])
        self.assertNotIn("第一", agent.calls[1])
        self.assertEqual(agent.calls[2][-1], "第一")

    def test_pending_inputs_survive_resume_and_keep_their_order(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            agent = FakeAgent()
            agent.entered = threading.Event()
            agent.release = threading.Event()
            agent.calls = []

            def llm(messages):
                agent.calls.append([item["content"] for item in messages
                                    if item["role"] == "user"])
                agent.last_reasoning = ""
                if len(agent.calls) == 1:
                    agent.entered.set()
                    agent.release.wait(3)
                return "done", None

            agent.llm = llm
            chat = local_chat.Chat(agent, work, None, store=store)
            session_id = chat.session_id
            with redirect_stdout(io.StringIO()):
                self.assertEqual(chat.submit("active"), "started")
                self.assertTrue(agent.entered.wait(2))
                self.assertEqual(chat.submit("queued"), "queued")
                self.assertEqual(chat.steer("guidance"), "steered")
                self.assertFalse(chat.shutdown(timeout=0.01))
                agent.release.set()
                self.assertTrue(chat.wait_until_idle(3))
            self.assertEqual(store.get_session(session_id)["status"], "idle")
            store.close()

            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            resumed = local_chat.Chat(agent, work, None, store=store, session_id=session_id)
            self.assertEqual(resumed.snapshot()["queue"], ["queued"])
            self.assertEqual(resumed.snapshot()["steers"], ["guidance"])
            with redirect_stdout(io.StringIO()):
                self.assertEqual(resumed.submit("new input"), "queued")
                self.assertTrue(resumed.wait_until_idle(3))
            self.assertEqual(agent.calls[1], ["active", "queued", "guidance"])
            self.assertEqual(agent.calls[2], ["active", "queued", "guidance", "new input"])
            self.assertEqual(store.pending_session_inputs(session_id), [])
            self.assertEqual(store.get_session(session_id)["status"], "idle")
            store.close()

    def test_cancel_propagates_to_the_active_tool_and_stops_model_turns(self):
        agent = FakeAgent()
        agent.tool_entered = threading.Event()

        def cancellable_bash(_command, timeout=60, cancel_event=None):
            agent.tool_entered.set()
            self.assertIsNotNone(cancel_event)
            cancel_event.wait(timeout=2)
            return "partial output\n[CANCELLED]"

        agent.run_bash = cancellable_bash
        chat = local_chat.Chat(agent, Path("."), None)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(chat.submit("run shell"), "started")
            self.assertTrue(agent.tool_entered.wait(2))
            self.assertEqual(chat.cancel(), "requested")
            self.assertTrue(chat.wait_until_idle(3))

        self.assertEqual(len(agent.seen), 1)
        self.assertTrue(any(event["kind"] == "error" for event in chat.snapshot()["events"]))

    def test_shutdown_cancels_active_work_and_does_not_start_queued_input(self):
        agent = FakeAgent()
        agent.entered = threading.Event()
        agent.release = threading.Event()
        agent.executed = []

        def llm(_messages):
            agent.seen.append("request")
            agent.entered.set()
            agent.release.wait(2)
            return '{"tool":"bash","command":"echo should-not-run"}', None

        def run_bash(command, timeout=60):
            agent.executed.append(command)
            return "unexpected execution"

        agent.llm = llm
        agent.run_bash = run_bash
        chat = local_chat.Chat(agent, Path("."), None)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(chat.submit("active"), "started")
            self.assertTrue(agent.entered.wait(2))
            self.assertEqual(chat.submit("queued"), "queued")
            self.assertFalse(chat.shutdown(timeout=0.01))
            self.assertEqual(chat.submit("late"), "shutting_down")
            agent.release.set()
            self.assertTrue(chat.wait_until_idle(3))

        self.assertEqual(len(agent.seen), 1)
        self.assertEqual(agent.executed, [])
        self.assertEqual(chat.snapshot()["queue"], ["queued"])

    def test_idle_steer_waits_for_the_next_model_call(self):
        agent = FakeAgent()
        agent.calls = []

        def llm(messages):
            agent.calls.append([item["content"] for item in messages if item["role"] == "user"])
            agent.last_reasoning = ""
            return "ok", None

        agent.llm = llm
        chat = local_chat.Chat(agent, Path("."), None)
        self.assertEqual(chat.steer("先看附件"), "steered")
        self.assertEqual(chat.snapshot()["busy"], False)
        self.assertEqual(chat.submit("开始"), "started")
        self.assertTrue(chat.wait_until_idle())
        self.assertEqual(agent.calls[0], ["开始", "先看附件"])

    @unittest.skipUnless(importlib.util.find_spec("prompt_toolkit"),
                         "prompt_toolkit 是可选依赖，未安装时跳过")
    def test_cli_bindings_send_newline_and_steer(self):
        from prompt_toolkit.keys import Keys
        bindings = local_chat.cli_key_bindings()
        keys = [binding.keys for binding in bindings.bindings]
        self.assertIn((Keys.Enter,), keys)
        self.assertIn((Keys.F24,), keys)
        self.assertIn((Keys.Escape, Keys.ControlJ), keys)

    def test_runtime_journal_restores_idle_session_history(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            db_path = root / "runtime.sqlite3"
            store = SQLiteRuntimeStore(db_path)
            chat = local_chat.Chat(FakeAgent(), work, None, store=store)
            session_id = chat.session_id
            events = chat.run_turn("看看目录")
            self.assertIn("answer", [event["kind"] for event in events])
            store.close()

            store = SQLiteRuntimeStore(db_path)
            try:
                resumed = local_chat.Chat(FakeAgent(), work, None, store=store,
                                          session_id=session_id)
                self.assertEqual(resumed.messages[1]["content"], "看看目录")
                self.assertEqual(resumed.messages[-1]["role"], "assistant")
                self.assertEqual(store.get_session(session_id)["status"], "idle")
            finally:
                store.close()

    def test_events_endpoint_returns_runtime_events(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            chat = local_chat.Chat(FakeAgent(), work, None, store=store)
            chat.run_turn("看看目录")
            server = local_chat_web.serve_background(chat, "127.0.0.1", 0)
            port = server.server_address[1]
            try:
                base = f"http://127.0.0.1:{port}/api/sessions/{chat.session_id}/events"
                data = json.loads(urllib.request.urlopen(base).read().decode("utf-8"))
                self.assertEqual(data["session_id"], chat.session_id)
                self.assertTrue(any(event["kind"] == "model_started"
                                    for event in data["events"]))
                self.assertTrue(all("created_at" in event for event in data["events"]))
                page = json.loads(urllib.request.urlopen(
                    base + "?limit=1").read().decode("utf-8"))
                self.assertEqual(len(page["events"]), 1)
                self.assertTrue(page["truncated"])
                self.assertIn("next_before", page)
            finally:
                server.shutdown()
                server.server_close()
                store.close()

    def test_trajectory_page_exposes_debug_views(self):
        for marker in ('id="traceView"', 'id="traceTimeline"', 'id="rawBody"',
                       'id="sessions"', "renderTimeline"):
            self.assertIn(marker, local_chat_web.PAGE)

    def test_durable_history_stays_raw_while_model_view_compacts(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            agent = FakeAgent()
            replies = {"count": 0}

            def llm(messages):
                agent.seen.append(json.dumps(messages, ensure_ascii=False))
                replies["count"] += 1
                if replies["count"] <= 20:
                    return '{"tool":"bash","command":"ls %d"}' % replies["count"], None
                return "done", None

            agent.llm = llm
            agent.compact_messages = compact_messages
            chat = local_chat.Chat(agent, work, None, store=store)
            try:
                chat.run_turn("long run")
                persisted = store.load_messages(chat.session_id)
                self.assertGreater(len(persisted), 40)
                self.assertFalse(any(str(message.get("content", "")).startswith(SUMMARY_PREFIX)
                                     for message in persisted))
                self.assertIn(SUMMARY_PREFIX, agent.seen[-1])
                self.assertEqual(chat.messages, persisted)
            finally:
                store.close()

    def test_session_inspection_reports_runs_and_tool_effect_records(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            try:
                chat = local_chat.Chat(FakeAgent(), work, None, store=store)
                chat.run_turn("看看目录")
                report = local_chat.inspect_runtime_session(store, chat.session_id)

                self.assertEqual(report["session"]["status"], "idle")
                self.assertEqual(len(report["runs"]), 1)
                invocation = report["runs"][0]["tool_invocations"][0]
                self.assertEqual(invocation["name"], "bash")
                self.assertEqual(invocation["state"], "result_committed")
                self.assertEqual(invocation["result"]["status"], "completed")
                self.assertIn("README.md", invocation["result"]["output_preview"])
                self.assertEqual(report["runs"][0]["approval_requests"], [])
            finally:
                store.close()

    def test_manual_reconciliation_unblocks_session_without_replaying_tool(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            agent = AmbiguousToolAgent()
            try:
                chat = local_chat.Chat(agent, work, None, store=store)
                chat.run_turn("检查远程命令结果")
                session_id = chat.session_id
                run_id = store.list_runs(session_id)[0]["run_id"]
                operation = chat.pending_reconciliations()[0]

                self.assertEqual(chat.submit("继续"), "needs_reconciliation")
                self.assertEqual(chat.steer("再试一次"), "needs_reconciliation")
                with self.assertRaises(RuntimeStoreError):
                    chat.reset()

                resumed = local_chat.Chat(
                    agent, work, None, store=store, session_id=session_id,
                    allow_needs_reconciliation=True)
                self.assertEqual(resumed.pending_reconciliations()[0]["call_id"],
                                 operation["call_id"])
                saved = resumed.reconcile_tool_call(
                    run_id, operation["call_id"], "not_executed",
                    "远端审计中没有该命令的执行记录", True, "local-user")

                self.assertEqual(saved["session_status"], "idle")
                self.assertEqual(store.get_session(session_id)["status"], "idle")
                self.assertEqual(store.list_runs(session_id)[0]["status"], "reconciled")
                self.assertEqual(len(agent.seen), 1)
                self.assertIn("Human reconciliation record", resumed.messages[-1]["content"])
                inspection = local_chat.inspect_runtime_session(store, session_id)
                result = inspection["runs"][0]["tool_invocations"][0]["result"]
                self.assertEqual(result["human_reported_outcome"], "not_executed")
                self.assertFalse(result["authoritative_receipt"])
            finally:
                store.close()

    def test_worker_preserves_queued_input_and_does_not_run_it_after_unknown_tool_effect(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            entered, release = threading.Event(), threading.Event()
            agent = AmbiguousToolAgent(entered, release)
            try:
                chat = local_chat.Chat(agent, work, None, store=store)
                self.assertEqual(chat.submit("第一条"), "started")
                self.assertTrue(entered.wait(5))
                self.assertEqual(chat.submit("已排队的后续任务"), "queued")
                release.set()
                self.assertTrue(chat.wait_until_idle(5))

                self.assertEqual(len(agent.seen), 1)
                self.assertEqual([item["text"] for item in
                                  store.pending_session_inputs(chat.session_id)],
                                 ["已排队的后续任务"])
                self.assertEqual(chat.snapshot()["queue"], ["已排队的后续任务"])
                operation = chat.pending_reconciliations()[0]
                run_id = operation["run_id"]
                chat.reconcile_tool_call(run_id, operation["call_id"], "not_executed",
                                         "检查确认该调用没有启动", True, "local-user")
                self.assertEqual(chat.snapshot()["queue"], ["已排队的后续任务"])
                self.assertEqual(len(agent.seen), 1)
            finally:
                release.set()
                store.close()

    def test_approved_tool_continuation_runs_once_without_a_second_model_call(self):
        class ApprovalAgent(FakeAgent):
            def llm(self, messages):
                self.seen.append(json.dumps(messages, ensure_ascii=False))
                return '{"tool":"submit_flag","flag":"FLAG{local}"}', None

            def parse_tool_calls(self, reply):
                if str(reply).startswith("{"):
                    return [{"tool": "submit_flag", "flag": "FLAG{local}"}]
                return []

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            agent = ApprovalAgent()
            chat = local_chat.Chat(agent, work, None, store=store)
            chat.policy = CapabilityPolicy(
                set(), approval_required={"platform.submit"}, workspace=str(work.resolve()),
                version="approval-test-v1",
                tool_capabilities={"submit_flag": ("platform.submit",)},
            )
            try:
                events = chat.run_turn("prepare the answer")
                run_id = store.list_runs(chat.session_id)[0]["run_id"]
                pending = chat.pending_approvals()
                server = local_chat_web.serve_background(chat, "127.0.0.1", 0)
                port = server.server_address[1]
                try:
                    listed = json.loads(urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/api/approvals").read().decode("utf-8"))
                    body = json.dumps({"action": "approve", "run_id": run_id,
                                       "call_id": pending[0]["call_id"]}).encode("utf-8")
                    request = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/input", data=body,
                        headers={"Content-Type": "application/json"})
                    try:
                        with urllib.request.urlopen(request) as response:
                            resumed = json.loads(response.read().decode("utf-8"))
                    except urllib.error.HTTPError as exc:
                        raise AssertionError(exc.read().decode("utf-8")) from exc
                finally:
                    server.shutdown()
                    server.server_close()

                approval = store.list_approval_requests(run_id)[0]
                session = store.get_session(chat.session_id)
            finally:
                store.close()

        self.assertTrue(any(event["kind"] == "error" and "approval" in event["text"].lower()
                            for event in events))
        self.assertEqual(len(pending), 1)
        self.assertEqual(listed[0]["arguments"], {"flag": "FLAG{local}"})
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(len(agent.seen), 1)
        self.assertEqual(approval["status"], "consumed")
        self.assertEqual(approval["approved_by"], "local-web-user")
        self.assertEqual(session["status"], "idle")
        self.assertEqual(chat.answers["chat"], "FLAG{local}")

    def test_resume_rejects_a_different_workspace(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            work_a, work_b = root / "a", root / "b"
            work_a.mkdir()
            work_b.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            try:
                first = local_chat.Chat(FakeAgent(), work_a, None, store=store)
                with self.assertRaisesRegex(RuntimeStoreError, "workspace"):
                    local_chat.Chat(FakeAgent(), work_b, None, store=store,
                                    session_id=first.session_id)
            finally:
                store.close()

    def test_session_snapshot_is_secret_free_and_rejects_changed_model_config(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            env = {
                "LLM_MODEL": "snapshot-model",
                "LLM_BASE_URL": "https://gateway.invalid/v1?token=url-secret",
                "LLM_API_KEY": "api-key-secret",
            }
            try:
                with mock.patch.dict(os.environ, env):
                    chat = local_chat.Chat(FakeAgent(), work, None, store=store)
                    metadata = store.get_session(chat.session_id)["metadata"]
                    snapshot = metadata["runtime_spec"]
                    self.assertEqual(snapshot["domain"], "ctf")
                    self.assertEqual(snapshot["model_config_id"], "snapshot-model")
                    self.assertEqual(snapshot["execution_profile"], "local")
                    self.assertEqual(snapshot["capabilities"], sorted(chat.policy.capabilities))
                    self.assertNotIn("url-secret", json.dumps(metadata))
                    self.assertNotIn("api-key-secret", json.dumps(metadata))
                    self.assertNotIn("gateway.invalid", json.dumps(metadata))

                    local_chat.Chat(FakeAgent(), work, None, store=store,
                                    session_id=chat.session_id)
                    with mock.patch.dict(os.environ, {"LLM_MODEL": "different-model"}):
                        with self.assertRaisesRegex(RuntimeStoreError,
                                                    "runtime specification"):
                            local_chat.Chat(FakeAgent(), work, None, store=store,
                                            session_id=chat.session_id)
            finally:
                store.close()

    def test_session_snapshot_binds_the_configured_context_window(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            try:
                chat = local_chat.Chat(
                    FakeAgent(), work, None, context_window_tokens=4096, store=store)
                metadata = store.get_session(chat.session_id)["metadata"]
                self.assertEqual(metadata["runtime_spec"]["context_window_tokens"], 4096)
                with self.assertRaisesRegex(RuntimeStoreError, "runtime specification"):
                    local_chat.Chat(
                        FakeAgent(), work, None, context_window_tokens=8192,
                        store=store, session_id=chat.session_id)
            finally:
                store.close()

    def test_resume_accepts_legacy_metadata_without_a_runtime_spec(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            try:
                template = local_chat.Chat(FakeAgent(), work, None)
                metadata = template._session_metadata()
                metadata.pop("runtime_spec")
                store.create_session("legacy-session", metadata, template.messages)

                resumed = local_chat.Chat(FakeAgent(), work, None, store=store,
                                          session_id="legacy-session")

                self.assertEqual(resumed.session_id, "legacy-session")
                self.assertEqual(store.get_session("legacy-session")["status"], "idle")
            finally:
                store.close()

class BashBatchTests(unittest.TestCase):
    """Independent probes run in one bash_batch call instead of separate turns."""

    def test_bash_batch_dispatches_each_labeled_command(self):
        chat = local_chat.Chat(FakeAgent(), Path("."), None)
        output = chat.execute({"tool": "bash_batch", "commands": [
            {"command": "id", "label": "one"},
            {"command": "hostname", "label": "two"},
        ]})
        self.assertIn("=== [one] id ===", output)
        self.assertIn("=== [two] hostname ===", output)

    def test_bash_batch_blocks_a_stale_benchmark_token(self):
        chat = local_chat.Chat(FakeAgent(), Path("."), None)
        current = "a" * 32
        stale = "b" * 32
        with mock.patch.dict(os.environ, {"BENCHMARK_TOKEN": current}):
            output = chat.execute({"tool": "bash_batch", "commands": [
                {"command": f'curl -H "BENCHMARK_TOKEN: {stale}" http://x',
                 "label": "probe"},
            ]})
        self.assertIn("stale BENCHMARK_TOKEN", output)

    def test_batch_entries_and_blocks_align_by_position(self):
        entries = local_chat.batch_entries({"commands": [
            {"command": "id", "label": "one"}, "hostname"]})
        self.assertEqual(entries, [("one", "id"), ("cmd2", "hostname")])
        blocks = local_chat.batch_blocks(
            "=== [one] id ===\nuid=0\n\n=== [cmd2] hostname ===\nbox")
        self.assertEqual(len(blocks), 2)
        self.assertIn("uid=0", blocks[0])
        self.assertIn("box", blocks[1])


class EvidenceLedgerTests(unittest.TestCase):
    """Finished tools leave an on-disk index line that compaction never touches."""

    def test_finished_tool_call_appends_an_index_line(self):
        class LedgerAgent(FakeAgent):
            def __init__(self):
                super().__init__()
                self.calls = 0

            def llm(self, messages):
                self.calls += 1
                self.seen.append(json.dumps(messages, ensure_ascii=False))
                if self.calls == 1:
                    return '{"tool":"bash","command":"curl -sS http://target/"}', None
                return "完成", None

            def parse_tool_calls(self, reply):
                if str(reply).startswith("{"):
                    return [json.loads(reply)]
                return []

            def run_bash(self, command, timeout=60):
                return "HTTP/1.1 200 OK FLAG{abc12345}"

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            try:
                chat = local_chat.Chat(LedgerAgent(), root, None, store=store)
                chat.run_turn("开始")
            finally:
                store.close()
            ledger = (root / "ledger.md").read_text(encoding="utf-8")
        self.assertIn("# Evidence ledger", ledger)
        self.assertIn("bash status=completed", ledger)
        self.assertIn("flags=FLAG{abc12345}", ledger)
        self.assertIn("curl -sS http://target/", ledger)

    def test_ledger_tags_the_challenge_named_in_the_command(self):
        with tempfile.TemporaryDirectory() as temporary:
            local_chat.append_ledger_entry(
                Path(temporary), tool="bash",
                command="curl -sS http://10.0.0.2:3000 c-07", status="completed",
                output="ok")
            ledger = (Path(temporary) / "ledger.md").read_text(encoding="utf-8")
        self.assertIn("[c-07]", ledger)

    def test_batch_appends_one_ledger_line_per_command(self):
        class BatchAgent(FakeAgent):
            def __init__(self):
                super().__init__()
                self.calls = 0

            def llm(self, messages):
                self.calls += 1
                self.seen.append(json.dumps(messages, ensure_ascii=False))
                if self.calls == 1:
                    return json.dumps({"tool": "bash_batch", "commands": [
                        {"command": "id", "label": "one"},
                        {"command": "hostname", "label": "two"},
                    ]}), None
                return "完成", None

            def parse_tool_calls(self, reply):
                if str(reply).startswith("{"):
                    return [json.loads(reply)]
                return []

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            try:
                chat = local_chat.Chat(BatchAgent(), root, None, store=store)
                chat.run_turn("开始")
            finally:
                store.close()
            ledger = (root / "ledger.md").read_text(encoding="utf-8")
        self.assertEqual(ledger.count("bash_batch status=completed"), 2)
        self.assertIn(":: id ::", ledger)
        self.assertIn(":: hostname ::", ledger)


class RunProgressGuardTests(unittest.TestCase):
    """A stalled run asks the model to step back; it does not stop on a counter."""

    def test_repeated_tool_call_and_result_asks_for_reflection(self):
        guard = local_chat.RunProgressGuard(notes_digest=lambda: "")
        for _ in range(local_chat.REPEATED_TOOL_LIMIT - 1):
            self.assertEqual(
                guard.observe("bash", {"command": "curl submit"}, "same"), "")
        reason = guard.observe("bash", {"command": "curl submit"}, "same")
        self.assertIn("same tool call", reason)

    def test_repeated_reflection_fires_once_per_signature(self):
        guard = local_chat.RunProgressGuard(notes_digest=lambda: "")
        for _ in range(local_chat.REPEATED_TOOL_LIMIT):
            guard.observe("bash", {"command": "curl submit"}, "same")
        self.assertEqual(
            guard.observe("bash", {"command": "curl submit"}, "same"), "")

    def test_new_flag_resets_the_no_progress_counter(self):
        guard = local_chat.RunProgressGuard(
            notes_digest=lambda: "", no_progress_limit=3)
        self.assertEqual(guard.observe("bash", {"command": "a"}, "out-a"), "")
        self.assertEqual(guard.observe("bash", {"command": "b"}, "out-b"), "")
        self.assertEqual(
            guard.observe("bash", {"command": "c"},
                          "flag{0123456789abcdef}"), "")
        self.assertEqual(guard.observe("bash", {"command": "d"}, "out-d"), "")
        self.assertEqual(guard.observe("bash", {"command": "e"}, "out-e"), "")
        reason = guard.observe("bash", {"command": "f"}, "out-f")
        self.assertIn("no new flag", reason)

    def test_no_progress_reflection_resets_the_counter(self):
        guard = local_chat.RunProgressGuard(
            notes_digest=lambda: "", no_progress_limit=2)
        self.assertEqual(guard.observe("bash", {"command": "a"}, "out-a"), "")
        reason = guard.observe("bash", {"command": "b"}, "out-b")
        self.assertIn("no new flag", reason)
        self.assertEqual(guard.observe("bash", {"command": "c"}, "out-c"), "")

    def test_reflection_is_injected_as_a_steer(self):
        chat = local_chat.Chat(FakeAgent(), Path("."), None)
        adapter = local_chat.LocalChatTaskAdapter(
            chat, "x", None, None, None, "request",
            {"role": "user", "content": "x"})
        adapter._reflect("a test reason")
        with chat._lock:
            self.assertEqual(len(chat._steers), 1)
            message = chat._steers[0][1]
        self.assertIn("a test reason", message)
        self.assertIn("Step back", message)

    def test_notes_change_resets_the_no_progress_counter(self):
        notes = {"value": "a"}
        guard = local_chat.RunProgressGuard(
            notes_digest=lambda: notes["value"], no_progress_limit=3)
        self.assertEqual(guard.observe("read_file", {"path": "a"}, "one"), "")
        self.assertEqual(guard.observe("read_file", {"path": "b"}, "two"), "")
        notes["value"] = "b"
        self.assertEqual(guard.observe("read_file", {"path": "c"}, "three"), "")
        self.assertEqual(guard.observe("read_file", {"path": "d"}, "four"), "")
        self.assertEqual(guard.observe("read_file", {"path": "e"}, "five"), "")
        reason = guard.observe("read_file", {"path": "f"}, "six")
        self.assertIn("no new flag", reason)

    def test_successful_file_write_is_progress(self):
        guard = local_chat.RunProgressGuard(
            notes_digest=lambda: "", no_progress_limit=1)
        self.assertEqual(
            guard.observe("write_file", {"path": "exploit.py"}, "written"), "")

    def test_duplicate_submission_is_not_progress(self):
        guard = local_chat.RunProgressGuard(
            notes_digest=lambda: "", no_progress_limit=1)
        command = "curl -X POST https://tsecbench.test/openapi/v1/challenges/submit"
        output = '{"code":"duplicate","message":"already correctly submitted"}'
        reason = guard.observe("bash", {"command": command}, output)
        self.assertIn("no new flag", reason)

    def test_benchmark_task_end_detection(self):
        command = ("curl -s -X POST "
                   "https://tsecbench.test/openapi/v1/challenges/submit "
                   "-d '{\"unique_code\":\"c-01\"}'")
        self.assertTrue(local_chat.benchmark_task_ended(
            command, '{"code":"invalid_state","message":"task task_123 already finished"}'))
        self.assertFalse(local_chat.benchmark_task_ended(
            command, '{"code":"invalid_state","message":"challenge is not running"}'))
        self.assertFalse(local_chat.benchmark_task_ended(
            command,
            '{"code":"invalid_state","message":"max active challenge instances reached"}'))
        self.assertFalse(local_chat.benchmark_task_ended(
            command, '{"code":"success"}'))
        self.assertFalse(local_chat.benchmark_task_ended(
            "curl https://example.test/page",
            '{"code":"invalid_state","message":"task task_123 already finished"}'))


if __name__ == "__main__":
    unittest.main()
