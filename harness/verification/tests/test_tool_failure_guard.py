"""The run loop must not spin on a call that cannot succeed.

A model may re-issue a rejected tool call under a fresh call id. Without a
guard the loop keeps asking, burning the request budget until the run ends
for the wrong reason. These tests lock the guard's scope: only failures a
retry cannot fix count, and a run that repeats one stops with that failure.
"""
from __future__ import annotations

import threading
import unittest

from oi_core.contracts import ModelResponse, RunStatus, ToolCall, ToolResult
from oi_core.engine.runtime import AgentRuntime
from oi_core.policy import AllowAllPolicy, CapabilityPolicy
from oi_core.tools import ToolEffect, ToolSpec

PROBE = ToolSpec(name="probe", read_only=True, parallel_safe=True)
SPECS = {"probe": PROBE}
PARALLEL_PROBE = ToolSpec(name="probe", optional=("query", "attempt"), read_only=True,
                          parallel_safe=True, effect=ToolEffect.READ)
PARALLEL_SPECS = {"probe": PARALLEL_PROBE}
DENIED_PROBE = ToolSpec(name="probe", read_only=True, parallel_safe=True,
                        effect=ToolEffect.READ, capabilities=("probe.inspect",))
DENIED_SPECS = {"probe": DENIED_PROBE}
ATTEMPT_PROBE = ToolSpec(name="probe", optional=("attempt",), read_only=True,
                         parallel_safe=True, effect=ToolEffect.READ)
ATTEMPT_SPECS = {"probe": ATTEMPT_PROBE}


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


class _RefusedTools:
    """Executor whose call is refused in a way a retry cannot fix."""

    def __init__(self):
        self.calls: list[ToolCall] = []

    def execute(self, call: ToolCall) -> ToolResult:
        self.calls.append(call)
        return ToolResult(call.id, call.name, "Error: probe refused",
                          status="rejected", error="Error: probe refused")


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


class _ScriptedCallModel:
    output_token_limit = 100

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def estimate_request_tokens(self, messages, output_tokens=0):
        return 10

    def complete(self, messages):
        return self.complete_with_context(messages, None)

    def complete_with_context(self, messages, request_context):
        self.calls += 1
        if request_context is not None and request_context.reserve_attempt:
            request_context.reserve_attempt()
        if self.calls > len(self.responses):
            raise AssertionError("runtime requested an unexpected model response")
        return ModelResponse(
            text="",
            tool_calls=tuple(self.responses[self.calls - 1]),
            history_items=({"role": "assistant", "content": ""},))

    def format_tool_results(self, results):
        return ({"role": "user", "content": "result"},)


class _ConcurrentRejectingTools:
    def __init__(self):
        self.calls: list[ToolCall] = []
        self._lock = threading.Lock()
        self._barrier = threading.Barrier(2)
        self.barrier_passed = False

    def execute(self, call: ToolCall) -> ToolResult:
        with self._lock:
            self.calls.append(call)
        try:
            self._barrier.wait(timeout=0.5)
        except threading.BrokenBarrierError:
            return ToolResult(call.id, call.name, "parallel execution was not observed",
                              status="failed", error="parallel execution was not observed")
        with self._lock:
            self.barrier_passed = True
        return ToolResult(call.id, call.name, "Error: probe refused",
                          status="failed", error="Error: probe refused")


class _MixedOutcomeTools:
    def execute(self, call: ToolCall) -> ToolResult:
        if call.id in {"c1", "c2"}:
            return ToolResult(call.id, call.name, "Error: probe refused",
                              status="failed", error="Error: probe refused")
        return ToolResult(call.id, call.name, "outcome unknown",
                          status="failed", error="outcome unknown",
                          side_effect_unknown=True)


class _VariantCapAndUnknownTools:
    def execute(self, call: ToolCall) -> ToolResult:
        if call.id == "c4":
            return ToolResult(call.id, call.name, "outcome unknown",
                              status="failed", error="outcome unknown",
                              side_effect_unknown=True)
        return ToolResult(call.id, call.name, "Error: probe refused",
                          status="rejected", error="Error: probe refused")


