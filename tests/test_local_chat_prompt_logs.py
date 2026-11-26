from __future__ import annotations

import io
import json
import signal
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "tools"))
import local_chat
import local_chat_cli
from local_chat_fakes import FakeAgent
from agent_runtime.storage import SQLiteRuntimeStore


class PromptRunOutputTests(unittest.TestCase):
    def test_one_shot_writes_live_transcript_and_structured_events_beside_prompt(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prompt = root / "task.md"
            prompt.write_text("看看目录", encoding="utf-8")
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            chat = local_chat.Chat(FakeAgent(), work, None, store=store)
            console = io.StringIO()

            try:
                with redirect_stdout(console), redirect_stderr(console):
                    with local_chat_cli._PromptRunOutput(prompt) as output:
                        status = local_chat_cli._run_prompt_file(
                            chat, "看看目录", output)
                        log_path = output.log_path
                        events_path = output.events_path
                        chat.shutdown()

                self.assertEqual(status, 0)
                self.assertEqual(log_path.parent, prompt.parent)
                self.assertEqual(events_path.parent, prompt.parent)
                transcript = log_path.read_text(encoding="utf-8")
                for marker in ("[think]", "[tool] bash", "[answer]", "[run_result]"):
                    self.assertIn(marker, transcript)
                self.assertIn("[tool] bash", console.getvalue())
                events = [json.loads(line) for line in
                          events_path.read_text(encoding="utf-8").splitlines()]
                kinds = {event["kind"] for event in events}
                self.assertTrue({"think", "tool", "answer"}.issubset(kinds))
            finally:
                chat.shutdown()
                store.close()

    def test_each_run_creates_new_files_without_overwriting_previous_logs(self):
        with tempfile.TemporaryDirectory() as temporary:
            prompt = Path(temporary) / "task.md"
            prompt.write_text("prompt", encoding="utf-8")
            first = local_chat_cli._PromptRunOutput(prompt)
            second = local_chat_cli._PromptRunOutput(prompt)

            with first:
                pass
            with second:
                pass

            self.assertNotEqual(first.log_path, second.log_path)
            self.assertNotEqual(first.events_path, second.events_path)
            self.assertTrue(first.log_path.is_file())
            self.assertTrue(first.events_path.is_file())
            self.assertTrue(second.log_path.is_file())
            self.assertTrue(second.events_path.is_file())

    def test_failure_in_one_log_does_not_stop_the_other_log(self):
        class BrokenWriter:
            def __init__(self, wrapped):
                self.wrapped = wrapped

            def write(self, _value):
                raise OSError("disk full")

            def flush(self):
                raise OSError("disk full")

            def close(self):
                self.wrapped.close()

        with tempfile.TemporaryDirectory() as temporary:
            prompt = Path(temporary) / "task.md"
            prompt.write_text("prompt", encoding="utf-8")
            for failed_stream in ("transcript", "events"):
                console = io.StringIO()
                with redirect_stdout(console):
                    output = local_chat_cli._PromptRunOutput(prompt)
                    with output:
                        if failed_stream == "transcript":
                            output._log = BrokenWriter(output._log)
                        else:
                            output._events = BrokenWriter(output._events)
                        print("console remains available")
                        output.write_events([{"kind": "answer", "text": "ok"}])

                self.assertIsNotNone(output.error)
                self.assertIn("console remains available", console.getvalue())
                if failed_stream == "transcript":
                    self.assertIn('"kind":"answer"',
                                  output.events_path.read_text(encoding="utf-8"))
                else:
                    self.assertIn("console remains available",
                                  output.log_path.read_text(encoding="utf-8"))

    def test_log_open_failure_is_reported_before_session_starts(self):
        with tempfile.TemporaryDirectory() as temporary:
            prompt = Path(temporary) / "task.md"
            prompt.write_text("prompt", encoding="utf-8")
            output = io.StringIO()
            with mock.patch.object(local_chat_cli._PromptRunOutput, "__enter__",
                                   side_effect=PermissionError("access denied")), \
                    mock.patch.object(local_chat_cli, "_run_session") as run_session, \
                    mock.patch.object(sys, "argv", [
                        "main.py", "--prompt-file", str(prompt),
                    ]), redirect_stderr(output):
                status = local_chat_cli.main()

            self.assertEqual(status, 2)
            self.assertIn("未启动任务", output.getvalue())
            self.assertIn("access denied", output.getvalue())
            run_session.assert_not_called()

    def test_prompt_cli_tees_output_and_passes_recorder_to_session(self):
        with tempfile.TemporaryDirectory() as temporary:
            prompt = Path(temporary) / "task.md"
            prompt.write_text("prompt", encoding="utf-8")
            console = io.StringIO()
            captured = {}

            def run_session(args):
                captured["output"] = args.prompt_run_output
                print("[think] test reasoning")
                args.prompt_run_output.write_events([
                    {"kind": "think", "text": "test reasoning"},
                ])
                return 0

            with mock.patch.object(local_chat_cli, "_run_session",
                                   side_effect=run_session), \
                    mock.patch.object(local_chat_cli, "_with_shutdown_signals",
                                      side_effect=lambda callback: callback()), \
                    mock.patch.object(sys, "argv", [
                        "main.py", "--prompt-file", str(prompt),
                    ]), redirect_stdout(console), redirect_stderr(console):
                status = local_chat_cli.main()

            self.assertEqual(status, 0)
            output = captured["output"]
            self.assertEqual(output.log_path.parent, prompt.parent)
            self.assertEqual(output.events_path.parent, prompt.parent)
            self.assertIn("[think] test reasoning",
                          output.log_path.read_text(encoding="utf-8"))
            self.assertEqual(json.loads(
                output.events_path.read_text(encoding="utf-8").strip()),
                {"kind": "think", "text": "test reasoning"})
            self.assertIn("transcript=", console.getvalue())


    def test_shutdown_signal_keeps_the_event_ledger_and_reports_the_stop(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prompt = root / "task.md"
            prompt.write_text("solve it", encoding="utf-8")
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            chat = local_chat.Chat(FakeAgent(), work, None, store=store)
            console = io.StringIO()

            def interrupt(timeout=1):
                # A shutdown signal reaches the main thread inside the wait
                # loop, so the run stops with events already in the ledger.
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    page = store.ui_events_after(chat.session_id, 0, limit=500)
                    if page["events"]:
                        break
                    time.sleep(0.02)
                raise SystemExit(128 + int(signal.SIGTERM))

            try:
                with redirect_stdout(console), redirect_stderr(console):
                    with local_chat_cli._PromptRunOutput(prompt) as output:
                        events_path = output.events_path
                        log_path = output.log_path
                        with mock.patch.object(chat, "wait_until_idle",
                                              side_effect=interrupt):
                            with self.assertRaises(SystemExit):
                                local_chat_cli._run_prompt_file(
                                    chat, "solve it", output)
            finally:
                chat.shutdown()
                store.close()

            records = [json.loads(line[len("[run_result] "):]) for line in
                       console.getvalue().splitlines()
                       if line.startswith("[run_result] ")]
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["runtime_status"], "cancelled")
            self.assertEqual(records[0]["stop_reason"], "signal:SIGTERM")
            self.assertGreater(records[0]["events_written"], 0)
            events = [json.loads(line) for line in
                      events_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(events), records[0]["events_written"])
            self.assertIn("[run_result]", log_path.read_text(encoding="utf-8"))

    def test_interrupt_stop_reason_names_the_signal(self):
        self.assertEqual(
            local_chat_cli._interrupt_stop_reason(
                SystemExit(128 + int(signal.SIGTERM))),
            "signal:SIGTERM")
        self.assertEqual(local_chat_cli._interrupt_stop_reason(KeyboardInterrupt()),
                         "signal:SIGINT")

    def test_installed_signal_handler_raises_the_exit_code_we_report(self):
        seen = {}

        def callback():
            seen["handler"] = signal.getsignal(signal.SIGTERM)
            return 0

        local_chat_cli._with_shutdown_signals(callback)
        handler = seen["handler"]
        self.assertTrue(callable(handler))
        with self.assertRaises(SystemExit) as caught:
            handler(signal.SIGTERM, None)
        self.assertEqual(caught.exception.code, 128 + int(signal.SIGTERM))
        self.assertEqual(local_chat_cli._interrupt_stop_reason(caught.exception),
                         "signal:SIGTERM")


if __name__ == "__main__":
    unittest.main()
