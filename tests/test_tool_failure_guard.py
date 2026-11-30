"""The run loop must not spin on a call that cannot succeed.

A model may re-issue a rejected tool call under a fresh call id. Without a
guard the loop keeps asking, burning the request budget until the run ends
for the wrong reason. These tests lock the guard's scope: only failures a
retry cannot fix count, and a run that repeats one stops with that failure.
"""
from __future__ import annotations

import unittest

from oi_core.contracts import ModelResponse, RunStatus, ToolCall, ToolResult
from oi_core.engine.runtime import AgentRuntime
from oi_core.policy import AllowAllPolicy
from oi_core.tools import ToolSpec

PROBE = ToolSpec(name="probe", read_only=True, parallel_safe=True)
SPECS = {"probe": PROBE}


def _call(call_id: str, name: str = "probe", **arguments) -> ToolCall:
    return ToolCall(call_id, name, dict(arguments))


class _AlwaysSameCallModel:
    """Model that keeps asking for the same call under a new id."""

    output_token_limit = 100

    def __init__(self, call_factory=_call):
        self.calls = 0
        self.call_factory = call_factory

    def estimate_request_tokens(self, messages, output_tokens=0):
        return 10

    def complete(self, messages):
        return self.complete_with_context(messages, None)

    def complete_with_context(self, messages, request_context):
        self.calls += 1
        if request_context is not None and request_context.reserve_attempt:
            request_context.reserve_attempt()
        return ModelResponse(
            text="",
            tool_calls=(self.call_factory(f"c{self.calls}"),),
            history_items=({"role": "assistant", "content": ""},))

    def format_tool_results(self, results):
        return ({"role": "user", "content": "result"},)


class _RejectingTools:
    """Executor whose call fails in a way a retry cannot fix."""

    def __init__(self):
        self.calls: list[ToolCall] = []

    def execute(self, call: ToolCall) -> ToolResult:
        self.calls.append(call)
        return ToolResult(call.id, call.name, "Error: probe refused",
                          status="failed", error="Error: probe refused")


class _UnknownOutcomeTools:
    def execute(self, call: ToolCall) -> ToolResult:
        return ToolResult(call.id, call.name, "outcome unknown",
                          status="failed", error="outcome unknown",
                          side_effect_unknown=True)


class _SucceedingTools:
    def __init__(self):
        self.calls: list[ToolCall] = []

    def execute(self, call: ToolCall) -> ToolResult:
        self.calls.append(call)
        return ToolResult(call.id, call.name, "ok")


class RepeatedFailingCallTests(unittest.TestCase):
    def test_repeating_a_failed_call_stops_the_run(self):
        model = _AlwaysSameCallModel()
        tools = _RejectingTools()
        runtime = AgentRuntime(model, tools, [], policy=AllowAllPolicy(),
                               tool_specs=SPECS)

        result = runtime.run()

        self.assertEqual(result.status, RunStatus.RUNTIME_ERROR)
        self.assertIn("repeated a tool call that already failed", result.error)
        # The guard fires on the second identical call, not later.
        self.assertEqual(model.calls, 2)

    def test_the_same_call_with_different_arguments_is_not_a_repeat(self):
        counter = {"n": 0}

        def factory(call_id: str) -> ToolCall:
            counter["n"] += 1
            return _call(call_id, "probe", attempt=counter["n"])

        model = _AlwaysSameCallModel(call_factory=factory)
        tools = _RejectingTools()
        runtime = AgentRuntime(model, tools, [], policy=AllowAllPolicy(),
                               tool_specs=SPECS, max_turns=3)

        result = runtime.run()

        # Different arguments are a different request, so the guard does not
        # fire; the turn limit ends the run instead.
        self.assertEqual(result.status, RunStatus.MAX_TURNS)
        self.assertEqual(model.calls, 3)

    def test_a_successful_call_is_never_treated_as_a_repeat(self):
        model = _AlwaysSameCallModel()
        tools = _SucceedingTools()
        runtime = AgentRuntime(model, tools, [], policy=AllowAllPolicy(),
                               tool_specs=SPECS, max_turns=3)

        result = runtime.run()

        self.assertEqual(result.status, RunStatus.MAX_TURNS)
        self.assertEqual(len(tools.calls), 3)

    def test_an_unknown_side_effect_goes_to_reconciliation_not_the_guard(self):
        model = _AlwaysSameCallModel()
        tools = _UnknownOutcomeTools()
        runtime = AgentRuntime(model, tools, [], policy=AllowAllPolicy(),
                               tool_specs=SPECS)

        result = runtime.run()

        self.assertEqual(result.status, RunStatus.NEEDS_RECONCILIATION)
        self.assertEqual(model.calls, 1)


if __name__ == "__main__":
    unittest.main()
