"""Spawned Web subagents use parent-owned tool, policy, and journal brokers."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from oi_core.budget import RequestAttemptBudget
from oi_core.contracts import ModelResponse, ToolCall, ToolResult
from oi_core.policy import AllowAllPolicy
from oi_core.tasks.process_worker_api import from_wire, to_wire, tool_specs_to_wire
from oi_core.model_capabilities import CapabilitySource, ModelCapabilities
from oi_core.tools import ToolEffect, ToolSpec
from harness.tools.subagent_process_broker import ParentSubagentBroker
from harness.tools.web_chat.process_subagent import build_worker
from harness.tools.web_chat.model import OpenAIChatAdapter
from harness.tools.web_chat.server import ChatSession
from harness.tools.web_chat.subagents import WebSubagentBridge
from harness.tools.web_chat.tools import WebToolExecutor
from oi_core.tasks.subagent import SubagentRequest


class _RecordingPolicy(AllowAllPolicy):
    def __init__(self):
        super().__init__()
        self.calls = []

    def authorize(self, request):
        self.calls.append((request.call.name, request.call.id))
        return super().authorize(request)


class _RecordingExecutor(WebToolExecutor):
    def __init__(self, workspace):
        super().__init__(workspace)
        self.calls = []

    def execute_with_cancel(self, call, cancel_event):
        self.calls.append(call.name)
        return super().execute_with_cancel(call, cancel_event)


class WebSubagentProcessTests(unittest.TestCase):
    @staticmethod
    def _tool_payload(call, *, session_id="child", workspace="work"):
        return {
            "call": to_wire(call),
            "session_id": session_id,
            "run_id": "child-run",
            "workspace": workspace,
        }

    def test_cancel_after_side_effecting_handler_marks_result_unknown(self):
        cancel = threading.Event()
        spec = ToolSpec("write_file", ("path", "content"), effect=ToolEffect.WRITE)

        class Executor:
            def execute_with_cancel(self, call, cancel_event):
                cancel_event.set()
                return ToolResult(call.id, call.name, "wrote", "completed")

        broker = ParentSubagentBroker(
            child_id="child", session_id="child", workspace="work",
            tool_specs={spec.name: spec}, executor=Executor(),
            policy=AllowAllPolicy(), cancel_event=cancel,
            journal=lambda: None)
        call = ToolCall("write-1", "write_file", {"path": "x", "content": "y"})

        result = from_wire(broker("tool", self._tool_payload(call)))

        self.assertEqual(result.status, "cancelled")
        self.assertTrue(result.side_effect_unknown)

    def test_cancel_before_tool_start_and_missing_cancel_contract_fail_closed(self):
        cancel = threading.Event()
        cancel.set()
        spec = ToolSpec("write_file", ("path", "content"), effect=ToolEffect.WRITE)

        class Executor:
            def execute(self, _call):
                raise AssertionError("side-effecting call must not start")

        broker = ParentSubagentBroker(
            child_id="child", session_id="child", workspace="work",
            tool_specs={spec.name: spec}, executor=Executor(),
            policy=AllowAllPolicy(), cancel_event=cancel,
            journal=lambda: None)
        call = ToolCall("write-2", "write_file", {"path": "x", "content": "y"})

        result = from_wire(broker("tool", self._tool_payload(call)))

        self.assertEqual(result.status, "cancelled")
        self.assertFalse(result.side_effect_unknown)

    def test_web_worker_applies_parent_model_tool_capabilities(self):
        capabilities = ModelCapabilities(
            supports_tools=False, source=CapabilitySource.CATALOG)
        spec = ToolSpec("read_file", ("path",), read_only=True)
        payload = {
            "session_id": "child", "parent_run_id": "parent-run",
            "workspace": "work", "system_prompt": "system", "task": "inspect",
            "tool_specs": tool_specs_to_wire({spec.name: spec}),
            "journal_enabled": False,
            "model_capabilities": to_wire(capabilities),
            "api_format": "openai", "base_url": "http://127.0.0.1:1/v1",
            "model": "capability-test", "max_attempts": 1,
            "max_output_tokens": 4096,
        }
        product = build_worker(
            payload, {"api_key": ""}, object(), threading.Event())
        adapter = product.runtime.model
        captured = {}

        def fake_response(request, *_args, **_kwargs):
            captured.update(request)
            return ModelResponse(text="ok")

        with mock.patch.object(adapter, "_blocking_response",
                                side_effect=fake_response):
            adapter.complete([{"role": "user", "content": "inspect"}])

        self.assertFalse(adapter.capabilities.supports_tools)
        self.assertEqual(adapter.tool_schemas[0]["function"]["name"], "read_file")
        self.assertNotIn("tools", captured)

    def test_web_child_keeps_automatic_compaction(self):
        """The spawned child must compact on its own, like the parent run."""
        from oi_core.context import LlmAutoCompactor

        spec = ToolSpec("read_file", ("path",), read_only=True)
        payload = {
            "session_id": "child", "parent_run_id": "parent-run",
            "workspace": "work", "system_prompt": "system", "task": "inspect",
            "tool_specs": tool_specs_to_wire({spec.name: spec}),
            "journal_enabled": False,
            "api_format": "openai", "base_url": "http://127.0.0.1:1/v1",
            "model": "compact-test", "max_attempts": 1,
            "max_output_tokens": 4096,
            "context_window_tokens": 32000,
            "compact_budget_tokens": 16000,
            "auto_compact": True,
        }
        product = build_worker(
            payload, {"api_key": ""}, object(), threading.Event())

        self.assertIsInstance(product.runtime._auto_compact, LlmAutoCompactor)

    def test_web_child_without_auto_compact_keeps_the_default_compactor(self):
        """A payload that opts out must not build an LLM compactor."""
        from oi_core.context import LlmAutoCompactor

        spec = ToolSpec("read_file", ("path",), read_only=True)
        payload = {
            "session_id": "child", "parent_run_id": "parent-run",
            "workspace": "work", "system_prompt": "system", "task": "inspect",
            "tool_specs": tool_specs_to_wire({spec.name: spec}),
            "journal_enabled": False,
            "api_format": "openai", "base_url": "http://127.0.0.1:1/v1",
            "model": "compact-test", "max_attempts": 1,
            "max_output_tokens": 4096,
            "auto_compact": False,
        }
        product = build_worker(
            payload, {"api_key": ""}, object(), threading.Event())

        self.assertNotIsInstance(product.runtime._auto_compact, LlmAutoCompactor)

    def test_process_child_uses_parent_brokers_and_shared_journal(self):
        calls = []
        lock = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def _send(self, payload):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path.endswith("/models"):
                    self._send({"data": []})
                    return
                self.send_error(404)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                request = json.loads(self.rfile.read(length).decode("utf-8"))
                with lock:
                    calls.append(request)
                    call_number = len(calls)
                if call_number == 1:
                    message = {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{
                            "id": "read-input",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": json.dumps({"path": "input.txt"}),
                            },
                        }],
                    }
                    finish_reason = "tool_calls"
                else:
                    tool_result = next(
                        (item.get("content", "") for item in reversed(request["messages"])
                         if item.get("role") == "tool"), "missing tool result")
                    message = {"role": "assistant",
                               "content": f"Child read: {tool_result}"}
                    finish_reason = "stop"
                self._send({
                    "choices": [{"index": 0, "message": message,
                                 "finish_reason": finish_reason}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 5},
                })

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / "input.txt").write_text("parent workspace data", encoding="utf-8")
            adapter = OpenAIChatAdapter(
                base_url=f"http://127.0.0.1:{server.server_address[1]}/v1",
                model="process-test", api_key="test-key", stream=False,
                max_attempts=1)
            executor = _RecordingExecutor(workspace)
            session = ChatSession(
                workspace, adapter=adapter, executor=executor,
                session_id="parent-web-session", approval=False)
            session.policy = _RecordingPolicy()
            parent_budget = RequestAttemptBudget(6, 20_000)
            session.active_run_id = "parent-web-run"
            bridge = session.subagent_bridge
            bridge.bind(parent_budget, session.active_run_id)
            try:
                receipt = bridge.dispatch(SubagentRequest(
                    task="Read input.txt and report its contents.",
                    label="process-child"))
                bridge.finish_run()

                self.assertEqual(receipt.status, "completed")
                self.assertIn("parent workspace data", receipt.summary)
                self.assertEqual(receipt.usage["tool_uses"], 1)
                self.assertEqual(executor.calls, ["read_file"])
                self.assertGreaterEqual(len(session.policy.calls), 2)
                self.assertEqual(parent_budget.attempts_used, 2)
                self.assertEqual(parent_budget.tokens_used, 50)
                child_runs = session.store.list_runs(receipt.session_id)
                self.assertEqual(len(child_runs), 1)
                messages = session.store.load_messages(receipt.session_id)
                self.assertTrue(any(item.get("role") == "tool"
                                    for item in messages))
                with lock:
                    self.assertEqual(len(calls), 2)
            finally:
                bridge.finish_run()
                session.close()
                server.shutdown()
                server.server_close()
                server_thread.join(5)


if __name__ == "__main__":
    unittest.main()
