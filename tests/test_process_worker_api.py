"""Parent-broker RPC facade contract tests."""
from __future__ import annotations

import unittest

from oi_core.contracts import RuntimeEvent, ToolCall, ToolResult
from oi_core.policy import PolicyAction, PolicyDecision, PolicyRequest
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
from oi_core.tools import ToolEffect, ToolSpec


class _Channel:
    def __init__(self, *, accept_budget: bool = True, decision=None):
        self.calls = []
        self.accept_budget = accept_budget
        self.next_request_id = 0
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
        if operation == "policy":
            return to_wire(self.decision)
        if operation == "journal":
            method = payload["method"]
            args = payload["args"]
            if method == "append_event":
                return {"ok": True, "value": args[0]}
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
        restored = policy.authorize(PolicyRequest("s", "r", "work", call, spec))
        result = WorkerToolExecutor(
            channel, session_id="s", workspace="work").execute(call)
        specs = tool_specs_from_wire(tool_specs_to_wire({spec.name: spec}))

        self.assertEqual(restored, decision)
        self.assertEqual(result.output, "tool output")
        self.assertEqual(specs[spec.name], spec)

    def test_journal_proxy_returns_typed_events(self):
        event = RuntimeEvent("event-1", "session", "run", "turn", 1,
                             "model_completed", {"turn": 1})
        channel = _Channel()
        restored = WorkerJournal(channel).append_event(event)

        self.assertEqual(restored, event)
        self.assertEqual(channel.calls[0][0], "journal")
        self.assertEqual(channel.calls[0][1]["method"], "append_event")


if __name__ == "__main__":
    unittest.main()
