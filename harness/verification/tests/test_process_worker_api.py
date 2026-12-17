"""Parent-broker RPC facade contract tests."""
from __future__ import annotations

import unittest
import json

from pydantic import BaseModel, Field
from oi_core.contracts import (
    ModelResponse,
    ProtocolError,
    RuntimeEvent,
    ToolCall,
    ToolResult,
)
from oi_core.policy import PolicyAction, PolicyDecision, PolicyRequest, arguments_digest
from oi_core.tasks.process_worker_api import (
    WorkerJournal,
    WorkerPolicy,
    WorkerRequestBudget,
    WorkerToolExecutor,
    from_wire,
    tool_specs_from_wire,
    tool_specs_to_wire,
    to_wire,
)
from oi_core.tools import ToolEffect, ToolInputContract, ToolSpec


class _Channel:
    def __init__(self, *, accept_budget: bool = True, decision=None):
        self.calls = []
        self.accept_budget = accept_budget
        self.next_request_id = 0
        self.next_preflight_id = 0
        self.decision = decision

    def request(self, operation, payload=None):
        payload = dict(payload or {})
        self.calls.append((operation, payload))
        if operation == "budget_begin":
            if not self.accept_budget:
                return {"accepted": False, "request_id": None}
            self.next_request_id += 1
            return {"accepted": True, "request_id": self.next_request_id}
        if operation == "budget_attempt":
            return {"accepted": self.accept_budget,
                    "request_id": payload["request_id"]}
        if operation == "budget_settle":
            return {"charged": payload["tokens"],
                    "request_id": payload["request_id"]}
        if operation == "tool":
            call = from_wire(payload["call"])
            return to_wire(ToolResult(call.id, call.name, "tool output"))
        if operation == "tool_preflight":
            call = from_wire(payload["call"])
            self.next_preflight_id += 1
            return {
                "ok": True,
                "call_id": call.id,
                "normalized_call": to_wire(call),
                "preflight": {
                    "receipt": f"test-receipt-{self.next_preflight_id}",
                    "arguments_sha256": arguments_digest(call),
                },
            }
        if operation == "policy":
            return to_wire(self.decision)
        if operation == "journal":
            method = payload["method"]
            args = payload["args"]
            if method == "append_event":
                return {"ok": True, "value": args[0]}
            if method == "commit_model_response":
                response = from_wire(args[0])
                return {"ok": True, "value": to_wire(response)}
            return {"ok": True, "value": None}
        raise AssertionError(f"unexpected operation: {operation}")


