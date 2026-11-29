from __future__ import annotations

import threading
import unittest

from agent_runtime.contracts import (
    ModelResponse,
    RunStatus,
    ToolHookDecision,
    ToolCall,
)
from agent_runtime.engine import AgentRuntime, RuntimeHooks
from agent_runtime.errors import ModelErrorKind, ModelRequestError
from agent_runtime.policy import AllowAllPolicy, CapabilityPolicy


class ScriptedModel:
    def __init__(self, *responses, error=None, internal_attempts=None):
        self.responses = list(responses)
        self.error = error
        self.internal_attempts = internal_attempts
        self.requests = []

    def complete(self, messages):
        self.requests.append(messages)
        if self.error is not None:
            raise self.error
        return self.responses.pop(0)

    def complete_with_context(self, messages, request_context):
        self.requests.append(messages)
        if self.error is not None:
            reserve = request_context.reserve_attempt
            if reserve is not None:
                used = 0
                while ((self.internal_attempts is None
                        or used < self.internal_attempts) and reserve()):
                    used += 1
            raise self.error
        return self.responses.pop(0)

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": [
            {"id": result.call_id, "name": result.name, "status": result.status,
             "output": result.output} for result in results
        ]},)


class RecordingTools:
    def __init__(self):
        self.calls = []

    def execute(self, call):
        self.calls.append(call)
        return f"result:{call.name}"


def response(*calls, text=""):
    return ModelResponse(
        text=text, tool_calls=tuple(calls),
        history_items=({"role": "assistant", "content": text or "calls"},))


def call(call_id, name, **arguments):
    return ToolCall(call_id, name, arguments)


class FailingJournal:
    def __init__(self):
        self.calls = []

    def append_event(self, event):
        self.calls.append(event)
        raise RuntimeError("disk full")

    def begin_run(self, *args, **kwargs):
        raise RuntimeError("disk full")


class FaultInjectionTests(unittest.TestCase):
    def test_multiple_tool_calls_all_preserved_and_executed(self):
        model = ScriptedModel(
            response(call("c1", "read_file", path="a"),
                     call("c2", "read_file", path="b")),
            response(text="done"),
        )
        tools = RecordingTools()
        result = AgentRuntime(
            model, tools, [], policy=AllowAllPolicy()).run()
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(len(tools.calls), 2)
        self.assertEqual([item.id for item in result.tool_calls],
                         ["c1", "c2"])
        self.assertEqual(len(result.tool_results), 2)

    def test_unknown_tool_rejected_but_messages_stay_valid(self):
        model = ScriptedModel(
            response(call("x1", "does_not_exist")),
            response(text="done"),
        )
        tools = RecordingTools()
        result = AgentRuntime(
            model, tools, [], policy=AllowAllPolicy()).run()
        self.assertEqual(result.tool_results[0].status, "rejected")
        self.assertEqual(tools.calls, [])
        self.assertEqual(result.status, RunStatus.COMPLETED)

    def test_rate_limit_classified_with_bounded_retries(self):
        error = ModelRequestError(
            "rate limited", kind=ModelErrorKind.RATE_LIMIT,
            retryable=True, request_attempts=1)
        # Provider-side retries stop at 3 attempts, leaving one attempt of
        # headroom so the run ends as a classified model error instead of a
        # budget-exhausted terminal.
        model = ScriptedModel(error=error, internal_attempts=3)
        result = AgentRuntime(
            model, RecordingTools(), [],
            policy=AllowAllPolicy(),
            max_request_attempts=4).run()
        self.assertEqual(result.status, RunStatus.MODEL_ERROR)
        self.assertEqual(result.error_kind, "rate_limit")
        self.assertEqual(result.request_attempts, 3)

    def test_cancel_does_not_start_tool(self):
        cancel = threading.Event()
        cancel.set()
        model = ScriptedModel(
            response(call("c1", "read_file", path="a")))
        tools = RecordingTools()
        result = AgentRuntime(
            model, tools, [], policy=AllowAllPolicy(),
            cancel_event=cancel).run()
        self.assertEqual(result.status, RunStatus.CANCELLED)
        self.assertEqual(tools.calls, [])

    def test_journal_failure_reports_persistence_error_not_success(self):
        model = ScriptedModel(response(text="done"))
        result = AgentRuntime(
            model, RecordingTools(), [],
            policy=AllowAllPolicy(),
            journal=FailingJournal()).run()
        self.assertEqual(result.status, RunStatus.PERSISTENCE_ERROR)
        self.assertNotEqual(result.error, "")

    def test_revoked_capability_blocks_tool_before_execution(self):
        policy = CapabilityPolicy(frozenset({"filesystem.read"}))

        def revoke(_context):
            policy.capabilities = frozenset()
            return ToolHookDecision(True)

        model = ScriptedModel(
            response(call("c1", "read_file", path="a")),
            response(text="done"))
        tools = RecordingTools()
        result = AgentRuntime(
            model, tools, [], policy=policy,
            hooks=RuntimeHooks(before_tool=revoke)).run()
        self.assertEqual(tools.calls, [])
        self.assertEqual(result.tool_results[0].status, "rejected")


if __name__ == "__main__":
    unittest.main()
