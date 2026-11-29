"""B2：钩子 additionalContext 与 stop 理由回灌。"""
from __future__ import annotations

import threading
import unittest

from agent_runtime.contracts import (
    ModelResponse,
    ProtocolError,
    RunStatus,
    ToolCall,
    ToolHookDecision,
)
from agent_runtime.engine import AgentRuntime, RuntimeHooks
from agent_runtime.policy import AllowAllPolicy, CapabilityPolicy


def _response(*calls, text=""):
    return ModelResponse(
        text=text,
        tool_calls=tuple(calls),
        history_items=({"role": "assistant", "content": text or "tool"},),
    )


class _Model:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def complete(self, messages):
        self.requests.append(list(messages))
        return self.responses.pop(0)

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": "\n".join(result.output for result in results)},)


class _Tools:
    def execute(self, call):
        return f"result:{call.name}"


class HookDecisionTests(unittest.TestCase):
    def test_decision_fields_and_reason_limit(self):
        decision = ToolHookDecision(
            True, context={"hint": "note"}, force_continue=False, stop_reason="later")
        self.assertEqual(decision.context["hint"], "note")
        self.assertFalse(decision.force_continue)
        with self.assertRaises(ProtocolError):
            ToolHookDecision(True, context=["not", "a", "mapping"])
        long_reason = ToolHookDecision(False, reason="x" * 1200)
        self.assertEqual(len(long_reason.reason), 1000)

    def test_before_tool_context_is_appended_without_rewriting_user_text(self):
        messages = [{"role": "user", "content": "original task"}]

        def before_tool(_context):
            return ToolHookDecision(True, context={"hint": "check the boundary"})

        model = _Model(
            _response(ToolCall("read-1", "read_file", {"path": "a.txt"})),
            _response(text="done"),
        )
        result = AgentRuntime(
            model, _Tools(), messages, policy=AllowAllPolicy(),
            hooks=RuntimeHooks(before_tool=before_tool),
        ).run()
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(messages[0]["content"], "original task")
        self.assertTrue(any(
            item.get("role") == "user" and "check the boundary" in str(item.get("content"))
            for item in messages))
        self.assertTrue(any("check the boundary" in str(item.get("content"))
                            for item in model.requests[-1]))

    def test_stop_hook_reinjects_then_completes(self):
        messages = [{"role": "user", "content": "original task"}]
        seen = {"calls": 0}

        def on_stop(_context):
            seen["calls"] += 1
            if seen["calls"] == 1:
                return ToolHookDecision(False, reason="add the missing check")
            return ToolHookDecision(True, force_continue=True)

        model = _Model(_response(text="partial answer"), _response(text="final answer"))
        result = AgentRuntime(
            model, _Tools(), messages, policy=AllowAllPolicy(),
            hooks=RuntimeHooks(before_stop=on_stop),
        ).run()
        self.assertEqual(result.status, RunStatus.COMPLETED)
        # 每轮文本完成经 before_stop 询问一次；收尾 on_stop 是独立通知事件。
        self.assertEqual(seen["calls"], 2)
        self.assertEqual(len(model.requests), 2)
        self.assertTrue(any("add the missing check" in str(item.get("content"))
                            for item in messages))
        self.assertEqual(messages[0]["content"], "original task")

    def test_cancelled_run_still_notifies_on_stop(self):
        """on_stop 是通知事件；取消终态不需要经过 before_stop 询问。"""
        cancel = threading.Event()
        cancel.set()
        seen = []

        def on_stop(context):
            seen.append((context.phase, context.status))

        result = AgentRuntime(
            _Model(_response(text="done")), _Tools(),
            [{"role": "user", "content": "original task"}],
            policy=AllowAllPolicy(), cancel_event=cancel,
            hooks=RuntimeHooks(on_stop=on_stop),
        ).run()
        self.assertEqual(result.status, RunStatus.CANCELLED)
        self.assertEqual(seen, [("stop", "cancelled")])

    def test_stop_hook_prevented_when_turns_are_exhausted(self):
        messages = [{"role": "user", "content": "original task"}]

        def on_stop(_context):
            return ToolHookDecision(False, reason="cannot stop yet", stop_reason="cannot stop yet")

        result = AgentRuntime(
            _Model(_response(text="partial answer")), _Tools(), messages,
            policy=AllowAllPolicy(), max_turns=1,
            hooks=RuntimeHooks(before_stop=on_stop),
        ).run()
        self.assertEqual(result.status, RunStatus.STOP_HOOK_PREVENTED)
        self.assertEqual(result.status.value, "stop_hook_prevented")
        self.assertIn("cannot stop yet", result.error)

    def test_before_stop_asks_and_on_stop_notifies(self):
        """一次完成运行：before_stop 询问一次，on_stop 通知一次，事件职责分离。"""
        asked = []
        notified = []

        def before_stop(context):
            asked.append((context.phase, context.status))
            return ToolHookDecision(True)

        def on_stop(context):
            notified.append((context.phase, context.status))

        result = AgentRuntime(
            _Model(_response(text="done")), _Tools(),
            [{"role": "user", "content": "task"}],
            policy=AllowAllPolicy(),
            hooks=RuntimeHooks(before_stop=before_stop, on_stop=on_stop),
        ).run()
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(asked, [("stop", "completed")])
        self.assertEqual(notified, [("stop", "completed")])

    def test_hook_context_does_not_grant_capability(self):
        def before_tool(_context):
            return ToolHookDecision(True, context={"capability": "submit_flag"})

        result = AgentRuntime(
            _Model(_response(ToolCall("write-1", "write_file", {"path": "a.txt", "content": "x"})),
                   _response(text="done")),
            _Tools(), [{"role": "user", "content": "original task"}],
            policy=CapabilityPolicy(frozenset({"read_file"})),
            hooks=RuntimeHooks(before_tool=before_tool),
        ).run()
        self.assertEqual(result.tool_results[0].status, "rejected")


if __name__ == "__main__":
    unittest.main()
