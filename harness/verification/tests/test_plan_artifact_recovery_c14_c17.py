"""C13-C17：Plan 门控、计划产物落盘读回、审批交接、三来源恢复与形式化前置证据。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from oi_core.contracts import ToolCall
from oi_core.plan_artifact import (
    PlanArtifact,
    artifact_from_state,
    parse_plan_from_messages,
    read_plan_artifact,
    recover_plan,
    write_plan_artifact,
)
from oi_core.plan_mode import (
    approval_handoff_evidence,
    apply_plan_approval,
    enter_plan,
    request_plan_approval,
)
from oi_core.policy import CapabilityPolicy, PolicyAction, PolicyRequest
from oi_core.state import PlanStep, RuntimeState
from oi_core.tools import ToolSpec, ToolEffect


WRITE = ToolSpec("writer", effect=ToolEffect.WRITE, capabilities=("filesystem.write",))
READ = ToolSpec("reader", read_only=True, parallel_safe=True, effect=ToolEffect.READ,
                capabilities=("filesystem.read",))


def _policy():
    return CapabilityPolicy({"filesystem.read", "filesystem.write"},
                            workspace="/w")


def _plan_state():
    return RuntimeState(plan=[
        PlanStep("recon", "map endpoints", "done", ["one route"]),
        PlanStep("probe", "test input", "active"),
    ], phase="execute")


class PlanGateTests(unittest.TestCase):
    def test_plan_gate_read_only_then_approved_write(self) -> None:
        state = _plan_state()
        policy = _policy()
        policy = enter_plan(state, policy, mode="default", auto_gate_open=True)
        self.assertEqual(state.phase, "plan")
        self.assertTrue(policy.read_only)
        read_request = PolicyRequest("s", "r", "/w", ToolCall("c1", "reader", {}), READ)
        write_request = PolicyRequest("s", "r", "/w", ToolCall("c2", "writer", {}), WRITE)
        self.assertEqual(policy.authorize(read_request).action, PolicyAction.ALLOW)
        self.assertEqual(policy.authorize(write_request).action, PolicyAction.DENY)
        self.assertEqual(policy.authorize(write_request).rule_id, "read_only_mode")

        call, decision = request_plan_approval(state)
        self.assertEqual(decision.action, PolicyAction.REQUIRE_APPROVAL)
        approved = apply_plan_approval(state, policy, call, decision,
                                       approved_by="tester")
        self.assertEqual(state.phase, "execute")
        self.assertFalse(approved.read_only)
        self.assertEqual(approved.authorize(write_request).action, PolicyAction.ALLOW)
        evidence = approval_handoff_evidence(state, call, decision)
        self.assertEqual(evidence["approval"], "approved")
        self.assertEqual(evidence["approved_by"], "tester")
        self.assertEqual(evidence["phase_after"], "execute")
        self.assertEqual(evidence["plan_sha256"], decision.arguments_sha256)

    def test_auto_mode_falls_back_when_gate_closes(self) -> None:
        state = _plan_state()
        policy = enter_plan(state, _policy(), mode="auto", auto_gate_open=True)
        call, decision = request_plan_approval(state)
        approved = apply_plan_approval(state, policy, call, decision,
                                       approved_by="tester", auto_gate_open=False)
        self.assertEqual(state.phase, "execute")
        self.assertEqual(state.pre_plan_mode["mode"], "default")
        self.assertFalse(approved.read_only)

    def test_tampered_plan_seal_is_rejected(self) -> None:
        state = _plan_state()
        policy = enter_plan(state, _policy())
        call, decision = request_plan_approval(state)
        state.pre_plan_mode["plan_sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            apply_plan_approval(state, policy, call, decision, approved_by="tester")

    def test_blank_approver_keeps_plan_phase(self) -> None:
        state = _plan_state()
        policy = enter_plan(state, _policy())
        call, decision = request_plan_approval(state)
        result = apply_plan_approval(state, policy, call, decision, approved_by=" ")
        self.assertEqual(state.phase, "plan")
        self.assertTrue(result.read_only)


class PlanArtifactRecoveryTests(unittest.TestCase):
    def test_artifact_round_trip_has_all_required_fields(self) -> None:
        state = _plan_state()
        artifact = artifact_from_state(
            state, goal="verify target", plan_id="p1",
            approvals=({"approved_by": "tester", "seal": "abc"},))
        data = artifact.to_dict()
        for key in ("version", "plan_id", "goal", "phase", "revision",
                    "updated_at", "steps", "approvals", "metadata"):
            self.assertIn(key, data)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "PLAN.json"
            digest = write_plan_artifact(path, artifact)
            self.assertEqual(len(digest), 64)
            loaded = read_plan_artifact(path)
            self.assertEqual(loaded.to_dict(), data)
            self.assertEqual(loaded.digest(), artifact.digest())
            raw = json.loads(path.read_text(encoding="utf-8"))
            raw["goal"] = "tampered"
            path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaises(ValueError):
                read_plan_artifact(path)

    def test_recovery_prefers_file_then_checkpoint_then_messages(self) -> None:
        state = _plan_state()
        artifact = artifact_from_state(state, goal="g", plan_id="p1")
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "PLAN.json"
            write_plan_artifact(path, artifact)
            result = recover_plan(plan_file=path, checkpoint=state.to_dict())
            self.assertEqual(result.source, "file")
            self.assertEqual([step.id for step in result.steps], ["recon", "probe"])
            path.write_text("{broken", encoding="utf-8")
            result = recover_plan(plan_file=path, checkpoint=state.to_dict())
            self.assertEqual(result.source, "checkpoint")
            self.assertEqual(result.steps[0].status, "done")
            self.assertTrue(any(item.startswith("file:invalid") for item in result.attempts))

        messages = [
            {"role": "assistant", "content": "1. [pending] first step\n2. [done] second step"},
        ]
        result = recover_plan(messages=messages)
        self.assertEqual(result.source, "messages")
        self.assertEqual([step.goal for step in result.steps],
                         ["first step", "second step"])
        self.assertEqual(parse_plan_from_messages(messages)[1].status, "done")
        empty = recover_plan(messages=[{"role": "user", "content": "no plan"}])
        self.assertEqual(empty.source, "empty")
        self.assertEqual(empty.steps, ())

    def test_recovery_parses_embedded_artifact_json(self) -> None:
        artifact = artifact_from_state(_plan_state(), goal="g", plan_id="p2")
        content = "PLAN_ARTIFACT: " + json.dumps(artifact.to_dict())
        steps = parse_plan_from_messages([{"role": "assistant", "content": content}])
        self.assertEqual([step.id for step in steps], ["recon", "probe"])


if __name__ == "__main__":
    unittest.main()