"""B3：多钩子来源优先级与责任链。"""
from __future__ import annotations

import unittest

from agent_runtime.contracts import ModelResponse, RunStatus, ToolCall, ToolHookDecision
from agent_runtime.engine import AgentRuntime, RuntimeHooks
from agent_runtime.hooks import HookRegistration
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


class _Tools:
    def __init__(self):
        self.calls = []

    def execute(self, call):
        self.calls.append(call)
        return "ok"


class HookChainTests(unittest.TestCase):
    def test_user_hook_runs_before_builtin(self):
        order = []
        hooks = RuntimeHooks(before_tool=lambda _context: order.append("builtin") or ToolHookDecision(True))
        hooks.register("before_tool", HookRegistration(
            "user", lambda _context: order.append("user") or ToolHookDecision(True)))
        hooks.call("before_tool", object())
        self.assertEqual(order, ["user", "builtin"])

    def test_high_priority_block_still_runs_observer(self):
        order = []
        tools = _Tools()

        def user_hook(_context):
            order.append("user")
            return ToolHookDecision(False, reason="blocked by user hook")

        def builtin_hook(_context):
            order.append("builtin")
            return ToolHookDecision(True)

        hooks = RuntimeHooks(before_tool=builtin_hook)
        hooks.register("before_tool", HookRegistration("user", user_hook))
        result = AgentRuntime(
            _Model(_response(ToolCall("read-1", "read_file", {"path": "a.txt"})),
                   _response(text="done")),
            tools, [{"role": "user", "content": "task"}],
            policy=AllowAllPolicy(), hooks=hooks,
        ).run()
        self.assertEqual(order, ["user", "builtin"])
        self.assertEqual(tools.calls, [])
        self.assertEqual(result.tool_results[0].status, "rejected")
        self.assertIn("blocked by user hook", result.tool_results[0].error)

    def test_context_uses_lower_value_until_higher_overrides(self):
        hooks = RuntimeHooks(before_tool=lambda _context: ToolHookDecision(
            True, context={"from": "builtin"}))
        hooks.register("before_tool", HookRegistration(
            "user", lambda _context: ToolHookDecision(True)))
        decision = hooks.call("before_tool", object())
        self.assertEqual(decision.context["from"], "builtin")

        hooks = RuntimeHooks(before_tool=lambda _context: ToolHookDecision(
            True, context={"from": "builtin"}))
        hooks.register("before_tool", HookRegistration(
            "user", lambda _context: ToolHookDecision(True, context={"from": "user"})))
        decision = hooks.call("before_tool", object())
        self.assertEqual(decision.context["from"], "user")
        self.assertEqual(result_status(decision), True)

    def test_single_callable_still_blocks(self):
        tools = _Tools()
        result = AgentRuntime(
            _Model(_response(ToolCall("read-1", "read_file", {"path": "a.txt"})),
                   _response(text="done")),
            tools, [],
            policy=AllowAllPolicy(),
            hooks=RuntimeHooks(before_tool=lambda _context: ToolHookDecision(False, reason="no")),
        ).run()
        self.assertEqual(result.tool_results[0].status, "rejected")
        self.assertEqual(tools.calls, [])
        self.assertEqual(result.status, RunStatus.COMPLETED)


def result_status(decision):
    return decision.allow


if __name__ == "__main__":
    unittest.main()
