"""Web console smoke tests: page, session run, HTTP chat round-trip."""
from __future__ import annotations

import csv
import io
import json
import os
import re
import shutil
import subprocess
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from oi_core.contracts import ModelRequestContext, ModelResponse, ToolCall
from oi_core.errors import ModelRequestError

from harness.tools.web_chat.model import OpenAIChatAdapter
from harness.tools.web_chat.page import PAGE
from harness.tools.web_chat.server import (STATE_TOOL_PREVIEW_CHARS, ChatSession,
                                   serve)
from harness.tools.web_chat.tools import WebToolExecutor, _decode, _bash_executable


class FakeModel:
    output_token_limit = 4096

    def __init__(self, text: str = "你好，我是内核。") -> None:
        self.text = text
        self.calls = 0

    def complete(self, messages):
        return self._response()

    def complete_with_context(self, messages, request_context):
        return self._response()

    def _response(self) -> ModelResponse:
        self.calls += 1
        return ModelResponse(text=self.text,
                             history_items=({"role": "assistant", "content": self.text},))

    def estimate_request_tokens(self, messages, output_tokens: int = 0) -> int:
        return 16

    def format_tool_results(self, results):
        return []


class FakeExecutor:
    def execute(self, call):
        return "ok"


def _wait_idle(session: ChatSession, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not session.busy:
            return
        time.sleep(0.01)
    raise AssertionError("session did not become idle")


def _tasklist_pids(image_name: str) -> set[int]:
    result = subprocess.run(
        ["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/FO", "CSV", "/NH"],
        capture_output=True, text=True, timeout=5, check=False,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"tasklist exited {result.returncode}: {result.stderr or result.stdout}"
        )
    return {
        int(row[1])
        for row in csv.reader(io.StringIO(result.stdout))
        if len(row) > 1 and row[0].casefold() == image_name.casefold()
        and row[1].isdigit()
    }


class ScriptedStream(OpenAIChatAdapter):
    def __init__(self) -> None:
        super().__init__(stream=True, base_url="http://unused", model="fake")
        self.deltas: list[tuple[str, str]] = []

    def _stream_chunks(self, payload, cancel_event=None, attempt_guard=None):
        yield {"choices": [{"delta": {"reasoning_content": "think "}}]}
        yield {"choices": [{"delta": {"content": "he"}}]}
        yield {"choices": [{"delta": {"content": "llo"}, "finish_reason": "stop"}]}
        yield {"usage": {"prompt_tokens": 10, "completion_tokens": 3}}


class FakeToolModel(FakeModel):
    """First response asks for one bash call, later responses answer in text."""

    def __init__(self) -> None:
        super().__init__("done")
        self.step = 0

    def _response(self) -> ModelResponse:
        self.calls += 1
        if self.step == 0:
            self.step = 1
            call = ToolCall("c1", "bash", {"command": "echo hi"})
            return ModelResponse(
                text="", tool_calls=(call,),
                history_items=({"role": "assistant", "content": "", "tool_calls": [
                    {"id": "c1", "type": "function",
                     "function": {"name": "bash", "arguments": "{\"command\":\"echo hi\"}"}}]},),
                finish_reason="tool_calls")
        return super()._response()


class PageScriptTests(unittest.TestCase):
    def test_page_script_is_valid_javascript(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        match = re.search(r"<script>(.*?)</script>", PAGE, re.S)
        self.assertIsNotNone(match)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "page.js"
            path.write_text(match.group(1), encoding="utf-8")
            result = subprocess.run([node, "--check", str(path)],
                                    capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr[:800])


class PageTests(unittest.TestCase):
    def test_page_has_chat_events_logs_and_sse(self):
        for marker in ("事件", "日志", "发送", "EventSource", "/api/chat", "思考过程",
                       'id="target-btn"', 'id="view-tabs"', "/api/subagent/cancel",
                       "session-path", "sessionCopyText", "复制 session"):
            self.assertIn(marker, PAGE)

    def test_page_has_stop_button_header_run_time_and_folding(self):
        for marker in ("/api/stop", "last-run", "上次运行", "已深度思考",
                       "展开全部", "clampBubble", "工作过程", "finishActivity"):
            self.assertIn(marker, PAGE)

    def test_page_has_trajectory_tab(self):
        for marker in ("轨迹", "/api/trajectory", "trajectoryRefresh",
                       "trajectoryOnKernelEvent", "Step "):
            self.assertIn(marker, PAGE)

    def test_page_has_queue_and_steer_controls(self):
        for marker in ("queue-dock", "/api/queue", "steerLastQueued",
                       "queue_updated", "steer_injected", "Ctrl+Enter Steer",
                       "/api/queue/start", "继续", "recovery",
                       "/api/session/recover", "/api/session/reconcile",
                       "reconcile-modal"):
            self.assertIn(marker, PAGE)


class SessionTests(unittest.TestCase):
    def test_one_turn_appends_assistant_and_emits_events(self):
        with TemporaryDirectory() as tmp:
            model = FakeModel()
            session = ChatSession(Path(tmp), adapter=model, executor=FakeExecutor())
            try:
                self.assertTrue(session.start_run("hello"))
                _wait_idle(session)

                self.assertEqual(model.calls, 1)
                roles = [message["role"] for message in session.messages]
                self.assertEqual(roles, ["system", "user", "assistant"])
                self.assertEqual(session.messages[-1]["content"], "你好，我是内核。")

                kinds = [event["kind"] for event in session.hub.snapshot()]
                for expected in ("user_message", "run_started", "model_response",
                                 "run_finished"):
                    self.assertIn(expected, kinds)
                finished = [event for event in session.hub.snapshot()
                            if event["kind"] == "run_finished"][-1]
                self.assertEqual(finished["status"], "completed")
            finally:
                session.close()

    def test_subagent_cancel_without_a_dispatch_returns_false(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(), executor=FakeExecutor())
            try:
                self.assertFalse(session.cancel_subagent("ghost"))
                self.assertEqual(session.snapshot()["subagents"], [])
            finally:
                session.close()

    def test_intent_arbitration_configuration_reaches_the_runtime(self):
        class Judge:
            def arbitrate(self, evidence):
                return None

        with TemporaryDirectory() as tmp:
            judge = Judge()
            session = ChatSession(
                Path(tmp), adapter=FakeModel(), executor=FakeExecutor(),
                intent_arbitrator=judge, max_arbitrations=2)
            try:
                runtime = session._runtime([])
                self.assertIs(runtime._intent_arbitrator, judge)
                self.assertEqual(runtime._max_arbitrations, 2)
            finally:
                session.close()

    def test_second_message_is_rejected_while_busy(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(), executor=FakeExecutor())
            try:
                session.busy = True
                self.assertFalse(session.start_run("again"))
            finally:
                session.close()


class HistoryPreviewTests(unittest.TestCase):
    def test_preview_starts_at_a_user_turn_and_trims_tool_text(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(), executor=FakeExecutor())
            try:
                session.messages = [
                    {"role": "system", "content": "s"},
                    {"role": "user", "content": "the prompt"},
                ]
                for index in range(60):
                    session.messages.append({
                        "role": "assistant", "content": "",
                        "tool_calls": [{"id": f"c{index}", "type": "function",
                                        "function": {"name": "bash",
                                                     "arguments": "{}"}}]})
                    session.messages.append({
                        "role": "tool", "tool_call_id": f"c{index}",
                        "content": "x" * 1000})
                session.messages.append({"role": "assistant", "content": "final"})

                preview = session.snapshot()["messages"]

                self.assertEqual(preview[0]["role"], "user")
                self.assertEqual(preview[0]["content"], "the prompt")
                tool = next(item for item in preview if item["role"] == "tool")
                self.assertLessEqual(len(tool["content"]),
                                     STATE_TOOL_PREVIEW_CHARS + 20)
                self.assertIn("预览已截断", tool["content"])
                self.assertEqual(session.snapshot()["message_count"],
                                 len(session.messages))
            finally:
                session.close()


class ToolSchemaTests(unittest.TestCase):
    def test_bash_timeout_is_declared_as_integer(self):
        from oi_core.tools import TOOL_SPECS
        from harness.tools.web_chat.model import tool_schemas

        schema = {item["function"]["name"]: item for item in tool_schemas(TOOL_SPECS)}
        properties = schema["bash"]["function"]["parameters"]["properties"]

        self.assertEqual(properties["timeout"]["type"], "integer")
        self.assertIn("1-300", properties["timeout"]["description"])
        self.assertEqual(properties["command"]["type"], "string")


class BashToolTests(unittest.TestCase):
    def _run(self, command: str):
        with TemporaryDirectory() as tmp:
            executor = WebToolExecutor(Path(tmp))
            return executor.execute(ToolCall("c1", "bash", {"command": command}))

    def test_runs_posix_syntax_instead_of_cmd(self):
        if os.name == "nt" and _bash_executable() is None:
            self.skipTest("no bash installed, cannot verify POSIX semantics")
        result = self._run('for i in 1 2; do echo "$i"; done')
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.output.strip(), "1\n2")

    def test_single_quotes_are_shell_quotes(self):
        if os.name == "nt" and _bash_executable() is None:
            self.skipTest("no bash installed, cannot verify POSIX semantics")
        result = self._run("echo 'hello world'")
        self.assertEqual(result.output.strip(), "hello world")

    def test_gbk_output_is_decoded(self):
        self.assertEqual(_decode("中文".encode("gbk")), "中文")

    def test_timeout_kills_child_processes(self):
        if os.name == "nt" and _bash_executable() is None:
            self.skipTest("no bash installed, cannot verify POSIX semantics")
        with TemporaryDirectory() as tmp:
            executor = WebToolExecutor(Path(tmp))
            existing_sleep_pids = _tasklist_pids("sleep.exe") if os.name == "nt" else set()
            result = executor.execute(ToolCall("c1", "bash", {
                "command": "(sleep 1.2; echo leaked > leaked.txt) & sleep 10",
                "timeout": 1}))
            self.assertEqual(result.status, "failed")
            self.assertIn("timeout", result.error)
            if os.name == "nt":
                remaining_sleep_pids = _tasklist_pids("sleep.exe") - existing_sleep_pids
                self.assertFalse(
                    remaining_sleep_pids,
                    "execute returned while new sleep.exe processes were alive; "
                    f"tasklist PIDs: {sorted(remaining_sleep_pids)}",
                )
            time.sleep(1.4)
            self.assertFalse((Path(tmp) / "leaked.txt").exists())

    @unittest.skipUnless(os.name == "nt", "Windows process jobs only")
    def test_bash_fails_closed_when_windows_job_attach_fails(self):
        with TemporaryDirectory() as tmp:
            executor = WebToolExecutor(Path(tmp))
            with patch("harness.tools.web_chat.tools.WindowsProcessJob.attach", return_value=None):
                result = executor.execute(ToolCall("c1", "bash", {
                    "command": "echo started > started.txt",
                    "timeout": 1,
                }))

            self.assertEqual(result.status, "failed")
            self.assertIn("unable to attach Windows process cleanup job", result.error)
            self.assertFalse((Path(tmp) / "started.txt").exists())

    @unittest.skipUnless(os.name == "nt", "Windows process jobs only")
    def test_bash_closes_windows_job_after_normal_shell_exit(self):
        with TemporaryDirectory() as tmp:
            existing_sleep_pids = _tasklist_pids("sleep.exe")
            executor = WebToolExecutor(Path(tmp))
            result = executor.execute(ToolCall("c1", "bash", {
                "command": "(sleep 10) & sleep 0.2; echo complete",
                "timeout": 3,
            }))
            remaining_sleep_pids = _tasklist_pids("sleep.exe") - existing_sleep_pids

            self.assertEqual(result.status, "completed", result.error)
            self.assertEqual(result.output.strip(), "complete")
            self.assertFalse(
                remaining_sleep_pids,
                "normal shell exit left sleep.exe processes alive; "
                f"tasklist PIDs: {sorted(remaining_sleep_pids)}",
            )

    @unittest.skipUnless(os.name == "nt", "Windows process jobs only")
    def test_bash_exception_closes_windows_job(self):
        with TemporaryDirectory() as tmp:
            started_path = Path(tmp) / "started.txt"
            existing_sleep_pids = _tasklist_pids("sleep.exe")
            executor = WebToolExecutor(Path(tmp))

            class RaiseAfterChildStarts:
                def is_set(self):
                    if started_path.exists():
                        raise RuntimeError("cancel check failed")
                    return False

            result = executor.execute_with_cancel(ToolCall("c1", "bash", {
                "command": "sleep 10 & echo started > started.txt; wait",
                "timeout": 3,
            }), RaiseAfterChildStarts())
            remaining_sleep_pids = _tasklist_pids("sleep.exe") - existing_sleep_pids

            self.assertEqual(result.status, "failed")
            self.assertIn("cancel check failed", result.error)
            self.assertTrue(started_path.exists())
            self.assertFalse(
                remaining_sleep_pids,
                "exception path left sleep.exe processes alive; "
                f"tasklist PIDs: {sorted(remaining_sleep_pids)}",
            )

    def test_execute_with_cancel_kills_a_running_command(self):
        if os.name == "nt" and _bash_executable() is None:
            self.skipTest("no bash installed, cannot verify POSIX semantics")

        class CancelAfter:
            def __init__(self, seconds):
                self.deadline = time.monotonic() + seconds

            def is_set(self):
                return time.monotonic() >= self.deadline

        with TemporaryDirectory() as tmp:
            existing_sleep_pids = _tasklist_pids("sleep.exe") if os.name == "nt" else set()
            executor = WebToolExecutor(Path(tmp))
            started = time.monotonic()
            result = executor.execute_with_cancel(
                ToolCall("c1", "bash", {"command": "sleep 10"}),
                CancelAfter(0.3))
            elapsed = time.monotonic() - started

            self.assertEqual(result.status, "cancelled")
            self.assertLess(elapsed, 3.0)
            if os.name == "nt":
                remaining_sleep_pids = _tasklist_pids("sleep.exe") - existing_sleep_pids
                self.assertFalse(
                    remaining_sleep_pids,
                    "cancel path left sleep.exe processes alive; "
                    f"tasklist PIDs: {sorted(remaining_sleep_pids)}",
                )


class ToolEventTests(unittest.TestCase):
    def test_tool_started_creates_a_card_event(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeToolModel(),
                                  executor=FakeExecutor(), approval=False)
            try:
                session.start_run("run echo")
                _wait_idle(session)

                events = session.hub.snapshot()
                calls = [event for event in events if event["kind"] == "tool_call"]
                self.assertTrue(calls)
                self.assertEqual(calls[0]["name"], "bash")
                self.assertIn("echo hi", str(calls[0]["arguments"]))
                completed = [event for event in events
                             if event["kind"] == "kernel_event"
                             and event.get("event_kind") == "tool_completed"]
                self.assertTrue(completed)
                self.assertEqual(completed[0]["payload"]["output_preview"], "ok")
                responses = [event for event in events
                             if event["kind"] == "model_response"]
                self.assertEqual(responses[0]["tool_calls"], 1)
                self.assertEqual(responses[-1]["tool_calls"], 0)
            finally:
                session.close()


class StopTests(unittest.TestCase):
    def test_stop_cancels_the_active_run(self):
        class SlowModel(FakeModel):
            def complete_with_context(self, messages, request_context):
                time.sleep(0.3)
                return self._response()

        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=SlowModel(),
                                  executor=FakeExecutor())
            try:
                self.assertTrue(session.start_run("hello"))
                time.sleep(0.05)
                outcome = session.stop_run()

                self.assertTrue(outcome.get("ok"))
                self.assertEqual(session.status, "cancelling")
                _wait_idle(session)
                self.assertEqual(session.status, "cancelled")
            finally:
                session.close()

    def test_stop_interrupts_the_model_adapter(self):
        class BlockingModel(FakeModel):
            def __init__(self):
                super().__init__()
                self.interrupted = False
                self.release = threading.Event()

            def complete_with_context(self, messages, request_context):
                self.calls += 1
                self.release.wait(3)
                return self._response()

            def interrupt(self):
                self.interrupted = True
                self.release.set()
                return True

        with TemporaryDirectory() as tmp:
            model = BlockingModel()
            session = ChatSession(Path(tmp), adapter=model,
                                  executor=FakeExecutor())
            try:
                self.assertTrue(session.start_run("hello"))
                time.sleep(0.05)
                self.assertTrue(session.stop_run().get("ok"))
                self.assertTrue(model.interrupted)
                _wait_idle(session)
                self.assertEqual(session.status, "cancelled")
            finally:
                session.close()

    def test_stop_without_a_run_is_rejected(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(),
                                  executor=FakeExecutor())
            try:
                self.assertFalse(session.stop_run().get("ok"))
            finally:
                session.close()


