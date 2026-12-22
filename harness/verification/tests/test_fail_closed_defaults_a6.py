"""A6 缺省即拒绝：默认安全方向用 Hypothesis 属性钉死。"""
from __future__ import annotations

import unittest
from typing import Any, Mapping, Sequence

from hypothesis import given, settings, strategies as st

from oi_core.contracts import ModelResponse, RunStatus, ToolCall, ToolResult
from oi_core.engine import AgentRuntime
from oi_core.policy import (
    ApprovalGrant,
    CapabilityPolicy,
    PolicyAction,
    PolicyRequest,
    arguments_digest,
)
from oi_core.tools import TOOL_SPECS, ToolEffect, ToolSpec, read_only_tool_names


def _request(spec: ToolSpec, capabilities: set[str] | frozenset[str] = frozenset(),
             read_only: bool = False, approval_required: frozenset[str] = frozenset(),
             grants: tuple[ApprovalGrant, ...] = (), *,
             call_args: Mapping[str, Any] | None = None,
             workspace: str = "/w", policy_version: str = "p1") -> PolicyRequest:
    call = ToolCall("c1", spec.name, dict(call_args or {}))
    return PolicyRequest("s1", "r1", workspace, call, spec), CapabilityPolicy(
        frozenset(capabilities), approval_required=approval_required,
        grants=grants, read_only=read_only, workspace=workspace,
        version=policy_version)


