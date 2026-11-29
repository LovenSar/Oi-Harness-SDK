"""Web console smoke tests: page, session run, HTTP chat round-trip."""
from __future__ import annotations

import json
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory

from oi_core.contracts import ModelResponse

from tools.web_chat.page import PAGE
from tools.web_chat.server import ChatSession, serve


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


class PageTests(unittest.TestCase):
    def test_page_has_chat_events_logs_and_sse(self):
        for marker in ("事件", "日志", "发送", "EventSource", "/api/chat", "思考过程"):
            self.assertIn(marker, PAGE)


class SessionTests(unittest.TestCase):
    def test_one_turn_appends_assistant_and_emits_events(self):
        with TemporaryDirectory() as tmp:
            model = FakeModel()
            session = ChatSession(Path(tmp), adapter=model, executor=FakeExecutor())
            self.assertTrue(session.start_run("hello"))
            _wait_idle(session)

            self.assertEqual(model.calls, 1)
            roles = [message["role"] for message in session.messages]
            self.assertEqual(roles, ["system", "user", "assistant"])
            self.assertEqual(session.messages[-1]["content"], "你好，我是内核。")

            kinds = [event["kind"] for event in session.hub.snapshot()]
            for expected in ("user_message", "run_started", "model_response", "run_finished"):
                self.assertIn(expected, kinds)
            finished = [event for event in session.hub.snapshot()
                        if event["kind"] == "run_finished"][-1]
            self.assertEqual(finished["status"], "completed")

    def test_second_message_is_rejected_while_busy(self):
        with TemporaryDirectory() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(), executor=FakeExecutor())
            session.busy = True
            self.assertFalse(session.start_run("again"))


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


if __name__ == "__main__":
    unittest.main()
