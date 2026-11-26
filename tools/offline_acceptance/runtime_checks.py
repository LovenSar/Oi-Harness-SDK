"""Exercise authorization and stop behavior using in-memory model and tool doubles."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable
from contextlib import closing
from itertools import count
from threading import Event

from agent_runtime.contracts import ModelResponse, RunStatus, ToolCall, ToolHookDecision
from agent_runtime.engine import AgentRuntime, RuntimeHooks
from agent_runtime.observability.metrics import error_rates
from agent_runtime.policy import ApprovalGrant, CapabilityPolicy, PolicyRequest
from agent_runtime.tools import TOOL_SPECS


_READ = ToolCall("read-fixture", "read_file", {"path": "manual.md"})
_WRITE = ToolCall("write-fixture", "write_file",
                  {"path": "mock.md", "content": "fixture", "expected_sha256": "missing"})
_FIXTURE_SPECS = {name: TOOL_SPECS[name] for name in (_READ.name, _WRITE.name)}


class _Model:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = 0

    def complete(self, _messages):
        self.calls += 1
        item = next(self.responses)
        return item() if callable(item) else item

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": ", ".join(item.status for item in results)},)


class _Tools:
    def __init__(self, lose_result: bool = False):
        self.calls = []
        self.lose_result = lose_result

    def execute(self, call: ToolCall) -> str:
        self.calls.append(call.id)
        if self.lose_result:
            raise OSError("fixture write outcome is unknown")
        return "mock outcome"


def _runtime(model: _Model, tools: _Tools, events: list, *, policy=None,
             on_tool: Callable | None = None, cancel: Event | None = None) -> AgentRuntime:
    serial = count(1)
    hooks = (RuntimeHooks(on_event=events.append) if on_tool is None
             else RuntimeHooks(before_tool=on_tool, on_event=events.append))
    return AgentRuntime(
        model, tools, [], tool_specs=_FIXTURE_SPECS, policy=policy,
        cancel_event=cancel, max_turns=4, session_id="offline-acceptance",
        uuid_factory=lambda: f"fixture-{next(serial)}",
        hooks=hooks,
    )


def _location(events: list, kind: str, *, call_id: str | None = None) -> dict | None:
    return next(({"kind": event.kind, "sequence": event.sequence, "run_id": event.run_id,
                  "phase": event.payload.get("phase"), "call_id": event.payload.get("call_id"),
                  "reason": (event.payload.get("reason") or event.payload.get("stop_reason")
                             or event.payload.get("error") or event.payload.get("action"))}
                 for event in events if event.kind == kind
                 and (call_id is None or event.payload.get("call_id") == call_id)), None)


def _stop_case(name: str) -> dict:
    cancel, events, tools = Event(), [], _Tools()

    def respond():
        if name == "invalid_model_response":
            return "malformed synthetic response"
        if name == "cancelled":
            cancel.set()
        else:
            runtime.deadline = 0
        raise TimeoutError("model stopped in the synthetic replay")

    runtime = _runtime(_Model((respond,)), tools, events, cancel=cancel)
    result = runtime.run()
    expected, event_kind = {
        "invalid_model_response": (RunStatus.PROTOCOL_ERROR, "runtime_error"),
        "cancelled": (RunStatus.CANCELLED, "run_stopped"),
        "deadline": (RunStatus.DEADLINE_EXCEEDED, "run_stopped"),
    }[name]
    location = _location(events, event_kind)
    summary = next((event.payload for event in events if event.kind == "run_summary"), {})
    passed = (result.status == expected and not tools.calls and bool(location)
              and summary.get("status") == expected.value
              and summary.get("stop_reason") == result.error and bool(result.error))
    if event_kind == "run_stopped":
        passed = (passed and location["phase"] == "model"
                  and location["reason"] == expected.value)
    return {"case": name, "expected": expected.value, "actual": result.status.value,
            "event": location, "stop_reason": result.error, "passed": int(passed)}


def event_ledger(payloads: Iterable[tuple[str, dict]]) -> sqlite3.Connection:
    database = sqlite3.connect(":memory:")
    database.execute("CREATE TABLE events (kind, payload_json, turn_id, created_at)")
    database.executemany("INSERT INTO events VALUES (?, ?, ?, ?)", (
        (kind, json.dumps(payload), f"turn-{index}", index)
        for index, (kind, payload) in enumerate(payloads)
    ))
    return database


def harness_checks() -> dict:
    stops = [_stop_case(name) for name in ("cancelled", "deadline", "invalid_model_response")]
    with closing(event_ledger(("tool_completed", {"status": status, "error_category": kind})
                              for status, kind in (("completed", ""), ("failed", "deadline"),
                                                   ("failed", "protocol"), ("completed", "")))) as db:
        rates = error_rates(db)
    rate_ok = (rates.get("tool_completed") == {"total": 4, "failed": 2, "rate": 0.5}
               and all(rates.get(f"tool_completed:{name}") == {
                   "total": 4, "failed": 1, "rate": 0.25} for name in ("deadline", "protocol")))
    return {"passed": int(rate_ok and all(item["passed"] for item in stops)),
            "stop_cases": stops, "error_rates": rates, "error_rate_passed": int(rate_ok)}


def _tool_response(calls: tuple[ToolCall, ...]) -> ModelResponse:
    return ModelResponse(text="", tool_calls=calls,
                         history_items=({"role": "assistant", "content": "fixture calls"},))


def _authorization_case(name: str, calls: tuple[ToolCall, ...], policy: CapabilityPolicy,
                        expected: tuple[str, ...], *, revoke_on_hook: bool = False) -> dict:
    hooks, events, tools = [], [], _Tools()

    def before_tool(context):
        hooks.append(context.call_id)
        if revoke_on_hook:
            policy.capabilities = frozenset()
        return ToolHookDecision(True)

    model = _Model((_tool_response(calls), ModelResponse(text="done")))
    result = _runtime(model, tools, events, policy=policy, on_tool=before_tool).run()
    actual = tuple(item.status for item in result.tool_results)
    location = (_location(events, "tool_hook_authorization_rechecked", call_id=calls[1].id)
                if revoke_on_hook else _location(events, "tool_completed"))
    trace_ok = bool(location and (not revoke_on_hook or location["reason"] == "deny"))
    expected_hooks = [calls[0].id] if revoke_on_hook else []
    return {"case": name, "expected": expected, "actual": actual,
            "hook_calls": len(hooks), "expected_hook_calls": len(expected_hooks),
            "executions": len(tools.calls),
            "event": location,
            "passed": int(actual == expected and hooks == expected_hooks
                          and not tools.calls and trace_ok)}


def _write_case(lose_result: bool) -> dict:
    first = _tool_response((_WRITE,))
    model, tools, events = _Model((first, first)), _Tools(lose_result), []
    policy = CapabilityPolicy({"filesystem.write"})
    result = _runtime(model, tools, events, policy=policy).run()
    expected = RunStatus.NEEDS_RECONCILIATION if lose_result else RunStatus.PROTOCOL_ERROR
    event = "needs_reconciliation" if lose_result else "runtime_error"
    location = _location(events, event)
    passed = (result.status == expected and tools.calls == [_WRITE.id] and bool(location)
              and model.calls == (1 if lose_result else 2))
    return {"case": "unknown_outcome" if lose_result else "duplicate_request",
            "scope": "one_in_memory_runtime_run",
            "expected": expected.value, "actual": result.status.value,
            "executions": len(tools.calls), "model_calls": model.calls, "event": location,
            "passed": int(passed)}


def tool_checks() -> dict:
    read_approval = {"filesystem.read"}
    former = CapabilityPolicy(set(), approval_required=read_approval, version="previous")
    request = PolicyRequest("offline-acceptance", "fixture", "", _READ, _FIXTURE_SPECS[_READ.name])
    expired = ApprovalGrant.from_decision(_READ, former.authorize(request), approved_by="fixture")
    bad = ToolCall(_READ.id, _READ.name, {"path": 42})
    comparisons = (
        ("invalid_arguments", (bad,), CapabilityPolicy({"filesystem.read"}), ("rejected",)),
        ("denied", (_READ,), CapabilityPolicy(set()), ("rejected",)),
        ("unapproved", (_READ,), CapabilityPolicy(set(), approval_required=read_approval),
         ("approval_required",)),
        ("expired", (_READ,), CapabilityPolicy(set(), approval_required=read_approval,
                                               grants=(expired,), version="current"),
         ("approval_required",)),
        ("mixed_batch", (_READ, _WRITE),
         CapabilityPolicy({"filesystem.read"}, approval_required={"filesystem.write"}),
         ("blocked", "approval_required")),
        ("read_only", (_WRITE,), CapabilityPolicy({"filesystem.write"}, read_only=True),
         ("rejected",)),
    )
    cases = [_authorization_case(*case) for case in comparisons]
    later = ToolCall("later-fixture", _READ.name, {"path": "glossary.md"})
    cases.append(_authorization_case(
        "revocation_before_sibling", (_READ, later), CapabilityPolicy({"filesystem.read"}),
        ("rejected", "rejected"), revoke_on_hook=True,
    ))
    cases.extend((_write_case(lose_result=True), _write_case(lose_result=False)))
    return {"passed": int(all(item["passed"] for item in cases)), "cases": cases}
