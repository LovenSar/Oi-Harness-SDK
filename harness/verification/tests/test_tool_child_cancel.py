"""A6：批次内副作用失败取消同批兄弟，只读工具不联动。"""
from __future__ import annotations

import threading
import unittest

from agent_runtime.contracts import ModelResponse, RunStatus, ToolCall, ToolResult
from agent_runtime.engine import AgentRuntime
from agent_runtime.policy import AllowAllPolicy


def _response(*calls, text="done"):
    return ModelResponse(
        text=text,
        tool_calls=tuple(calls),
        history_items=({"role": "assistant", "content": text},),
    )


class _Model:
    def __init__(self, *responses):
        self.responses = list(responses)

    def complete(self, _messages):
        return self.responses.pop(0)

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": "ok"},)


class ChildCancelTests(unittest.TestCase):
    def test_side_effect_failure_cancels_siblings_not_readers(self):
        """A failed side-effecting call stops its queued siblings.

        The sibling is cancelled before dispatch, so it never reaches the
        executor. A read-only call runs on its own scope and is unaffected.
        """
        seen = {}

        class Tools:
            def execute_with_cancel(self, call, cancel_event):
                seen[call.id] = cancel_event.is_set()
                if call.arguments.get("command") == "fail":
                    return ToolResult(call.id, call.name, "no", "failed", "boom")
                return "ok"

        result = AgentRuntime(
            _Model(
                _response(
                    ToolCall("fail", "bash", {"command": "fail"}),
                    ToolCall("next", "bash", {"command": "next"}),
                    ToolCall("read", "read_file", {"path": "a.txt"}),
                ),
                _response(text="done"),
            ),
            Tools(), [{"role": "user", "content": "task"}],
            policy=AllowAllPolicy(),
        ).run()
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertFalse(seen["fail"])
        # The second side-effecting call is cancelled before it runs.
        self.assertNotIn("next", seen)
        self.assertEqual(result.tool_results[1].status, "cancelled")
        # A read-only call is not linked to the sibling scope.
        self.assertFalse(seen["read"])
        self.assertEqual(result.tool_results[2].output, "ok")

    def test_global_cancel_reaches_the_tool_scope(self):
        cancel = threading.Event()

        class Tools:
            def execute_with_cancel(self, call, cancel_event):
                if call.arguments.get("command") == "hold":
                    threading.Thread(target=cancel.set, daemon=True).start()
                    return "stopped" if cancel_event.wait(2) else "timeout"
                return "missed" if not cancel_event.is_set() else "saw-global"

        result = AgentRuntime(
            _Model(
                _response(
                    ToolCall("hold", "bash", {"command": "hold"}),
                    ToolCall("read", "read_file", {"path": "a.txt"}),
                ),
                _response(text="done"),
            ),
            Tools(), [{"role": "user", "content": "task"}],
            policy=AllowAllPolicy(), cancel_event=cancel,
        ).run()
        self.assertEqual(result.tool_results[0].output, "stopped")
        self.assertEqual(result.tool_results[1].status, "cancelled")

    def test_cancel_during_model_request_rejects_late_tool_calls(self):
        model_started = threading.Event()
        cancel = threading.Event()
        executed = []

        class Model:
            def complete_with_cancel(self, _messages, cancel_event):
                model_started.set()
                cancel_event.wait(2)
                return _response(
                    ToolCall("late", "bash", {"command": "must-not-run"}),
                    text="tool call after stop",
                )

            @staticmethod
            def format_tool_results(_results):
                return ({"role": "user", "content": "ok"},)

        class Tools:
            def execute_with_cancel(self, call, _cancel_event):
                executed.append(call.id)
                return "unexpected execution"

        runtime = AgentRuntime(
            Model(), Tools(), [{"role": "user", "content": "task"}],
            policy=AllowAllPolicy(), cancel_event=cancel,
        )
        finished = {}
        worker = threading.Thread(
            target=lambda: finished.setdefault("result", runtime.run()),
            daemon=True,
        )
        worker.start()
        self.assertTrue(model_started.wait(2))
        cancel.set()
        worker.join(2)

        self.assertFalse(worker.is_alive())
        result = finished["result"]
        self.assertEqual(result.status, RunStatus.CANCELLED)
        self.assertEqual(executed, [])
        self.assertEqual(result.tool_results[0].status, "cancelled")

    def test_sibling_cancel_does_not_survive_the_batch(self):
        class Tools:
            def execute(self, _call):
                return "ok"

        runtime = AgentRuntime(
            _Model(_response(ToolCall("read", "read_file", {"path": "a.txt"})), _response()),
            Tools(), [{"role": "user", "content": "task"}],
            policy=AllowAllPolicy(),
        )
        runtime.run()
        self.assertIsNone(runtime._sibling_cancel)


if __name__ == "__main__":
    unittest.main()