class ProcessWorkerFacadeTests(unittest.TestCase):
    def test_limited_budget_uses_one_request_id_for_attempt_and_settlement(self):
        channel = _Channel()
        budget = WorkerRequestBudget(2, 100, channel)

        budget.begin_request()
        self.assertTrue(budget.reserve_attempt(25))
        self.assertEqual(budget.settle_request(12, 5), 17)

        self.assertEqual(budget.attempts_used, 1)
        self.assertEqual(budget.tokens_used, 17)
        self.assertEqual([operation for operation, _payload in channel.calls],
                         ["budget_begin", "budget_attempt", "budget_settle"])
        request_ids = [payload["request_id"] for operation, payload in channel.calls
                       if operation != "budget_begin"]
        self.assertEqual(request_ids, [1, 1])

    def test_unlimited_token_budget_still_closes_its_remote_request(self):
        channel = _Channel()
        budget = WorkerRequestBudget(2, None, channel)

        self.assertTrue(budget.reserve_attempt())
        self.assertEqual(budget.settle_request(12, 3), 0)

        self.assertEqual([operation for operation, _payload in channel.calls],
                         ["budget_begin", "budget_attempt", "budget_settle"])
        self.assertEqual(channel.calls[1][1]["request_id"], 1)
        self.assertEqual(channel.calls[2][1]["request_id"], 1)

    def test_parent_budget_denial_rolls_back_local_attempt(self):
        channel = _Channel(accept_budget=False)
        budget = WorkerRequestBudget(2, None, channel)

        self.assertFalse(budget.reserve_attempt())
        self.assertEqual(budget.attempts_used, 0)
        self.assertEqual(budget.exhausted_reason, "parent_budget")

    def test_policy_and_tool_values_round_trip(self):
        spec = ToolSpec("write_file", ("path", "content"),
                        effect=ToolEffect.WRITE,
                        capabilities=("filesystem.write",))
        call = ToolCall("call-1", "write_file", {"path": "x", "content": "y"})
        decision = PolicyDecision(
            PolicyAction.ALLOW, "v1", "allow", arguments_sha256="digest",
            workspace="work", required_capabilities=("filesystem.write",),
            call_id=call.id, tool_name=call.name)
        channel = _Channel(decision=decision)
        policy = WorkerPolicy(channel, session_id="s", run_id="r",
                              workspace="work", version="v1")
        executor = WorkerToolExecutor(channel, session_id="s", workspace="work")
        executor.bind_runtime(type("Runtime", (), {"run_id": "r"})())
        prepared_call = executor.preflight(call)
        restored = policy.authorize(
            PolicyRequest("s", "r", "work", prepared_call, spec))
        result = executor.execute(prepared_call)
        specs = tool_specs_from_wire(tool_specs_to_wire({spec.name: spec}))

        self.assertEqual(restored, decision)
        self.assertEqual(result.output, "tool output")
        self.assertEqual(specs[spec.name], spec)
        self.assertEqual([operation for operation, _payload in channel.calls
                          if operation in {"tool_preflight", "policy", "tool"}],
                         ["tool_preflight", "policy", "tool"])
        self.assertEqual(channel.calls[1][1]["preflight"],
                         channel.calls[2][1]["preflight"])

    def test_worker_repreflight_replaces_receipt_after_arguments_change(self):
        channel = _Channel()
        executor = WorkerToolExecutor(channel, session_id="s", workspace="work")
        executor.bind_runtime(type("Runtime", (), {"run_id": "r"})())
        original = ToolCall("changed-call", "lookup", {"value": "before"})
        first = executor.preflight(original)
        changed = ToolCall(
            first.id, first.name, {"value": "after"}, native=first.native)

        prepared = executor.preflight(changed)
        decision = PolicyDecision(
            PolicyAction.ALLOW, "v1", "allow",
            arguments_sha256=arguments_digest(prepared), workspace="work",
            call_id=prepared.id, tool_name=prepared.name)
        channel.decision = decision
        policy = WorkerPolicy(channel, session_id="s", run_id="r",
                              workspace="work", version="v1")
        restored = policy.authorize(PolicyRequest(
            "s", "r", "work", prepared,
            ToolSpec("lookup", required=("value",), read_only=True,
                     effect=ToolEffect.READ)))
        executor.execute(prepared)

        preflight_calls = [payload for operation, payload in channel.calls
                           if operation == "tool_preflight"]
        policy_payload = next(payload for operation, payload in channel.calls
                              if operation == "policy")
        tool_payload = next(payload for operation, payload in channel.calls
                            if operation == "tool")
        self.assertEqual(preflight_calls[1]["previous_preflight"],
                         first.native["_oi_parent_tool_preflight"])
        self.assertNotEqual(
            first.native["_oi_parent_tool_preflight"],
            prepared.native["_oi_parent_tool_preflight"])
        self.assertEqual(policy_payload["preflight"],
                         prepared.native["_oi_parent_tool_preflight"])
        self.assertEqual(tool_payload["preflight"], policy_payload["preflight"])
        self.assertEqual(restored, decision)

    def test_journal_proxy_returns_typed_events(self):
        event = RuntimeEvent("event-1", "session", "run", "turn", 1,
                             "model_completed", {"turn": 1})
        channel = _Channel()
        restored = WorkerJournal(channel).append_event(event)

        self.assertEqual(restored, event)
        self.assertEqual(channel.calls[0][0], "journal")
        self.assertEqual(channel.calls[0][1]["method"], "append_event")

    def test_tool_call_argument_error_round_trips_and_stays_distinct(self):
        empty_call = ToolCall("empty", "lookup", {})
        error_text = "arguments were not valid JSON"
        error_call = ToolCall("error", "lookup", {}, argument_error=error_text)

        empty_wire = to_wire(empty_call)
        error_wire = to_wire(error_call)
        self.assertEqual(empty_wire["argument_error"], "")
        self.assertEqual(error_wire["argument_error"], error_text)

        empty_restored = from_wire(empty_wire)
        error_restored = from_wire(error_wire)
        self.assertEqual(empty_restored.argument_error, "")
        self.assertEqual(error_restored.argument_error, error_text)

        for _ in range(3):
            error_restored = from_wire(to_wire(error_restored))
        self.assertEqual(error_restored.argument_error, error_text)

    def test_nested_model_response_keeps_argument_error_through_journal(self):
        error_text = "arguments were not valid JSON"
        response = ModelResponse(
            text="tool call response",
            tool_calls=(ToolCall("call-1", "lookup", {},
                                 argument_error=error_text),),
            history_items=({"role": "assistant", "content": "tool call"},),
            metrics={"nested": {"attempts": [1, 2]}},
        )
        channel = _Channel()

        restored = WorkerJournal(channel).commit_model_response(response)

        self.assertEqual(restored, response)
        self.assertEqual(restored.tool_calls[0].argument_error, error_text)
        sent_response = channel.calls[0][1]["args"][0]
        self.assertEqual(sent_response["tool_calls"][0]["argument_error"],
                         error_text)

    def test_tool_call_argument_error_rejects_invalid_wire_values(self):
        base_wire = {
            "__type__": "ToolCall",
            "id": "call-1",
            "name": "lookup",
            "arguments": {},
        }

        for invalid_value in (None, 0, False, [], {}, "x" * 1001):
            with self.subTest(value_type=type(invalid_value).__name__):
                with self.assertRaises(ProtocolError):
                    from_wire({**base_wire, "argument_error": invalid_value})

    def test_legacy_wire_defaults_and_tool_spec_array_fields(self):
        legacy_call = from_wire({
            "__type__": "ToolCall",
            "id": "legacy-call",
            "name": "lookup",
            "arguments": {},
        })
        self.assertEqual(legacy_call.argument_error, "")

        spec = ToolSpec(
            "search",
            required=("query",),
            optional=("paths",),
            array_fields=("paths",),
        )
        wire_spec = to_wire(spec)
        self.assertEqual(wire_spec["array_fields"], ["paths"])
        self.assertEqual(from_wire(wire_spec), spec)

        legacy_spec = dict(wire_spec)
        legacy_spec.pop("array_fields")
        self.assertEqual(from_wire(legacy_spec).array_fields, ())

    def test_tool_spec_wire_keeps_only_the_json_schema(self):
        class CountArguments(BaseModel):
            count: int = Field(strict=True, ge=3)

        spec = ToolSpec("count", input_contract=ToolInputContract(CountArguments))
        wire = tool_specs_to_wire({spec.name: spec})
        encoded = json.dumps(wire, sort_keys=True)
        restored = tool_specs_from_wire(wire)[spec.name]

        self.assertIn('"input_schema"', encoded)
        self.assertNotIn("input_type", encoded)
        self.assertIsNone(restored.input_contract.input_type)
        self.assertIsNone(restored.input_contract.compatibility_normalizer)
        self.assertEqual(
            restored.input_contract.json_schema, wire[0]["input_schema"])
        self.assertEqual(tool_specs_to_wire({spec.name: restored}), wire)

    def test_tool_call_wire_rejects_explicit_non_mapping_arguments(self):
        base_wire = {"__type__": "ToolCall", "id": "call-1", "name": "lookup"}
        self.assertEqual(dict(from_wire(base_wire).arguments), {})
        for invalid_arguments in (None, 0, False, [], ""):
            with self.subTest(value=invalid_arguments):
                with self.assertRaises(TypeError):
                    from_wire({**base_wire, "arguments": invalid_arguments})


if __name__ == "__main__":
    unittest.main()
