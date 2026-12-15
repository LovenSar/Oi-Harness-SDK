from __future__ import annotations

import threading
import tempfile
import time
import unittest
from pathlib import Path

from agent_runtime.contracts import ModelRequestContext, RunStatus, ToolCall, ToolResult
from agent_runtime.engine import AgentRuntime
from agent_runtime.errors import ModelErrorKind, ModelRequestError
from agent_runtime.policy import AllowAllPolicy
from agent_runtime.storage import SQLiteRuntimeStore
from harness.legacy_apps.brain.aovs.providers import Adapter
from harness.legacy_apps.brain.aovs.runtime_adapter import (AOVSModelAdapter, AOVSToolExecutor,
                                        aovs_tool_specs)
from harness.legacy_apps.brain.aovs.tools import SPECS
from harness.legacy_apps.brain.aovs.util import AppError


def profile(protocol="chat"):
    value = {
        "id": "p1", "provider": "openai", "model": "model-x", "protocol": protocol,
        "base_url": "https://provider.invalid/v1", "extra_headers": {}, "extra_body": {},
        "timeout": 30, "max_output_tokens": 800, "reasoning_effort": "",
        "input_budget": 32000, "token_counter": "utf8_proxy",
    }
    if protocol != "responses":
        value["token_field"] = "max_tokens"
    return value