class DefaultDenyPropertyTests(unittest.TestCase):
    @given(
        name=st.text(alphabet="abcdefghij", min_size=1, max_size=8),
        capabilities=st.sets(st.text(alphabet="abcdefghij", min_size=1, max_size=6),
                             min_size=1, max_size=4),
        extra=st.sets(st.text(alphabet="abcdefghij", min_size=1, max_size=6),
                      max_size=4),
        approval_required=st.sets(st.text(alphabet="abcdefghij", min_size=1, max_size=6),
                                  max_size=3),
    )
    @settings(max_examples=120, deadline=None)
    def test_no_granted_capability_never_allows(self, name: str, capabilities: set[str],
                                               extra: set[str], approval_required: set[str]) -> None:
        caps = tuple(sorted(capabilities))
        spec = ToolSpec(name=name, capabilities=caps)
        grant_pool = frozenset(approval_required & capabilities)
        request, policy = _request(
            spec, read_only=False, approval_required=grant_pool)
        decision = policy.authorize(request)
        self.assertIn(decision.action, (PolicyAction.DENY, PolicyAction.REQUIRE_APPROVAL))
        self.assertNotEqual(decision.action, PolicyAction.ALLOW)
        if frozenset(caps).issubset(grant_pool):
            self.assertEqual(decision.action, PolicyAction.REQUIRE_APPROVAL)
            self.assertEqual(decision.rule_id, "approval_required")
        else:
            self.assertEqual(decision.action, PolicyAction.DENY)
            self.assertTrue(any(c not in grant_pool for c in caps))

    @given(
        name=st.text(alphabet="abc", min_size=1, max_size=4),
        missing=st.sets(st.text(alphabet="abcdefghij", min_size=1, max_size=6),
                        min_size=1, max_size=3),
        granted=st.sets(st.text(alphabet="abcdefghij", min_size=1, max_size=6),
                        max_size=4),
        approval_required=st.sets(st.text(alphabet="abcdefghij", min_size=1, max_size=6),
                                  min_size=0, max_size=4),
    )
    @settings(max_examples=120, deadline=None)
    def test_partial_capabilities_still_never_allow(self, name: str, missing: set[str],
                                                    granted: set[str],
                                                    approval_required: set[str]) -> None:
        spec = ToolSpec(name=name, capabilities=tuple(sorted(missing)))
        request, policy = _request(
            spec, read_only=False, approval_required=frozenset(approval_required))
        decision = policy.authorize(request)
        self.assertNotEqual(decision.action, PolicyAction.ALLOW)
        if missing.issubset(approval_required):
            self.assertEqual(decision.action, PolicyAction.REQUIRE_APPROVAL)
        else:
            self.assertEqual(decision.action, PolicyAction.DENY)

    def test_tool_spec_defaults_are_fail_closed(self) -> None:
        spec = ToolSpec(name="anything")
        self.assertFalse(spec.read_only)
        self.assertFalse(spec.parallel_safe)
        self.assertFalse(spec.concurrent_safe)
        self.assertFalse(spec.network)
        self.assertFalse(spec.retry_safe)
        self.assertFalse(spec.micro_compactable)
        self.assertEqual(spec.effect, ToolEffect.UNKNOWN)
        self.assertEqual(spec.capabilities, ())
        self.assertNotIn("anything", read_only_tool_names({"anything": spec}))
        request, policy = _request(spec)
        decision = policy.authorize(request)
        self.assertEqual(decision.action, PolicyAction.DENY)
        self.assertEqual(decision.rule_id, "capability_metadata_missing")

    @given(
        name=st.text(alphabet="abcdefghij", min_size=1, max_size=8),
        capabilities=st.sets(st.text(alphabet="abcdefghij", min_size=1, max_size=6),
                             min_size=1, max_size=4),
        read_only_flag=st.booleans(),
        effect=st.sampled_from(list(ToolEffect)),
    )
    @settings(max_examples=100, deadline=None)
    def test_read_only_mode_denies_every_non_read_only_spec(
            self, name: str, capabilities: set[str], read_only_flag: bool,
            effect: ToolEffect) -> None:
        spec = ToolSpec(name=name, capabilities=tuple(sorted(capabilities)),
                        read_only=read_only_flag, parallel_safe=read_only_flag,
                        effect=effect)
        request, policy = _request(spec, capabilities=capabilities, read_only=True)
        decision = policy.authorize(request)
        is_read_only = name in read_only_tool_names({name: spec})
        if is_read_only:
            self.assertEqual(decision.action, PolicyAction.ALLOW)
        else:
            self.assertEqual(decision.action, PolicyAction.DENY)
            self.assertEqual(decision.rule_id, "read_only_mode")

    @given(
        tool_name=st.text(alphabet="abcdefghij", min_size=1, max_size=6),
        spec_caps=st.sets(st.text(alphabet="abcdefghij", min_size=1, max_size=6),
                          min_size=1, max_size=3),
        grant_call=st.text(alphabet="xyz", min_size=1, max_size=4),
        grant_tool=st.text(alphabet="xyz", min_size=1, max_size=4),
        grant_digest=st.text(alphabet="0123456789abcdef", min_size=1, max_size=64),
        grant_workspace=st.text(alphabet="xyzw/", min_size=1, max_size=8),
        grant_policy=st.text(alphabet="pqr", min_size=1, max_size=4),
        approved_by=st.text(alphabet="xyz", min_size=1, max_size=4),
    )
    @settings(max_examples=100, deadline=None)
    def test_mismatched_grant_never_allows(self, tool_name: str, spec_caps: set[str],
                                           grant_call: str, grant_tool: str,
                                           grant_digest: str, grant_workspace: str,
                                           grant_policy: str, approved_by: str) -> None:
        caps = tuple(sorted(spec_caps))
        spec = ToolSpec(name=tool_name, capabilities=caps)
        args = {"key": "value"}
        grant = ApprovalGrant(grant_call, grant_tool, grant_digest,
                              grant_workspace, grant_policy, approved_by)
        request, policy = _request(spec)  # no capabilities
        policy = CapabilityPolicy(frozenset(), approval_required=frozenset(caps),
                                  grants=(grant,), workspace="/w", version="p1")
        decision = policy.authorize(request)
        exact = (grant_call == "c1" and grant_tool == tool_name
                 and grant_digest == arguments_digest(request.call)
                 and grant_workspace == "/w" and grant_policy == "p1")
        if exact:
            self.assertEqual(decision.action, PolicyAction.ALLOW)
        else:
            self.assertEqual(decision.action, PolicyAction.REQUIRE_APPROVAL)
            self.assertNotEqual(decision.action, PolicyAction.ALLOW)

    def test_exact_grant_is_one_call_only(self) -> None:
        spec = ToolSpec(name="remember", capabilities=("memory.write",))
        policy = CapabilityPolicy(frozenset(), approval_required=frozenset({"memory.write"}),
                                  workspace="/w", version="p1")
        request, _ = _request(spec, call_args={"note": "a"})
        first = policy.authorize(request)
        self.assertEqual(first.action, PolicyAction.REQUIRE_APPROVAL)
        grant = ApprovalGrant.from_decision(request.call, first, "tester")
        allowed = policy.with_grant(grant).authorize(request)
        self.assertEqual(allowed.action, PolicyAction.ALLOW)
        other_args = PolicyRequest("s1", "r1", "/w",
                                   ToolCall("c1", "remember", {"note": "b"}), spec)
        self.assertEqual(policy.with_grant(grant).authorize(other_args).action,
                         PolicyAction.REQUIRE_APPROVAL)
        other_call = PolicyRequest("s1", "r1", "/w",
                                   ToolCall("c2", "remember", {"note": "a"}), spec)
        self.assertEqual(policy.with_grant(grant).authorize(other_call).action,
                         PolicyAction.REQUIRE_APPROVAL)