class StreamInterruptTests(unittest.TestCase):
    def test_interrupt_unblocks_a_stalled_stream(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class StallHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(
                    b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n')
                self.wfile.flush()
                time.sleep(5)

            def log_message(self, *args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), StallHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        adapter = OpenAIChatAdapter(
            base_url=f"http://127.0.0.1:{server.server_address[1]}/v1",
            model="fake", stream=True, timeout=10)
        cancel = threading.Event()
        errors = []

        def consume():
            try:
                adapter.complete_with_context(
                    [{"role": "user", "content": "x"}],
                    ModelRequestContext(cancel, None))
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=consume, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 3
            while adapter._active_response is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertIsNotNone(adapter._active_response)

            cancel.set()
            started = time.monotonic()
            self.assertTrue(adapter.interrupt())
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertLess(time.monotonic() - started, 2.0)
        finally:
            server.shutdown()
            server.server_close()


class StreamingTests(unittest.TestCase):
    def test_streamed_deltas_assemble_one_response(self):
        adapter = ScriptedStream()
        response = adapter._complete([{"role": "user", "content": "x"}], None)

        self.assertEqual(response.text, "hello")
        self.assertEqual(response.reasoning, "think ")
        self.assertEqual(response.finish_reason, "stop")
        self.assertEqual(response.input_tokens, 10)
        self.assertEqual(response.output_tokens, 3)
        self.assertTrue(response.metrics["stream"])
        self.assertTrue(adapter.last_streamed)

    def test_request_context_effort_reaches_the_payload(self):
        adapter = ScriptedStream()
        adapter.captured = {}

        def capture(payload, cancel_event=None):
            adapter.captured = dict(payload)
            yield {"choices": [{"delta": {"content": "x"}, "finish_reason": "stop"}]}
            yield {"usage": {"prompt_tokens": 1, "completion_tokens": 1}}

        adapter._stream_chunks = capture
        context = ModelRequestContext(None, None, reasoning_effort="high")
        adapter.complete_with_context([{"role": "user", "content": "x"}], context)

        self.assertEqual(adapter.captured.get("reasoning_effort"), "high")

    def test_auto_effort_is_not_sent(self):
        adapter = ScriptedStream()
        adapter.reasoning_effort = "auto"
        adapter.captured = {}

        def stream(payload, cancel_event=None):
            adapter.captured = dict(payload)
            yield {"choices": [{"delta": {"content": "x"}, "finish_reason": "stop"}]}
            yield {"usage": {}}

        adapter._stream_chunks = stream
        adapter.complete([{"role": "user", "content": "x"}])

        self.assertNotIn("reasoning_effort", adapter.captured)

    def test_delta_callback_sees_reasoning_and_content(self):
        adapter = ScriptedStream()
        adapter.on_delta = lambda stream, text: adapter.deltas.append((stream, text))
        adapter._complete([{"role": "user", "content": "x"}], None)

        self.assertEqual(adapter.deltas,
                         [("reasoning", "think "), ("content", "he"), ("content", "llo")])

    def test_interrupt_closes_the_active_response(self):
        class StubResponse:
            closed = False

            def close(self):
                self.closed = True

        adapter = ScriptedStream()
        response = StubResponse()
        adapter._active_response = response

        self.assertTrue(adapter.interrupt())
        self.assertTrue(response.closed)
        self.assertFalse(adapter.interrupt())

    def test_cancel_stops_a_stream_between_chunks(self):
        adapter = ScriptedStream()
        cancel = threading.Event()

        def chunks(payload, cancel_event=None):
            yield {"choices": [{"delta": {"content": "a"}}]}
            cancel.set()
            yield {"choices": [{"delta": {"content": "b"}}]}

        adapter._stream_chunks = chunks
        context = ModelRequestContext(cancel, None)
        with self.assertRaises(ModelRequestError):
            adapter.complete_with_context([{"role": "user", "content": "x"}], context)


class JournalTests(unittest.TestCase):
    def test_last_run_survives_a_new_session_object(self):
        with TemporaryDirectory() as tmp:
            first = ChatSession(Path(tmp), adapter=FakeModel(), executor=FakeExecutor())
            try:
                first.start_run("hello")
                _wait_idle(first)
                self.assertEqual(first.snapshot()["last_run"]["status"], "completed")
            finally:
                first.close()

            second = ChatSession(Path(tmp), adapter=FakeModel(), executor=FakeExecutor())
            try:
                last = second.snapshot()["last_run"]
                self.assertEqual(last["status"], "completed")
                self.assertIsNotNone(last["seconds"])
            finally:
                second.close()

    def test_messages_survive_a_new_session_object(self):
        with TemporaryDirectory() as tmp:
            first = ChatSession(Path(tmp), adapter=FakeModel(), executor=FakeExecutor())
            try:
                first.start_run("hello")
                _wait_idle(first)
            finally:
                first.close()

            second = ChatSession(Path(tmp), adapter=FakeModel(), executor=FakeExecutor())
            try:
                roles = [message["role"] for message in second.messages]
                self.assertEqual(roles, ["system", "user", "assistant"])
                self.assertTrue((Path(tmp) / "journal" / "events.jsonl").is_file())
            finally:
                second.close()


class ApprovalTests(unittest.TestCase):
    def test_bash_stops_for_approval_and_approve_executes_once(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeToolModel(),
                                  executor=FakeExecutor())
            try:
                session.start_run("run echo")
                _wait_idle(session)

                self.assertEqual(session.status, "waiting_approval")
                self.assertEqual(len(session.pending_approvals), 1)
                pending = session.pending_approvals[0]
                self.assertEqual(pending["tool_name"], "bash")

                outcome = session.approve(pending["run_id"], pending["call_id"])

                self.assertTrue(outcome.get("ok"))
                self.assertEqual(session.status, "completed")
                self.assertEqual(session.pending_approvals, [])
            finally:
                session.close()

    def test_settings_change_reasoning_effort(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(), executor=FakeExecutor())
            try:
                self.assertEqual(session.set_settings({"reasoning_effort": "high"}),
                                 {"ok": True, "reasoning_effort": "high"})
                self.assertIn("reasoning_effort",
                              session.set_settings({"reasoning_effort": "bogus"}).get("error", ""))
            finally:
                session.close()


class QueueTests(unittest.TestCase):
    def test_queue_edit_take_and_remove(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(),
                                  executor=FakeExecutor())
            try:
                item = session.enqueue("later")["item"]
                self.assertEqual(session.queue_snapshot()["queue"][0]["text"], "later")
                edited = session.edit_queued(item["id"], "edited")
                self.assertTrue(edited["ok"])
                taken = session.take_queued(item["id"])
                self.assertTrue(taken["ok"])
                self.assertEqual(taken["item"]["text"], "edited")
                self.assertEqual(session.queue_snapshot()["queue"], [])
                self.assertFalse(session.remove_queued(item["id"])["ok"])
            finally:
                session.close()

    def test_steers_are_spliced_before_the_next_model_request(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(),
                                  executor=FakeExecutor())
            try:
                session.add_steer("go left")
                messages = []
                session._splice_steers(messages)
                self.assertEqual(messages[-1],
                                 {"role": "user", "content": "go left"})
                self.assertIn({"role": "user", "content": "go left"},
                              session.messages)
                self.assertEqual(session.queue_snapshot()["steers"], [])
            finally:
                session.close()

    def test_queued_message_starts_after_the_current_run(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel("ok"),
                                  executor=FakeExecutor())
            try:
                queued = session.enqueue("second")["item"]
                session.start_run("first")
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if not session.busy and not session.queue_snapshot()["queue"]:
                        break
                    time.sleep(0.01)
                self.assertFalse(session.busy)
                self.assertEqual(session.queue_snapshot()["queue"], [])
                contents = [message.get("content") for message in session.messages
                            if message.get("role") == "user"]
                self.assertIn("first", contents)
                self.assertIn("second", contents)
                saved = session.store.get_session_input(
                    session.session_id, queued["id"])
                self.assertEqual(saved["status"], "consumed")
            finally:
                session.close()

    def test_queue_state_reflects_busy_and_ready(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel("ok"),
                                  executor=FakeExecutor())
            try:
                self.assertFalse(session.queue_state()["can_start"])
                item = session.enqueue("later")["item"]
                self.assertTrue(session.queue_state()["can_start"])
                self.assertTrue(session.snapshot()["queue_state"]["can_start"])

                session.busy = True
                try:
                    paused = session.start_next_queued()
                finally:
                    session.busy = False
                self.assertFalse(paused["ok"])
                self.assertEqual(paused["queue_state"]["code"], "running")
                self.assertEqual(session.queue_snapshot()["queue"][0]["id"],
                                 item["id"])

                self.assertTrue(session.start_next_queued()["ok"])
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if not session.busy and not session.queue_snapshot()["queue"]:
                        break
                    time.sleep(0.01)
                self.assertFalse(session.busy)
                self.assertEqual(session.queue_snapshot()["queue"], [])
            finally:
                session.close()

    def test_recover_session_resets_interrupted_and_releases_queue(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(),
                                  executor=FakeExecutor())
            try:
                session.store.begin_run(
                    session.session_id, "r1",
                    [{"role": "user", "content": "go"}])
                session.enqueue("later")
                session.store._leases.release(session.session_id)
                session.store.recover_interrupted(session.session_id)

                state = session.recovery_state()
                self.assertEqual(state["kind"], "interrupted")
                self.assertTrue(state["can_recover"])

                result = session.recover_session()
                self.assertTrue(result["ok"])
                self.assertEqual(
                    session.store.get_session(session.session_id)["status"],
                    "idle")
                self.assertTrue(result["queue_state"]["can_start"])
            finally:
                session.close()

    def test_reconcile_session_resolves_unknown_call(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(),
                                  executor=FakeExecutor())
            try:
                sid = session.session_id
                session.store.begin_run(sid, "r1")
                call = ToolCall("c1", "bash", {"command": "echo hi"})
                session.store.commit_model_response(
                    sid, "r1", "t1",
                    ModelResponse(tool_calls=(call,),
                                  history_items=({"role": "assistant"},)))
                session.store.start_tool_calls("r1", [call])
                session.store._leases.release(sid)
                session.store.recover_interrupted(sid)

                state = session.recovery_state()
                self.assertEqual(state["kind"], "needs_reconciliation")
                self.assertEqual(len(state["operations"]), 1)
                operation = state["operations"][0]
                result = session.reconcile_session(
                    operation["run_id"], operation["call_id"],
                    "completed", "checked by the console test", True)
                self.assertTrue(result["ok"])
                self.assertEqual(
                    session.store.get_session(sid)["status"], "idle")
                self.assertEqual(session.recovery_state()["kind"], "none")
            finally:
                session.close()

    def test_queue_and_steer_survive_a_new_session_instance(self):
        with TemporaryDirectory() as tmp:
            first = ChatSession(Path(tmp), adapter=FakeModel(),
                                executor=FakeExecutor())
            try:
                self.assertTrue(first.enqueue("later")["ok"])
                self.assertTrue(first.add_steer("shift")["ok"])
            finally:
                first.close()
            second = ChatSession(Path(tmp), adapter=FakeModel(),
                                 executor=FakeExecutor())
            try:
                snapshot = second.queue_snapshot()
                self.assertEqual([item["text"] for item in snapshot["queue"]],
                                 ["later"])
                self.assertEqual([item["text"] for item in snapshot["steers"]],
                                 ["shift"])
                steer_id = snapshot["steers"][0]["id"]

                started = second.start_next_queued()
                self.assertTrue(started["ok"])
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if not second.busy and not second.queue_snapshot()["queue"]:
                        break
                    time.sleep(0.01)
                self.assertFalse(second.busy)
                self.assertEqual(second.queue_snapshot()["queue"], [])
                self.assertEqual(
                    second.store.get_session_input(
                        second.session_id, steer_id)["status"],
                    "consumed")
            finally:
                second.close()


class HttpTests(unittest.TestCase):
    def test_chat_round_trip_over_http(self):
        with TemporaryDirectory() as tmp:
            model = FakeModel("pong")
            session = ChatSession(Path(tmp), adapter=model, executor=FakeExecutor())
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                page = urllib.request.urlopen(base + "/", timeout=5).read().decode("utf-8")
                self.assertIn("Oi Kernel Console", page)

                request = urllib.request.Request(
                    base + "/api/chat", method="POST",
                    data=json.dumps({"message": "ping"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"})
                accepted = json.loads(urllib.request.urlopen(request, timeout=5).read())
                self.assertTrue(accepted["accepted"])

                _wait_idle(session)
                state = json.loads(urllib.request.urlopen(base + "/api/state", timeout=5).read())
                self.assertEqual(state["status"], "completed")
                contents = [item.get("content") for item in state["messages"]]
                self.assertIn("pong", contents)
            finally:
                server.shutdown()
                server.server_close()
                session.close()

    def test_trajectory_endpoint_serves_runs_turns_and_tools(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeToolModel(),
                                  executor=FakeExecutor())
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                request = urllib.request.Request(
                    base + "/api/chat", method="POST",
                    data=json.dumps({"message": "run echo"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"})
                urllib.request.urlopen(request, timeout=5).read()
                _wait_idle(session)

                payload = json.loads(
                    urllib.request.urlopen(base + "/api/trajectory", timeout=5).read())
                self.assertEqual(len(payload["runs"]), 1)
                turns = payload["runs"][0]["turns"]
                self.assertEqual(len(turns), 1)
                tools = turns[0]["tools"]
                self.assertEqual(len(tools), 1)
                self.assertEqual(tools[0]["name"], "bash")
                self.assertIn(tools[0]["status"], {"approval_required", "completed"})
            finally:
                server.shutdown()
                server.server_close()
                session.close()

    def test_queue_endpoint_lists_and_takes_items(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(),
                                  executor=FakeExecutor())
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                item = session.enqueue("later")["item"]
                payload = json.loads(
                    urllib.request.urlopen(base + "/api/queue", timeout=5).read())
                self.assertEqual(payload["queue"][0]["text"], "later")

                request = urllib.request.Request(
                    base + "/api/queue/take", method="POST",
                    data=json.dumps({"id": item["id"]}).encode("utf-8"),
                    headers={"Content-Type": "application/json"})
                taken = json.loads(urllib.request.urlopen(request, timeout=5).read())
                self.assertTrue(taken["ok"])
                self.assertEqual(taken["item"]["text"], "later")
                self.assertEqual(taken["queue"], [])
            finally:
                server.shutdown()
                server.server_close()
                session.close()


if __name__ == "__main__":
    unittest.main()