class AOVSRuntimeAdapterTests(unittest.TestCase):
    def test_model_adapter_runs_through_shared_engine_with_budget_admission(self):
        received = []

        def request(_url, body, _headers, _timeout, cancel_event=None):
            received.append((body, cancel_event))
            return {"choices": [{"finish_reason": "stop", "message": {
                "role": "assistant", "content": "answer"}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 4}}

        model = AOVSModelAdapter(profile(), "secret", "Research instructions",
                                 adapter=Adapter(request_fn=request))
        result = AgentRuntime(
            model, object(), [{"role": "user", "content": "question"}],
            max_request_attempts=1, max_model_tokens=4096,
        ).run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(result.request_attempts, 1)
        self.assertEqual((result.input_tokens, result.output_tokens), (20, 4))
        self.assertIsNotNone(received[0][1])

    def test_normalizes_all_calls_and_preserves_provider_continuation_data(self):
        request_bodies = []

        def request(_url, body, _headers, _timeout):
            request_bodies.append(body)
            return {
                "choices": [{"finish_reason": "tool_calls", "message": {
                    "role": "assistant", "content": None,
                    "reasoning_content": "provider-private continuation",
                    "tool_calls": [
                        {"id": "call-a", "type": "function", "function": {
                            "name": "read_source", "arguments": "{\"source_id\":\"S1\"}"}},
                        {"id": "call-b", "type": "function", "function": {
                            "name": "list_sources", "arguments": "{}"}},
                    ],
                }}],
                "usage": {"prompt_tokens": 17, "completion_tokens": 5},
            }

        tools = [{"type": "function", "function": {"name": "read_source"}}]
        adapter = AOVSModelAdapter(profile(), "secret", "Research instructions", tools,
                                   adapter=Adapter(request_fn=request))
        result = adapter.complete([
            {"role": "system", "content": "Session instructions"},
            {"role": "user", "content": "Inspect the source"},
        ])

        self.assertEqual([call.id for call in result.tool_calls], ["call-a", "call-b"])
        self.assertEqual([call.ordinal for call in result.tool_calls], [0, 1])
        self.assertEqual(result.tool_calls[0].arguments, {"source_id": "S1"})
        self.assertEqual(result.history_items[0]["reasoning_content"],
                         "provider-private continuation")
        self.assertEqual((result.input_tokens, result.output_tokens), (17, 5))
        self.assertEqual(request_bodies[0]["messages"][0]["content"],
                         "Research instructions\n\nSession instructions")

    def test_model_adapter_binds_calls_to_stable_research_operation_ids(self):
        adapter = AOVSModelAdapter(
            profile(), "secret", "Research instructions", operation_id_prefix="R1:7",
            adapter=Adapter(request_fn=lambda *_args: {
                "choices": [{"finish_reason": "tool_calls", "message": {
                    "role": "assistant", "tool_calls": [{
                        "id": "call-a", "type": "function", "function": {
                            "name": "read_source", "arguments": "{\"source_id\":\"S1\"}"}},
                    ]}}],
            }),
        )

        response = adapter.complete([{"role": "user", "content": "read"}])

        self.assertEqual(response.tool_calls[0].domain, "research")
        self.assertEqual(response.tool_calls[0].domain_operation_id, "R1:7:call-a")

    def test_aovs_tool_executor_uses_bound_operation_and_preserves_result_status(self):
        class FakeTools:
            def __init__(self):
                self.calls = []

            def execute(self, *args):
                self.calls.append(args)
                return {"status": "pending_user_approval", "approval_id": "A1"}

        tools = FakeTools()
        executor = AOVSToolExecutor(tools, "R1", 4, operation_id_prefix="R1:7")
        call = ToolCall("call-a", "propose_file", {"path": "a.txt"},
                        domain="research", domain_operation_id="R1:7:call-a")

        result = executor.execute(call)

        self.assertEqual(tools.calls, [("R1", "propose_file", {"path": "a.txt"},
                                        "R1:7:call-a", 4)])
        self.assertEqual(result.status, "approval_required")
        self.assertFalse(result.side_effect_unknown)
        self.assertIn('"approval_id":"A1"', result.output)

    def test_aovs_tool_executor_stops_the_batch_after_human_approval_or_review(self):
        class FakeTools:
            def __init__(self, first_result):
                self.first_result = first_result
                self.calls = []

            def execute(self, *args):
                self.calls.append(args)
                return self.first_result

        for outcome in (
            {"status": "pending_user_approval", "approval_id": "A1"},
            {"submitted_for_human_review": True, "review_id": "H1"},
        ):
            with self.subTest(outcome=outcome):
                tools = FakeTools(outcome)
                executor = AOVSToolExecutor(tools, "R1", 4, operation_id_prefix="R1:7")
                first = ToolCall("call-a", "propose_file", {}, domain="research",
                                 domain_operation_id="R1:7:call-a")
                second = ToolCall("call-b", "read_source", {}, domain="research",
                                  domain_operation_id="R1:7:call-b")

                first_result = executor.execute(first)
                second_result = executor.execute(second)

                self.assertEqual(first_result.status, "approval_required")
                self.assertEqual(second_result.status, "not_started")
                self.assertIn("batch", second_result.error)
                self.assertEqual(len(tools.calls), 1)

    def test_runtime_pauses_approval_batch_without_starting_later_calls(self):
        class FakeTools:
            def __init__(self):
                self.calls = []

            def execute(self, _rid, name, _args, operation_id, _revision):
                self.calls.append((name, operation_id))
                return {"status": "pending_user_approval", "approval_id": "A1"}

        tools = FakeTools()
        aovs_profile = profile()
        aovs_profile["input_budget"] = 128000
        adapter = AOVSModelAdapter(
            aovs_profile, "secret", "Research instructions", tools=SPECS,
            operation_id_prefix="R1:7",
            adapter=Adapter(request_fn=lambda *_args, **_kwargs: {
                "choices": [{"finish_reason": "tool_calls", "message": {
                    "role": "assistant", "tool_calls": [
                        {"id": "call-a", "type": "function", "function": {
                            "name": "propose_file", "arguments":
                            "{\"path\":\"x\",\"content\":\"y\",\"expected_sha\":\""
                            "0000000000000000000000000000000000000000000000000000000000000000\"}"}},
                        {"id": "call-b", "type": "function", "function": {
                            "name": "read_source", "arguments": "{\"source_id\":\"S1\"}"}},
                    ]}}],
            }),
        )
        executor = AOVSToolExecutor(tools, "R1", 4, operation_id_prefix="R1:7")

        # Leave one attempt of headroom: the tool batch itself consumes the
        # first attempt, and a budget-exhausted state outranks approval in the
        # decision table, which would mask the approval terminal under test.
        result = AgentRuntime(
            adapter, executor, [{"role": "user", "content": "propose a change"}],
            tool_specs=aovs_tool_specs(), max_request_attempts=2,
            max_model_tokens=128000, policy=AllowAllPolicy(),
        ).run()

        self.assertEqual(result.status, RunStatus.WAITING_APPROVAL, result.error)
        self.assertEqual([item.status for item in result.tool_results],
                         ["approval_required", "not_started"])
        self.assertEqual(tools.calls, [("propose_file", "R1:7:call-a")])

    def test_aovs_tool_executor_rejects_mismatched_domain_binding_before_execution(self):
        class FakeTools:
            def execute(self, *_args):
                raise AssertionError("invalid binding reached domain tool executor")

        executor = AOVSToolExecutor(FakeTools(), "R1", 4, operation_id_prefix="R1:7")
        call = ToolCall("call-a", "read_source", {}, domain="research",
                        domain_operation_id="R1:8:call-a")

        result = executor.execute(call)

        self.assertEqual(result.status, "rejected")
        self.assertIn("operation id", result.error)

    def test_aovs_tool_executor_marks_ambiguous_effect_unknown(self):
        class FakeTools:
            def execute(self, *_args):
                error = AppError("result uncertain", 409, "needs_reconciliation")
                error.operation_id = "R1:7:call-a"
                raise error

        executor = AOVSToolExecutor(FakeTools(), "R1", 4, operation_id_prefix="R1:7")
        call = ToolCall("call-a", "ctfy_action", {}, domain="research",
                        domain_operation_id="R1:7:call-a")

        result = executor.execute(call)

        self.assertEqual(result.status, "unknown")
        self.assertTrue(result.side_effect_unknown)
        self.assertIn("needs_reconciliation", result.output)

    def test_aovs_tool_executor_stops_batch_after_unknown_side_effect(self):
        class FakeTools:
            def __init__(self):
                self.calls = []

            def execute(self, _rid, name, _args, operation_id, _revision):
                self.calls.append(name)
                error = AppError("result uncertain", 409, "needs_reconciliation")
                error.operation_id = operation_id
                raise error

        tools = FakeTools()
        executor = AOVSToolExecutor(tools, "R1", 4, operation_id_prefix="R1:7")
        first = ToolCall("call-a", "ctfy_action", {}, domain="research",
                         domain_operation_id="R1:7:call-a")
        second = ToolCall("call-b", "read_source", {}, domain="research",
                          domain_operation_id="R1:7:call-b")

        first_result = executor.execute(first)
        second_result = executor.execute(second)

        self.assertEqual(first_result.status, "unknown")
        self.assertTrue(first_result.side_effect_unknown)
        self.assertEqual(second_result.status, "not_started")
        self.assertEqual(tools.calls, ["ctfy_action"])

    def test_shared_runtime_journals_the_aovs_operation_binding(self):
        class FakeTools:
            def __init__(self):
                self.operation_ids = []

            def execute(self, _rid, _name, _args, operation_id, _revision):
                self.operation_ids.append(operation_id)
                return {"sources": []}

        with tempfile.TemporaryDirectory() as temporary:
            store = SQLiteRuntimeStore(Path(temporary) / "runtime.sqlite3")
            try:
                store.create_session("aovs-R1", {"runtime": "core-v1", "domain": "research"})
                tools = FakeTools()
                adapter = AOVSModelAdapter(
                    profile(), "secret", "Research instructions", tools=SPECS,
                    operation_id_prefix="R1:7",
                    adapter=Adapter(request_fn=lambda *_args, **_kwargs: {
                        "choices": [{"finish_reason": "tool_calls", "message": {
                            "role": "assistant", "tool_calls": [{
                                "id": "call-a", "type": "function", "function": {
                                    "name": "list_sources", "arguments": "{}"}},
                            ]}}],
                    }),
                )
                executor = AOVSToolExecutor(tools, "R1", 4, operation_id_prefix="R1:7")

                result = AgentRuntime(
                    adapter, executor, [{"role": "user", "content": "list sources"}],
                    tool_specs=aovs_tool_specs(), journal=store, session_id="aovs-R1",
                    max_turns=1, max_request_attempts=1, max_model_tokens=64000,
                    policy=AllowAllPolicy(),
                ).run()

                self.assertEqual(len(result.tool_results), 1, repr(result))
                self.assertEqual(result.tool_results[0].status, "executed", result.error)
                self.assertEqual(tools.operation_ids, ["R1:7:call-a"])
                self.assertEqual(store.domain_operation_bindings(result.run_id), [{
                    "session_id": "aovs-R1", "run_id": result.run_id, "call_id": "call-a",
                    "name": "list_sources", "domain": "research",
                    "operation_id": "R1:7:call-a",
                    "state": "result_committed",
                }])
            finally:
                store.close()

    def test_tool_results_keep_protocol_call_ids(self):
        adapter = AOVSModelAdapter(profile(), "secret", "instructions",
                                   adapter=Adapter(request_fn=lambda *_: {}))
        results = [ToolResult("call-a", "read_source", "lines 1-2")]

        chat = adapter.format_tool_results(results)
        responses_adapter = AOVSModelAdapter(profile("responses"), "secret", "instructions",
                                             adapter=Adapter(request_fn=lambda *_: {}))
        responses = responses_adapter.format_tool_results(results)

        self.assertEqual(chat[0]["tool_call_id"], "call-a")
        self.assertEqual(responses[0]["call_id"], "call-a")
        self.assertEqual(responses[0]["type"], "function_call_output")

    def test_provider_refusal_is_preserved_as_a_blocked_terminal_response(self):
        adapter = AOVSModelAdapter(
            profile(), "secret", "instructions",
            adapter=Adapter(request_fn=lambda *_args: {
                "choices": [{"finish_reason": "content_filter", "message": {
                    "role": "assistant", "content": None, "refusal": "Request declined"}}]},
            ),
        )

        response = adapter.complete([{"role": "user", "content": "question"}])

        self.assertTrue(response.blocked)
        self.assertEqual(response.text, "Request declined")
        self.assertEqual(response.tool_calls, ())

    def test_request_context_reserves_attempt_and_caps_output(self):
        received = []

        def request(_url, body, _headers, timeout, cancel_event=None):
            received.append((body, timeout))
            return {"choices": [{"finish_reason": "stop", "message": {
                "role": "assistant", "content": "done"}}]}

        reservations = []
        adapter = AOVSModelAdapter(profile(), "secret", "instructions",
                                   adapter=Adapter(request_fn=request))
        response = adapter.complete_with_context(
            [{"role": "user", "content": "question"}],
            ModelRequestContext(threading.Event(), lambda: reservations.append(True) or True,
                                deadline=time.monotonic() + 8, max_output_tokens=40),
        )

        self.assertEqual(reservations, [True])
        self.assertEqual(received[0][0]["max_tokens"], 40)
        self.assertLessEqual(received[0][1], 8)
        self.assertEqual(response.request_attempts, 1)

    def test_denied_or_cancelled_request_does_not_dispatch(self):
        calls = []
        adapter = AOVSModelAdapter(profile(), "secret", "instructions",
                                   adapter=Adapter(request_fn=lambda *args: calls.append(args)))
        with self.assertRaises(ModelRequestError) as denied:
            adapter.complete_with_context(
                [{"role": "user", "content": "question"}],
                ModelRequestContext(threading.Event(), lambda: False),
            )
        self.assertEqual(denied.exception.kind, ModelErrorKind.BUDGET_EXCEEDED)
        self.assertEqual(denied.exception.request_attempts, 0)

        cancelled = threading.Event()
        cancelled.set()
        with self.assertRaises(ModelRequestError) as stopped:
            adapter.complete_with_context(
                [{"role": "user", "content": "question"}],
                ModelRequestContext(cancelled, lambda: calls.append("reserved") or True),
            )
        self.assertEqual(stopped.exception.request_attempts, 0)
        self.assertEqual(calls, [])

    def test_provider_errors_are_typed_without_retrying(self):
        calls = []

        def limited(*_args):
            calls.append(True)
            error = AppError("rate limited secret", 502, "http_429")
            error.retry_after_seconds = 2.5
            raise error

        adapter = AOVSModelAdapter(profile(), "secret", "instructions",
                                   adapter=Adapter(request_fn=limited))
        with self.assertRaises(ModelRequestError) as captured:
            adapter.complete([{"role": "user", "content": "question"}])

        self.assertEqual(captured.exception.kind, ModelErrorKind.RATE_LIMIT)
        self.assertTrue(captured.exception.retryable)
        self.assertEqual(captured.exception.retry_after, 2.5)
        self.assertEqual(captured.exception.status_code, 429)
        self.assertNotIn("secret", str(captured.exception))
        self.assertEqual(len(calls), 1)

    def test_request_estimate_reserves_expected_output_tokens(self):
        adapter = AOVSModelAdapter(profile(), "secret", "instructions",
                                   adapter=Adapter(request_fn=lambda *_: {}))
        messages = [{"role": "user", "content": "question"}]

        input_only = adapter.estimate_request_tokens(messages, 0)
        reserved = adapter.estimate_request_tokens(messages, 50)

        self.assertGreaterEqual(reserved - input_only, 50)


if __name__ == "__main__":
    unittest.main()
