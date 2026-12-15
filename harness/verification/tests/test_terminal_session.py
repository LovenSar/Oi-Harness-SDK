"""Offline tests for the terminal session bridge and its safety boundaries."""
from __future__ import annotations

import json
import logging
import threading
import time
import unittest
from collections import deque
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from oi_core.contracts import ModelResponse, ToolCall
from harness.tools.web_chat.model import OpenAIChatAdapter
from harness.tools.terminal.session import TerminalSession, list_sessions


class OfflineAdapter(OpenAIChatAdapter):
    """OpenAI-shaped adapter whose scripted responses never use the network."""

    def __init__(self, responses, **kwargs):
        self._responses = deque(responses)
        self._responses_lock = threading.Lock()
        kwargs.update(base_url="http://127.0.0.1:1/v1", api_key="", stream=False)
        super().__init__(**kwargs)
        self.discover = lambda: None

    def complete(self, messages):
        return self._next(messages)

    def complete_with_context(self, messages, request_context):
        return self._next(messages)

    def _next(self, messages):
        self.last_request_messages = [dict(message) for message in messages]
        with self._responses_lock:
            response = self._responses.popleft() if self._responses else _answer("fallback")
        if self.on_delta:
            self.on_delta("reasoning", "private reasoning")
            if response.text:
                self.on_delta("content", response.text)
        return response


def _answer(text: str) -> ModelResponse:
    return ModelResponse(text=text,
                         history_items=({"role": "assistant", "content": text},))


def _tool_response(name: str, arguments: dict) -> ModelResponse:
    call = ToolCall("call-1", name, arguments)
    return ModelResponse(
        text="",
        tool_calls=(call,),
        history_items=({
            "role": "assistant", "content": "",
            "tool_calls": [{
                "id": call.id, "type": "function",
                "function": {"name": name,
                             "arguments": json.dumps(arguments, ensure_ascii=False)},
            }],
        },),
        finish_reason="tool_calls",
    )


def _make_session(root: Path, responses, **kwargs) -> TerminalSession:
    factory = lambda **adapter_kwargs: OfflineAdapter(responses, **adapter_kwargs)
    with patch("harness.tools.terminal.session.OpenAIChatAdapter", side_effect=factory), \
            patch("harness.tools.web_chat.server.ProviderStore",
                  side_effect=AssertionError("ProviderStore must not be constructed")):
        return TerminalSession(root, **kwargs)