class _DenyModel:
    def __init__(self) -> None:
        self.turn = 0

    @staticmethod
    def _history(call: ToolCall) -> tuple[dict[str, Any], ...]:
        return ({"role": "assistant", "content": "",
                 "tool_calls": [{"id": call.id, "name": call.name,
                                 "arguments": dict(call.arguments)}]},)

    def complete(self, messages: Sequence[Mapping[str, Any]]) -> ModelResponse:
        return self.complete_with_context(messages, None)

    def complete_with_context(self, messages: Sequence[Mapping[str, Any]],
                              ctx: Any = None) -> ModelResponse:
        self.turn += 1
        if self.turn == 1:
            call = ToolCall("c1", "write_something", {"x": 1})
            return ModelResponse(text="call", tool_calls=(call,),
                                 history_items=self._history(call),
                                 finish_reason="tool_calls")
        return ModelResponse(text="done", history_items=(
            {"role": "assistant", "content": "done"},))

    @staticmethod
    def format_tool_results(results: Any) -> tuple[dict[str, Any], ...]:
        return ({"role": "user", "content": [
            {"id": r.call_id, "name": r.name, "status": r.status,
             "output": r.output} for r in results]},)


class _ExecProbe:
    def __init__(self) -> None:
        self.executed: list[str] = []

    def execute(self, call: ToolCall) -> str:
        self.executed.append(call.name)
        return "executed"

    @staticmethod
    def format_tool_results(results: Any) -> tuple[dict[str, Any], ...]:
        return _DenyModel.format_tool_results(results)


class RuntimeDefaultDenyTests(unittest.TestCase):
    def test_runtime_without_policy_denies_tool_calls(self) -> None:
        spec = ToolSpec("write_something", read_only=True, parallel_safe=True,
                        effect=ToolEffect.READ, capabilities=("filesystem.write",))
        tools = _ExecProbe()
        runtime = AgentRuntime(
            _DenyModel(), tools, [{"role": "user", "content": "go"}],
            tool_specs={spec.name: spec}, max_parallel_tools=1)
        self.assertIsInstance(runtime.policy, CapabilityPolicy)
        self.assertEqual(runtime.policy.capabilities, frozenset())
        result = runtime.run()
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(tools.executed, [])

    def test_every_builtin_spec_denied_by_default_policy(self) -> None:
        policy = CapabilityPolicy(frozenset())
        for name, spec in TOOL_SPECS.items():
            self.assertTrue(spec.capabilities, f"{name} has no declared capabilities")
            request = PolicyRequest("s", "r", "/w", ToolCall("c", name, {}), spec)
            decision = policy.authorize(request)
            self.assertEqual(decision.action, PolicyAction.DENY, name)
            self.assertNotEqual(decision.action, PolicyAction.ALLOW, name)


if __name__ == "__main__":
    unittest.main()