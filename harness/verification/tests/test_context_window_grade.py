"""B6：上下文窗口用量分级，blocking 只挂在现有超窗退出上。"""
from __future__ import annotations

import unittest

from agent_runtime.context._core import context_window_grade
from agent_runtime.contracts import ModelResponse, RunStatus
from agent_runtime.engine import AgentRuntime, RuntimeHooks
from agent_runtime.policy import AllowAllPolicy


class GradeFunctionTests(unittest.TestCase):
    def test_three_published_bands(self):
        self.assertEqual(context_window_grade(70, 100), "ok")
        self.assertEqual(context_window_grade(88, 100), "warning")
        self.assertEqual(context_window_grade(97, 100), "blocking")

    def test_danger_requires_an_explicit_middle_cut(self):
        self.assertEqual(
            context_window_grade(92, 100, danger_ratio=0.90), "danger")
        self.assertEqual(context_window_grade(92, 100), "warning")


class _Tools:
    def execute(self, _call):
        return "ok"


def _run(estimate, events):
    calls = []

    class Model:
        output_token_limit = 8

        def estimate_request_tokens(self, _messages, max_output_tokens=0):
            return estimate(max_output_tokens)

        def complete_with_context(self, _messages, request_context):
            reserve = getattr(request_context, "reserve_attempt", None)
            if callable(reserve):
                reserve()
            calls.append("complete")
            return ModelResponse(
                text="done", history_items=({"role": "assistant", "content": "done"},))

        @staticmethod
        def format_tool_results(_results):
            return ()

    result = AgentRuntime(
        Model(), _Tools(), [{"role": "user", "content": "task"}],
        policy=AllowAllPolicy(), context_window_tokens=100,
        hooks=RuntimeHooks(on_event=events.append),
    ).run()
    return result, calls


class WindowGradeRuntimeTests(unittest.TestCase):
    def test_warning_observes_without_extra_compact_or_stop(self):
        events = []
        result, calls = _run(lambda output: 88 + int(output or 0), events)
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(calls, ["complete"])
        pressure = [item for item in events if item.kind == "context_window_pressure"]
        self.assertEqual([item.payload["grade"] for item in pressure], ["warning"])
        self.assertEqual(pressure[0].payload["provenance"], "context_window_grade")
        self.assertFalse(any(item.kind == "context_compacted" for item in events))
        self.assertFalse(any(item.kind == "context_window_exceeded" for item in events))

    def test_blocking_uses_existing_budget_exceeded_path(self):
        events = []

        def estimate(output):
            return 97 if not output else 101

        result, calls = _run(estimate, events)
        self.assertEqual(result.status, RunStatus.BUDGET_EXCEEDED)
        self.assertEqual(result.error_kind, "context_window")
        self.assertEqual(calls, [])
        exceeded = next(item for item in events if item.kind == "context_window_exceeded")
        self.assertEqual(exceeded.payload["grade"], "blocking")


if __name__ == "__main__":
    unittest.main()