def _wait_idle(session: TerminalSession, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not session.busy:
            thread = session._chat.thread
            if thread is not None:
                thread.join(1)
            return
        time.sleep(0.01)
    raise AssertionError("terminal session did not become idle")


class TerminalSessionTests(unittest.TestCase):
    def test_sessions_have_separate_workspaces_and_journals(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "tui"
            logger = logging.getLogger("oi_core")
            handlers_before = tuple(logger.handlers)
            first = _make_session(root, [_answer("one")])
            second = _make_session(root, [_answer("two")])
            try:
                self.assertNotEqual(first.session_id, second.session_id)
                self.assertEqual(
                    first.workspace,
                    (root.resolve() / "sessions" / first.session_id / "workspace"),
                )
                self.assertEqual(
                    first.db_path,
                    root.resolve() / "sessions" / first.session_id / "journal" / "runtime.db",
                )
                self.assertNotEqual(first.db_path, second.db_path)
                self.assertFalse((first.workspace / "journal").exists())
                self.assertEqual(list_sessions(root),
                                 sorted([first.session_id, second.session_id], reverse=True))
                self.assertEqual(tuple(logger.handlers), handlers_before)
            finally:
                first.close()
                second.close()

    def test_nonstream_answer_returns_and_model_schema_has_four_tools(self):
        with TemporaryDirectory() as tmp:
            session = _make_session(Path(tmp), [_answer("完整回答")])
            try:
                names = [item["function"]["name"]
                         for item in session._chat.adapter.tool_schemas]
                self.assertEqual(set(names), {"read_file", "list_dir", "write_file", "bash"})
                self.assertTrue(session.send("hello"))
                _wait_idle(session)
                events = session.drain()
                self.assertIn({"kind": "answer", "text": "完整回答"}, events)
                self.assertIsNone(session.run_elapsed_seconds)
                self.assertIsNotNone(session.last_run_started_at)
                self.assertGreaterEqual(session.last_run_duration_seconds, 0)
                self.assertFalse(any("private reasoning" in item["text"] for item in events))
                self.assertNotIn("subagent", names)
                self.assertFalse((session.db_path.parent / "events.jsonl").exists())
            finally:
                session.close()

    def test_runtime_event_poll_signal_is_bounded_and_independent_from_debug(self):
        with TemporaryDirectory() as tmp:
            session = _make_session(Path(tmp), [_answer("done")])
            try:
                event = type("RuntimeEvent", (), {
                    "kind": "model_started",
                    "payload": {"private": "must not reach the UI"},
                })()
                session.debug = False
                session._on_event(event)
                session._on_event(event)
                self.assertTrue(session.take_event_poll_signal())
                self.assertFalse(session.take_event_poll_signal())
                self.assertEqual(session.drain(), [])

                session.debug = True
                session._on_event(event)
                self.assertTrue(session.take_event_poll_signal())
                self.assertEqual(session.drain(), [])
            finally:
                session.close()

    def test_write_requires_approval_and_executes_once_after_approval(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "state"
            session = _make_session(root, [
                _tool_response("write_file", {"path": "approved.txt", "content": "ok"}),
            ])
            try:
                target = session.workspace / "approved.txt"
                self.assertTrue(session.send("write a file"))
                _wait_idle(session)
                self.assertFalse(target.exists())
                pending, = session.pending()
                self.assertEqual(pending["name"], "write_file")
                self.assertEqual(json.loads(pending["arguments"]),
                                 {"content": "ok", "path": "approved.txt"})
                self.assertFalse(pending.get("blocked"))
                session.approve(pending["run_id"], pending["call_id"], True)
                self.assertEqual(target.read_text(encoding="utf-8"), "ok")
                self.assertEqual(session.pending(), [])
            finally:
                session.close()

    def test_approval_timing_continues_for_pending_and_stops_at_terminal(self):
        with TemporaryDirectory() as tmp:
            now = [100.0]
            session_time = SimpleNamespace(
                monotonic=lambda: now[0], time=time.time, sleep=time.sleep,
            )
            with patch("harness.tools.terminal.session.time", session_time):
                session = _make_session(Path(tmp), [
                    _tool_response("write_file", {"path": "first.txt", "content": "one"}),
                ])
                try:
                    self.assertTrue(session.send("write a file"))
                    _wait_idle(session)
                    pending, = session.pending()

                    now[0] = 105.0
                    self.assertEqual(session.run_elapsed_seconds, 5.0)
                    now[0] = 120.0
                    self.assertEqual(session.run_elapsed_seconds, 20.0)
                    self.assertEqual(session._chat.status, "waiting_approval")
                    self.assertIsNone(session.last_run_duration_seconds)

                    session.approve(pending["run_id"], pending["call_id"], True)
                    self.assertIsNone(session.run_elapsed_seconds)
                    self.assertEqual(session.last_run_duration_seconds, 20.0)

                    now[0] = 135.0
                    self.assertIsNone(session.run_elapsed_seconds)
                    self.assertEqual(session.last_run_duration_seconds, 20.0)
                finally:
                    session.close()

    def test_rejection_timing_stops_after_terminal_status(self):
        with TemporaryDirectory() as tmp:
            now = [200.0]
            session_time = SimpleNamespace(
                monotonic=lambda: now[0], time=time.time, sleep=time.sleep,
            )
            with patch("harness.tools.terminal.session.time", session_time):
                session = _make_session(Path(tmp), [
                    _tool_response("write_file", {"path": "rejected.txt", "content": "no"}),
                ])
                try:
                    self.assertTrue(session.send("write a file"))
                    _wait_idle(session)
                    pending, = session.pending()

                    now[0] = 205.0
                    self.assertEqual(session.run_elapsed_seconds, 5.0)
                    session.approve(pending["run_id"], pending["call_id"], False)
                    self.assertIsNone(session.run_elapsed_seconds)
                    self.assertEqual(session.last_run_duration_seconds, 5.0)

                    now[0] = 220.0
                    self.assertIsNone(session.run_elapsed_seconds)
                    self.assertEqual(session.last_run_duration_seconds, 5.0)
                finally:
                    session.close()

    def test_old_completion_cannot_clear_next_run_timing(self):
        with TemporaryDirectory() as tmp:
            session = _make_session(Path(tmp), [
                _answer("first run complete"),
                _tool_response("write_file", {"path": "second.txt", "content": "two"}),
            ])
            finalizer_entered = threading.Event()
            release_finalizer = threading.Event()
            finish_statuses = []
            original_finish = session._finish_run_timing

            def pause_first_finish(status):
                finish_statuses.append(status)
                if len(finish_statuses) == 1:
                    finalizer_entered.set()
                    if not release_finalizer.wait(5):
                        raise AssertionError("old completion finalizer was not released")
                original_finish(status)

            class ObservedRLock:
                def __init__(self, lock):
                    self._lock = lock
                    self.contender_probe_done = threading.Event()
                    self.contender_blocked = threading.Event()
                    self.contender_acquired_early = threading.Event()

                def __enter__(self):
                    if threading.current_thread().name == "next-run-sender":
                        if self._lock.acquire(blocking=False):
                            self.contender_acquired_early.set()
                            self._lock.release()
                        else:
                            self.contender_blocked.set()
                        self.contender_probe_done.set()
                    self._lock.acquire()
                    return self

                def __exit__(self, exc_type, exc_value, traceback):
                    self._lock.release()

            session._finish_run_timing = pause_first_finish
            observed_lock = ObservedRLock(session._operation_lock)
            session._operation_lock = observed_lock
            send_result = []
            send_error = []
            send_done = threading.Event()

            def start_next_run():
                try:
                    send_result.append(session.send("second run"))
                except Exception as exc:
                    send_error.append(exc)
                finally:
                    send_done.set()

            sender = threading.Thread(target=start_next_run, name="next-run-sender")
            try:
                self.assertTrue(session.send("first run"))
                self.assertTrue(finalizer_entered.wait(5))
                sender.start()
                self.assertTrue(observed_lock.contender_probe_done.wait(5))
                self.assertTrue(observed_lock.contender_blocked.is_set())
                self.assertFalse(observed_lock.contender_acquired_early.is_set())
                self.assertFalse(send_done.is_set())

                release_finalizer.set()
                sender.join(5)
                self.assertFalse(sender.is_alive())
                self.assertEqual(send_error, [])
                self.assertEqual(send_result, [True])
                _wait_idle(session)

                self.assertEqual(finish_statuses, ["completed", "waiting_approval"])
                self.assertEqual(len(session.pending()), 1)
                self.assertIsNotNone(session.run_elapsed_seconds)
                self.assertIsNone(session.last_run_duration_seconds)
            finally:
                release_finalizer.set()
                if sender.ident is not None:
                    sender.join(5)
                session.close()

    def test_sensitive_parameters_are_hidden_and_cannot_be_approved(self):
        with TemporaryDirectory() as tmp:
            session = _make_session(Path(tmp), [
                _tool_response("write_file", {
                    "path": "secret.txt", "content": "password=supersecretvalue",
                }),
            ])
            try:
                self.assertTrue(session.send("write a file"))
                _wait_idle(session)
                pending, = session.pending()
                self.assertEqual(pending["arguments"], "[参数因敏感内容隐藏]")
                self.assertTrue(pending["blocked"])
                with self.assertRaises(PermissionError):
                    session.approve(pending["run_id"], pending["call_id"], True)
                self.assertFalse((session.workspace / "secret.txt").exists())
            finally:
                session.close()

    def test_journal_and_common_secret_files_are_unavailable_to_file_tools(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "project"
            root = workspace / "_temp" / "tui"
            workspace.mkdir()
            (workspace / ".env").write_text("API_KEY=private", encoding="utf-8")
            session = _make_session(root, [_answer("done")], workspace=workspace)
            try:
                executor = session._chat.executor
                journal_relative = session.db_path.relative_to(workspace).as_posix()
                journal_call = ToolCall("read-1", "read_file", {"path": journal_relative})
                secret_call = ToolCall("read-2", "read_file", {"path": ".env"})
                self.assertNotEqual(executor.execute(journal_call).status, "completed")
                self.assertNotEqual(executor.execute(secret_call).status, "completed")

                session_relative = session.db_path.parent.parent.relative_to(workspace).as_posix()
                listing = executor.execute(ToolCall(
                    "list-1", "list_dir", {"path": session_relative}))
                self.assertNotIn("journal", listing.output)
            finally:
                session.close()

    def test_debug_previews_are_redacted_by_diagnostics_and_cleared_when_disabled(self):
        with TemporaryDirectory() as tmp:
            session = _make_session(Path(tmp), [_answer("first"), _answer("second")])
            try:
                session.debug = True
                self.assertTrue(session.send("hello"))
                _wait_idle(session)
                events = session.drain()
                previews = [item["text"] for item in events if item["kind"] == "preview"]
                self.assertTrue(any("模型输入" in item for item in previews))
                self.assertTrue(any("模型输出" in item and "first" in item
                                    for item in previews))
                self.assertFalse(any("private reasoning" in item for item in previews))

                self.assertTrue(session.send("again"))
                _wait_idle(session)
                session.debug = False
                self.assertFalse(any(item["kind"] == "preview" for item in session.drain()))
            finally:
                session.close()

    def test_workspace_symlink_cannot_read_outside_file(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            workspace = base / "workspace"
            workspace.mkdir()
            secret = base / "outside.txt"
            secret.write_text("private", encoding="utf-8")
            link = workspace / "outside-link.txt"
            try:
                link.symlink_to(secret)
            except OSError as exc:
                self.skipTest(f"symlink creation is unavailable: {exc}")

            session = _make_session(base / "state", [_answer("done")],
                                    workspace=workspace)
            try:
                result = session._chat.executor.execute(
                    ToolCall("read-link", "read_file", {"path": link.name}))
                self.assertNotEqual(result.status, "completed")
                self.assertNotIn("private", result.output)
            finally:
                session.close()


if __name__ == "__main__":
    unittest.main()
