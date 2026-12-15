"""按职责拆分后的钩子责任链与工具执行单元测试。

覆盖：决策钩子返回修改、观察钩子抛错被吞、钩子超时阻断工具、
工具超时/异常归类、取消短路。
"""
from __future__ import annotations

import threading
import time
import unittest

from oi_core.contracts import ToolCall, ToolHookDecision, ToolResult
from oi_core.engine.adapters import RuntimeHooks
from oi_core.engine.hooks import HookRegistration
from oi_core.extensions.hooks import LifecycleHookContext
from oi_core.engine.tools import ToolExecutionMixin
from oi_core.policy import AllowAllPolicy, PolicyRequest
from oi_core.tools._core import TOOL_SPECS


class _Tools:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[ToolCall] = []

    def execute(self, call: ToolCall):
        self.calls.append(call)
        return self.handler(call)


class _Host(ToolExecutionMixin):
    """只装配混入实际读取的运行时属性。"""

    def __init__(self, tools: _Tools, hooks: RuntimeHooks | None = None, *,
                 cancel_event: threading.Event | None = None) -> None:
        self.tool_specs = dict(TOOL_SPECS)
        self.session_id = "s1"
        self.run_id = "r1"
        self.workspace = ""
        self.policy = AllowAllPolicy()
        self.hooks = hooks if hooks is not None else RuntimeHooks()
        self.journal = None
        self.tools = tools
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()
        self.max_parallel_tools = 2
        self._prepared_calls: dict[str, ToolCall] = {}
        self._tool_timings: dict[str, float] = {}
        self._sibling_cancel: threading.Event | None = threading.Event()
        self._sequence = 0
        self._journal_error = ""
        self._stop = None
        self.events: list[tuple[str, dict]] = []
        self.appended: list[tuple] = []

    def _stop_status(self):
        return self._stop

    def _emit(self, kind: str, **fields) -> None:
        self.events.append((kind, fields))

    def _append(self, items) -> None:
        self.appended.append(items)


def _allow_decision(host: _Host, call: ToolCall):
    return host.policy.authorize(
        PolicyRequest(host.session_id, host.run_id, host.workspace, call,
                      host.tool_specs[call.name]))


class RuntimeHooksSplitTests(unittest.TestCase):
    def test_decision_hook_returns_modified_decision(self):
        # user 来源优先于 builtin：arguments 由高优先级覆盖，context 由低优先级补齐。
        hooks = RuntimeHooks(before_tool=lambda _context: ToolHookDecision(
            True, context={"from": "builtin"}, arguments={"path": "builtin"}))
        hooks.register("before_tool", HookRegistration(
            "user", lambda _context: ToolHookDecision(True, arguments={"path": "user"})))

        decision = hooks.call("before_tool", object())

        self.assertTrue(decision.allow)
        self.assertEqual(decision.arguments, {"path": "user"})
        self.assertEqual(decision.context, {"from": "builtin"})

    def test_lower_priority_block_survives_user_allow(self):
        hooks = RuntimeHooks(before_tool=lambda _context: ToolHookDecision(
            False, reason="builtin gate"))
        hooks.register("before_tool", HookRegistration(
            "user", lambda _context: ToolHookDecision(True)))

        decision = hooks.call("before_tool", object())

        self.assertFalse(decision.allow)
        self.assertEqual(decision.reason, "builtin gate")

    def test_default_before_tool_allows_and_before_stop_abstains(self):
        hooks = RuntimeHooks()
        self.assertTrue(hooks.call("before_tool", object()).allow)
        context = LifecycleHookContext("s", "r", "stop", "completed", "", 1)
        self.assertIsNone(hooks.call("before_stop", context))
        with self.assertRaises(ValueError):
            hooks.call("no_such_event", object())

    def test_before_stop_block_is_returned_from_merged_decision(self):
        hooks = RuntimeHooks(before_stop=lambda _context: ToolHookDecision(
            False, reason="keep going", force_continue=True))

        context = LifecycleHookContext("s", "r", "stop", "completed", "", 1)
        decision = hooks.call("before_stop", context)

        self.assertFalse(decision.allow)
        self.assertTrue(decision.force_continue)
        self.assertEqual(decision.reason, "keep going")

    def test_force_continue_survives_decision_chain_merge(self):
        hooks = RuntimeHooks(before_stop=lambda _context: ToolHookDecision(True))
        hooks.register("before_stop", HookRegistration(
            "user", lambda _context: ToolHookDecision(
                False, reason="continue", force_continue=True)))
        context = LifecycleHookContext("s", "r", "stop", "completed", "", 1)

        decision = hooks.call("before_stop", context)

        self.assertFalse(decision.allow)
        self.assertTrue(decision.force_continue)


