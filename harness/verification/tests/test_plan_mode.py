"""Plan 阶段状态、进入、审批与退出复检。"""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from agent_runtime.contracts import ToolCall
from agent_runtime.plan_mode import (
    apply_plan_approval,
    apply_saved_plan_phase,
    exit_plan,
    request_plan_approval,
)
from agent_runtime.policy import CapabilityPolicy, PolicyAction, PolicyRequest
from agent_runtime.state import PlanStep, RuntimeState
from agent_runtime.tools import TOOL_SPECS
from adapters.ctf.tools import merged_tool_specs


class PlanPhaseStateTests(unittest.TestCase):
    def test_phase_and_pre_plan_mode_round_trip(self):
        state = RuntimeState(
            challenge_id="C1",
            phase="plan",
            pre_plan_mode={"mode": "auto", "capabilities": ["filesystem.read"],
                           "auto_gate_open": True},
            plan=[PlanStep("recon", "map")],
        )
        restored = RuntimeState.from_dict(json.loads(json.dumps(state.to_dict())))

        self.assertEqual(restored.phase, "plan")
        self.assertEqual(restored.pre_plan_mode["mode"], "auto")
        self.assertEqual(restored.pre_plan_mode["capabilities"], ["filesystem.read"])
        self.assertEqual(restored.plan[0].id, "recon")
        self.assertIn("phase", state.to_dict())
        self.assertIn("pre_plan_mode", state.to_dict())

    def test_legacy_archive_defaults_to_execute(self):
        restored = RuntimeState.from_dict({"challenge_id": "legacy", "turn": 4})

        self.assertEqual(restored.phase, "execute")
        self.assertIsNone(restored.pre_plan_mode)
        self.assertEqual(restored.turn, 4)

    def test_new_state_starts_in_execute(self):
        state = RuntimeState()

        self.assertEqual(state.phase, "execute")
        self.assertIsNone(state.pre_plan_mode)

    def test_invalid_phase_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "phase"):
            RuntimeState(phase="other")
        with self.assertRaisesRegex(ValueError, "phase"):
            RuntimeState.from_dict({"phase": "other"})


class PlanPhaseEntryTests(unittest.TestCase):
    def _policy(self):
        return CapabilityPolicy(
            {"filesystem.read", "filesystem.write", "platform.submit"},
            workspace="C:/work")

    def _request(self, name, arguments):
        # The CTF tools live in adapters/ctf; the kernel table holds only the
        # domain-neutral ones.
        return PolicyRequest(
            "session", "run", "C:/work", ToolCall("call", name, arguments),
            merged_tool_specs(TOOL_SPECS)[name])

    def test_switch_defaults_off_and_keeps_the_same_policy(self):
        state = RuntimeState()
        policy = self._policy()
        result = apply_saved_plan_phase(state, policy, {}, environ={})

        self.assertIs(result, policy)
        self.assertEqual(state.phase, "execute")
        self.assertIsNone(state.pre_plan_mode)
        self.assertFalse(result.read_only)

    def test_plan_phase_denies_writes_and_allows_reads(self):
        state = RuntimeState()
        result = apply_saved_plan_phase(
            state, self._policy(), {"plan_mode": "on"}, environ={})
        read = result.authorize(self._request("read_file", {"path": "a"}))
        write = result.authorize(self._request(
            "write_file", {"path": "a", "content": "b", "expected_sha256": "abc"}))
        submit = result.authorize(self._request("submit_flag", {"flag": "FLAG{x}"}))

        self.assertEqual(state.phase, "plan")
        self.assertTrue(result.read_only)
        self.assertEqual(read.action, PolicyAction.ALLOW)
        self.assertEqual(write.action, PolicyAction.DENY)
        self.assertEqual(write.rule_id, "read_only_mode")
        self.assertEqual(submit.action, PolicyAction.DENY)
        self.assertEqual(submit.rule_id, "read_only_mode")
        self.assertIn("read_file", state.pre_plan_mode["read_only_tools"])
        self.assertNotIn("write_file", state.pre_plan_mode["read_only_tools"])
        self.assertNotIn("submit_flag", state.pre_plan_mode["read_only_tools"])

    def test_skip_switch_stays_in_execute(self):
        state = RuntimeState()
        policy = self._policy()
        result = apply_saved_plan_phase(
            state, policy, {"plan_mode": "on", "plan_skip": "yes"}, environ={})

        self.assertIs(result, policy)
        self.assertEqual(state.phase, "execute")

    def test_adapter_applies_the_phase_before_the_loop(self):
        source = Path("harness/src/agent_runtime/domains/ctf_run_adapter.py").read_text(encoding="utf-8")
        self.assertIn("apply_saved_plan_phase(self.state, self.policy, self.task)", source)

    def test_oi_env_flags_and_custom_prefix(self):
        state = RuntimeState(plan=[PlanStep("recon", "map")])
        policy = self._policy()
        res = apply_saved_plan_phase(
            state, policy, {}, environ={"OI_PLAN_MODE": "on", "OI_PERMISSION_MODE": "auto"})
        self.assertEqual(state.phase, "plan")
        self.assertTrue(res.read_only)
        self.assertEqual(state.pre_plan_mode["mode"], "auto")

        custom_state = RuntimeState(plan=[PlanStep("recon", "map")])
        res2 = apply_saved_plan_phase(
            custom_state, policy, {},
            environ={"CUSTOM_PLAN_MODE": "1", "CUSTOM_PLAN_AUTO_APPROVE": "yes"},
            env_prefix="CUSTOM_")
        self.assertEqual(custom_state.phase, "execute")
        self.assertFalse(res2.read_only)