class RepeatedFailingCallTests(unittest.TestCase):
    def _check_after_edit(self, outputs, *, edit="write", status="failed", code=1, error="check failed"):
        class Executor:
            def execute(self, call):
                if call.name == "check":
                    return ToolResult(call.id, call.name, next(messages), status,
                                      error, exit_code=code)
                if edit == "uncertain":
                    return ToolResult(call.id, call.name, "", "failed", "unknown", side_effect_unknown=True)
                if edit == "failed":
                    return ToolResult(call.id, call.name, "", "failed", "unchanged")
                return ToolResult(call.id, call.name, "done")

        messages = iter(outputs)
        script = [[_call("first", "check")]]
        for i in range(1, len(outputs)):
            script += [[_call(f"e{i}", "edit")], [_call(f"v{i}", "check")]]
        change = ToolSpec("edit", effect=ToolEffect.READ if edit == "read" else ToolEffect.WRITE,
                          capabilities=("shell.exec" if edit == "shell" else "filesystem.write",))
        specs = {"edit": change, "check": ToolSpec("check", effect=ToolEffect.WRITE)}
        model = _ScriptedCallModel(script)
        runtime = AgentRuntime(model, Executor(), [], policy=AllowAllPolicy(), tool_specs=specs,
                               max_turns=len(script))
        result = runtime.run()
        return result.status, model.calls

    def test_new_diagnostic_after_file_change_is_progress(self):
        self.assertEqual(self._check_after_edit(["line 3", "line 8", "line 12"]),
                         (RunStatus.MAX_TURNS, 5))

    def test_unchanged_or_recurrent_diagnostic_still_stops(self):
        self.assertEqual(self._check_after_edit(["A", "A"]), (RunStatus.RUNTIME_ERROR, 3))
        self.assertEqual(self._check_after_edit(["A", "A"], error=""), (RunStatus.RUNTIME_ERROR, 3))
        self.assertEqual(self._check_after_edit(["A", "B", "A"]), (RunStatus.RUNTIME_ERROR, 5))

    def test_only_confirmed_file_writes_can_explain_changed_check_output(self):
        for edit in ("read", "shell", "failed"):
            with self.subTest(edit=edit):
                self.assertEqual(self._check_after_edit(["A", "B"], edit=edit),
                                 (RunStatus.RUNTIME_ERROR, 3))
        self.assertEqual(self._check_after_edit(["A", "B"], edit="uncertain"),
                         (RunStatus.NEEDS_RECONCILIATION, 2))

    def test_file_change_does_not_clear_rejections_or_missing_exit_evidence(self):
        for status, code in (("rejected", 1), ("failed", None), ("failed", 0)):
            with self.subTest(status=status, code=code):
                self.assertEqual(self._check_after_edit(["A", "B"], status=status, code=code),
                                 (RunStatus.RUNTIME_ERROR, 3))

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

    def test_unknown_tool_retries_stop_after_two_requests_in_100_runs(self):
        for iteration in range(100):
            model = _AlwaysSameCallModel(
                lambda call_id: _call(call_id, "missing", query="same"))
            tools = _RejectingTools()
            runtime = AgentRuntime(
                model, tools, [], policy=AllowAllPolicy(), tool_specs=SPECS,
                max_turns=20, max_request_attempts=8)

            result = runtime.run()

            with self.subTest(iteration=iteration):
                self.assertEqual(result.status, RunStatus.RUNTIME_ERROR)
                self.assertIn("unknown tool", result.error)
                self.assertEqual(model.calls, 2)
                self.assertEqual(result.request_attempts, 2)
                self.assertEqual(tools.calls, [])

    def test_rotating_unknown_tool_names_stop_in_100_runs(self):
        for iteration in range(100):
            counter = {"n": 0}

            def factory(call_id: str) -> ToolCall:
                counter["n"] += 1
                return _call(call_id, f"missing-{iteration}-{counter['n']}",
                             query="same")

            model = _AlwaysSameCallModel(call_factory=factory)
            tools = _RejectingTools()
            runtime = AgentRuntime(
                model, tools, [], policy=AllowAllPolicy(), tool_specs=SPECS,
                max_request_attempts=8)

            result = runtime.run()

            with self.subTest(iteration=iteration):
                self.assertEqual(result.status, RunStatus.RUNTIME_ERROR)
                self.assertIn(f"missing-{iteration}-2", result.error)
                self.assertEqual(model.calls, 2)
                self.assertEqual(result.request_attempts, 2)
                self.assertEqual(tools.calls, [])

    def test_rotating_unknown_names_and_arguments_stop_at_shared_cap_in_100_runs(self):
        for iteration in range(100):
            counter = {"n": 0}

            def factory(call_id: str) -> ToolCall:
                counter["n"] += 1
                return _call(call_id, f"missing-{iteration}-{counter['n']}",
                             query=f"variant-{counter['n']}")

            model = _AlwaysSameCallModel(call_factory=factory)
            runtime = AgentRuntime(
                model, _RejectingTools(), [], policy=AllowAllPolicy(),
                tool_specs=SPECS, max_request_attempts=8)

            result = runtime.run()

            with self.subTest(iteration=iteration):
                self.assertEqual(result.status, RunStatus.RUNTIME_ERROR)
                self.assertIn("3 distinct rejected argument sets", result.error)
                self.assertEqual(model.calls, 3)
                self.assertEqual(result.request_attempts, 3)

    def test_policy_refusals_stop_after_two_requests_in_100_runs(self):
        for iteration in range(100):
            model = _AlwaysSameCallModel(
                lambda call_id: _call(call_id, "probe"))
            tools = _RejectingTools()
            runtime = AgentRuntime(
                model, tools, [], policy=CapabilityPolicy(frozenset()),
                tool_specs=DENIED_SPECS, max_turns=20, max_request_attempts=8)

            result = runtime.run()

            with self.subTest(iteration=iteration):
                self.assertEqual(result.status, RunStatus.RUNTIME_ERROR)
                self.assertIn("capability not granted", result.error)
                self.assertEqual(model.calls, 2)
                self.assertEqual(result.request_attempts, 2)
                self.assertEqual(tools.calls, [])

    def test_changed_arguments_cannot_bypass_the_refusal_guard_in_100_runs(self):
        for iteration in range(100):
            counter = {"n": 0}

            def factory(call_id: str) -> ToolCall:
                counter["n"] += 1
                return _call(call_id, "probe", attempt=counter["n"])

            model = _AlwaysSameCallModel(call_factory=factory)
            tools = _RefusedTools()
            runtime = AgentRuntime(
                model, tools, [], policy=AllowAllPolicy(),
                tool_specs=ATTEMPT_SPECS, max_request_attempts=8)

            result = runtime.run()

            with self.subTest(iteration=iteration):
                self.assertEqual(result.status, RunStatus.RUNTIME_ERROR)
                self.assertIn("3 distinct rejected argument sets", result.error)
                self.assertEqual(model.calls, 3)
                self.assertEqual(result.request_attempts, 3)
                self.assertEqual(len(tools.calls), 3)
                self.assertEqual(
                    [call.arguments["attempt"] for call in tools.calls], [1, 2, 3])

    def test_execution_failures_never_spend_a_refusal_slot(self):
        class Mixed:
            def execute(self, call):
                if call.arguments["attempt"] in {1, 2, 3, 5}:
                    return ToolResult(call.id, call.name, "check", "failed", "bad", exit_code=1)
                return ToolResult(call.id, call.name, "", "rejected", "invalid")

        script = [[_call(str(n), attempt=n)] for n in range(1, 8)]
        for turns, status in ((4, RunStatus.MAX_TURNS), (6, RunStatus.MAX_TURNS),
                              (7, RunStatus.RUNTIME_ERROR)):
            with self.subTest(turns=turns):
                model = _ScriptedCallModel(script)
                result = AgentRuntime(model, Mixed(), [], policy=AllowAllPolicy(),
                                      tool_specs=ATTEMPT_SPECS, max_turns=turns).run()
                self.assertEqual(model.calls, turns)
                self.assertEqual(result.status, status)
                if status == RunStatus.RUNTIME_ERROR:
                    self.assertIn("3 distinct rejected argument sets", result.error)

    def test_same_argument_failures_in_a_parallel_batch_stop_immediately(self):
        for iteration in range(25):
            model = _ScriptedCallModel([[
                _call("c-a", "probe", query="same"),
                _call("c-b", "probe", query="same"),
            ]])
            tools = _ConcurrentRejectingTools()
            runtime = AgentRuntime(
                model, tools, [], policy=AllowAllPolicy(),
                tool_specs=PARALLEL_SPECS, max_turns=10,
                max_request_attempts=5, max_parallel_tools=2)

            result = runtime.run()

            with self.subTest(iteration=iteration):
                self.assertEqual(result.status, RunStatus.RUNTIME_ERROR)
                self.assertEqual(model.calls, 1)
                self.assertEqual(len(tools.calls), 2)
                self.assertTrue(tools.barrier_passed)

    def test_unknown_side_effect_keeps_priority_over_repeated_failure(self):
        model = _ScriptedCallModel([
            [_call("c1", "probe", query="same")],
            [_call("c2", "probe", query="same"),
             _call("c3", "probe", query="same")],
        ])
        runtime = AgentRuntime(
            model, _MixedOutcomeTools(), [], policy=AllowAllPolicy(),
            tool_specs=PARALLEL_SPECS, max_turns=10,
            max_request_attempts=5, max_parallel_tools=2)

        result = runtime.run()

        self.assertEqual(result.status, RunStatus.NEEDS_RECONCILIATION)
        self.assertEqual(model.calls, 2)
        self.assertIn("unknown outcome", result.error)

    def test_unknown_side_effect_keeps_priority_at_the_variant_limit(self):
        model = _ScriptedCallModel([
            [_call("c1", "probe", attempt=1)],
            [_call("c2", "probe", attempt=2)],
            [_call("c3", "probe", attempt=3),
             _call("c4", "probe", attempt=4)],
        ])
        runtime = AgentRuntime(
            model, _VariantCapAndUnknownTools(), [], policy=AllowAllPolicy(),
            tool_specs=PARALLEL_SPECS, max_turns=10,
            max_request_attempts=5, max_parallel_tools=2)

        result = runtime.run()

        self.assertEqual(result.status, RunStatus.NEEDS_RECONCILIATION)
        self.assertEqual(model.calls, 3)
        self.assertIn("unknown outcome", result.error)

    def test_the_same_call_with_different_arguments_is_not_a_repeat(self):
        counter = {"n": 0}

        def factory(call_id: str) -> ToolCall:
            counter["n"] += 1
            return _call(call_id, "probe", attempt=counter["n"])

        model = _AlwaysSameCallModel(call_factory=factory)
        tools = _RejectingTools()
        runtime = AgentRuntime(model, tools, [], policy=AllowAllPolicy(),
                               tool_specs=ATTEMPT_SPECS, max_turns=2)

        result = runtime.run()

        # Two distinct failure variants are allowed; the cap applies on the
        # third distinct failing argument set.
        self.assertEqual(result.status, RunStatus.MAX_TURNS)
        self.assertEqual(model.calls, 2)
        self.assertEqual(len(tools.calls), 2)

    def test_distinct_execution_failures_do_not_hit_the_refusal_cap(self):
        counter = {"n": 0}

        def factory(call_id: str) -> ToolCall:
            counter["n"] += 1
            return _call(call_id, "probe", attempt=counter["n"])

        model = _AlwaysSameCallModel(call_factory=factory)
        tools = _RejectingTools()
        runtime = AgentRuntime(model, tools, [], policy=AllowAllPolicy(),
                               tool_specs=ATTEMPT_SPECS, max_turns=4)

        result = runtime.run()

        # A failing command or missing file is data-dependent: the model may
        # fix it with new arguments. Only exact repeats are bounded.
        self.assertEqual(result.status, RunStatus.MAX_TURNS)
        self.assertEqual(model.calls, 4)
        self.assertEqual(len(tools.calls), 4)

    def test_a_successful_call_is_never_treated_as_a_repeat(self):
        for iteration in range(100):
            model = _AlwaysSameCallModel()
            tools = _SucceedingTools()
            runtime = AgentRuntime(
                model, tools, [], policy=AllowAllPolicy(),
                tool_specs=SPECS, max_turns=3)

            result = runtime.run()

            with self.subTest(iteration=iteration):
                self.assertEqual(result.status, RunStatus.MAX_TURNS)
                self.assertEqual(model.calls, 3)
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