class ToolExecutionSplitTests(unittest.TestCase):
    def test_after_tool_observer_error_is_swallowed(self):
        def broken_observer(*_args):
            raise RuntimeError("observer down")

        tools = _Tools(lambda call: "ok")
        host = _Host(tools, RuntimeHooks(after_tool=broken_observer))
        call = ToolCall("c1", "read_file", {"path": "a.txt"})

        result = host._execute_one(call, _allow_decision(host, call))

        self.assertEqual(result.status, "completed")
        self.assertEqual(result.output, "ok")
        self.assertEqual(len(tools.calls), 1)
        errors = [fields for kind, fields in host.events if kind == "tool_hook_error"]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["phase"], "after_tool")
        self.assertIn("RuntimeError", errors[0]["error"])

    def test_before_tool_hook_timeout_blocks_execution(self):
        def slow_hook(_context):
            time.sleep(0.1)
            return ToolHookDecision(True)

        tools = _Tools(lambda call: "must not run")
        host = _Host(tools, RuntimeHooks(before_tool=slow_hook, hook_timeout_seconds=0.01))
        call = ToolCall("c1", "read_file", {"path": "a.txt"})

        blocked, _decision = host._preflight_hook(call)

        self.assertIsNotNone(blocked)
        self.assertEqual(blocked.status, "not_started")
        self.assertIn("HookTimeoutError", blocked.error)
        self.assertEqual(tools.calls, [])
        errors = [fields for kind, fields in host.events if kind == "tool_hook_error"]
        self.assertEqual(errors[0]["phase"], "before_tool")
        self.assertIn("HookTimeoutError", errors[0]["error"])

    def test_tool_timeout_marks_side_effect_unknown_and_cancels_batch(self):
        def timing_out(_call):
            raise TimeoutError("execution timed out")

        batch_cancel = threading.Event()
        tools = _Tools(timing_out)
        host = _Host(tools)
        host._batch_cancel = batch_cancel
        call = ToolCall("c1", "bash", {"command": "sleep 9"})

        result = host._execute_one(call, _allow_decision(host, call))

        self.assertEqual(result.status, "failed")
        self.assertEqual(result.output, "Error: tool execution failed")
        self.assertTrue(result.side_effect_unknown)
        self.assertIn("TimeoutError", result.error)
        self.assertTrue(batch_cancel.is_set())

    def test_read_tool_error_keeps_side_effect_known(self):
        def boom(_call):
            raise RuntimeError("disk gone")

        tools = _Tools(boom)
        host = _Host(tools)
        call = ToolCall("c1", "read_file", {"path": "a.txt"})

        result = host._execute_one(call, _allow_decision(host, call))

        self.assertEqual(result.status, "failed")
        self.assertFalse(result.side_effect_unknown)
        self.assertIn("RuntimeError: disk gone", result.error)
        self.assertEqual(len(tools.calls), 1)

    def test_global_cancel_skips_tool_and_after_hook(self):
        tools = _Tools(lambda call: "must not run")
        cancel = threading.Event()
        cancel.set()
        host = _Host(tools, cancel_event=cancel)
        call = ToolCall("c1", "read_file", {"path": "a.txt"})

        result = host._execute_one(call, _allow_decision(host, call))

        self.assertEqual(result.status, "cancelled")
        self.assertEqual(result.error, "not started")
        self.assertEqual(tools.calls, [])
        self.assertEqual(host.events, [])


if __name__ == "__main__":
    unittest.main()