class PlanApprovalTests(unittest.TestCase):
    def _entered(self):
        state = RuntimeState(plan=[PlanStep("recon", "map"), PlanStep("probe", "test")])
        policy = apply_saved_plan_phase(
            state,
            CapabilityPolicy({"filesystem.read", "filesystem.write"}, workspace="C:/work"),
            {"plan_mode": "on"}, environ={})
        return state, policy

    def test_unapproved_plan_stays_in_plan_until_grant(self):
        state, policy = self._entered()
        call, decision = request_plan_approval(state)

        self.assertEqual(decision.action, PolicyAction.REQUIRE_APPROVAL)
        self.assertEqual(state.phase, "plan")
        self.assertEqual(state.pre_plan_mode["approval"], "pending")

        rejected = apply_plan_approval(state, policy, call, decision, approved_by="")
        self.assertEqual(state.phase, "plan")
        self.assertTrue(rejected.read_only)

        approved = apply_plan_approval(
            state, policy, call, decision, approved_by="operator")
        self.assertEqual(state.phase, "execute")
        self.assertFalse(approved.read_only)
        self.assertEqual(state.pre_plan_mode["approval"], "approved")

    def test_auto_approve_is_off_unless_requested(self):
        state = RuntimeState(plan=[PlanStep("recon", "map")])
        policy = CapabilityPolicy({"filesystem.read"}, workspace="C:/work")
        held = apply_saved_plan_phase(state, policy, {"plan_mode": "on"}, environ={})
        self.assertEqual(state.phase, "plan")
        self.assertTrue(held.read_only)

        other = RuntimeState(plan=[PlanStep("recon", "map")])
        released = apply_saved_plan_phase(
            other, policy, {"plan_mode": "on", "plan_auto_approve": "yes"}, environ={})
        self.assertEqual(other.phase, "execute")
        self.assertFalse(released.read_only)
        self.assertEqual(other.pre_plan_mode["approved_by"], "unattended")


class PlanGateRecheckTests(unittest.TestCase):
    def test_closed_auto_gate_falls_back_to_default_on_exit(self):
        state = RuntimeState()
        policy = CapabilityPolicy({"filesystem.read", "filesystem.write"}, workspace="C:/work")
        entered = apply_saved_plan_phase(
            state, policy,
            {"plan_mode": "on", "permission_mode": "auto"}, environ={})
        self.assertEqual(state.phase, "plan")
        self.assertEqual(state.pre_plan_mode["mode"], "auto")

        left = exit_plan(state, entered, auto_gate_open=False)

        self.assertEqual(state.phase, "execute")
        self.assertEqual(state.pre_plan_mode["mode"], "default")
        self.assertNotEqual(state.pre_plan_mode["mode"], "auto")
        self.assertFalse(left.read_only)

    def test_resume_rechecks_pre_plan_mode_once(self):
        state = RuntimeState(
            phase="plan",
            pre_plan_mode={"mode": "auto", "read_only": False, "auto_gate_open": True,
                           "capabilities": ["filesystem.read"]},
        )
        policy = CapabilityPolicy({"filesystem.read", "filesystem.write"}, workspace="C:/work")
        restored = apply_saved_plan_phase(
            state, policy, {"auto_gate_open": "no"}, environ={})

        self.assertEqual(state.phase, "plan")
        self.assertEqual(state.pre_plan_mode["mode"], "default")
        self.assertTrue(restored.read_only)
        write = restored.authorize(PolicyRequest(
            "session", "run", "C:/work",
            ToolCall("call", "write_file",
                     {"path": "a", "content": "b", "expected_sha256": "abc"}),
            TOOL_SPECS["write_file"]))
        self.assertEqual(write.action, PolicyAction.DENY)
        self.assertEqual(write.rule_id, "read_only_mode")

    def test_policy_core_does_not_grow_a_second_read_only_predicate(self):
        text = (Path("harness/src/oi_core/policy/_core.py")).read_text(encoding="utf-8")
        self.assertNotIn("read_only_phase", text)
        self.assertNotIn("readonly_phase", text)
        self.assertEqual(text.count("def spec_is_scheduling_read_only"), 1)


if __name__ == "__main__":
    unittest.main()
