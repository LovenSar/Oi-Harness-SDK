from __future__ import annotations

import unittest
from pathlib import Path

from agent_runtime.contracts import ToolCall
from agent_runtime.policy import (
    AllowAllPolicy,
    ApprovalGrant,
    CapabilityPolicy,
    PolicyAction,
    PolicyRequest,
    command_matches,
    deny_rule_from_expression,
)
from agent_runtime.policy._core import spec_is_scheduling_read_only
from agent_runtime.tools import TOOL_SPECS, ToolSpec

# 平台提交已从内核注册表移除；策略测试只关心「需要 platform.submit 能力的
# 非只读工具」这一形状，本地构造 spec 即可，不再依赖 TOOL_SPECS。
SUBMIT_FLAG = ToolSpec("submit_flag", ("flag",), capabilities=("platform.submit",))


class CapabilityPolicyTests(unittest.TestCase):
    def test_approval_grant_is_bound_to_call_arguments_workspace_and_version(self):
        call = ToolCall("call-a", "submit_flag", {"flag": "FLAG{candidate}"})
        request = PolicyRequest("session", "run", "C:/work", call,
                                SUBMIT_FLAG)
        policy = CapabilityPolicy(set(), approval_required={"platform.submit"},
                                  workspace="C:/work", version="v3")
        decision = policy.authorize(request)
        self.assertEqual(decision.action, PolicyAction.REQUIRE_APPROVAL)
        grant = ApprovalGrant.from_decision(call, decision, approved_by="operator")

        approved = CapabilityPolicy(set(), approval_required={"platform.submit"},
                                    grants=(grant,), workspace="C:/work", version="v3")
        self.assertEqual(approved.authorize(request).action, PolicyAction.ALLOW)
        changed_call = ToolCall("call-a", "submit_flag", {"flag": "FLAG{different}"})
        self.assertEqual(approved.authorize(PolicyRequest(
            "session", "next-run", "C:/work", changed_call,
            SUBMIT_FLAG)).action, PolicyAction.REQUIRE_APPROVAL)
        moved_workspace = CapabilityPolicy(set(), approval_required={"platform.submit"},
                                           grants=(grant,), workspace="C:/other", version="v3")
        self.assertEqual(moved_workspace.authorize(PolicyRequest(
            "session", "next-run", "C:/other", call,
            SUBMIT_FLAG)).action, PolicyAction.REQUIRE_APPROVAL)
        changed_version = CapabilityPolicy(set(), approval_required={"platform.submit"},
                                           grants=(grant,), workspace="C:/work", version="v4")
        self.assertEqual(changed_version.authorize(PolicyRequest(
            "session", "next-run", "C:/work", call,
            SUBMIT_FLAG)).action, PolicyAction.REQUIRE_APPROVAL)

    def test_approval_decision_cannot_be_attached_to_a_different_call_id(self):
        original = ToolCall("call-a", "submit_flag", {"flag": "FLAG{x}"})
        decision = CapabilityPolicy(set(), approval_required={"platform.submit"}).authorize(
            PolicyRequest("session", "run", "", original, SUBMIT_FLAG))
        with self.assertRaisesRegex(ValueError, "does not match"):
            ApprovalGrant.from_decision(
                ToolCall("call-b", "submit_flag", {"flag": "FLAG{x}"}), decision, "operator")

    def test_revoked_capability_rejects_matching_grant_at_the_same_policy_version(self):
        call = ToolCall("call-a", "submit_flag", {"flag": "FLAG{candidate}"})
        request = PolicyRequest("session", "run", "C:/work", call,
                                SUBMIT_FLAG)
        policy = CapabilityPolicy(set(), approval_required={"platform.submit"},
                                  workspace="C:/work", version="v3")
        grant = ApprovalGrant.from_decision(
            call, policy.authorize(request), approved_by="operator")
        revoked = CapabilityPolicy(set(), grants=(grant,), workspace="C:/work", version="v3")

        decision = revoked.authorize(request)

        self.assertEqual(decision.action, PolicyAction.DENY)
        self.assertEqual(decision.rule_id, "capability_missing")


class ReadOnlyModeTests(unittest.TestCase):
    def _request(self, name, arguments):
        call = ToolCall("call-ro", name, arguments)
        return PolicyRequest("session", "run", "C:/work", call, TOOL_SPECS[name])

    def test_read_only_mode_allows_read_file_and_denies_writes(self):
        policy = CapabilityPolicy(
            {"filesystem.read", "filesystem.write", "platform.submit"},
            read_only=True, workspace="C:/work")
        read = policy.authorize(self._request("read_file", {"path": "notes.md"}))
        write = policy.authorize(self._request(
            "write_file", {"path": "a", "content": "b", "expected_sha256": "abc"}))
        submit = policy.authorize(PolicyRequest(
            "session", "run", "C:/work",
            ToolCall("call-ro", "submit_flag", {"flag": "FLAG{x}"}), SUBMIT_FLAG))

        self.assertEqual(read.action, PolicyAction.ALLOW)
        self.assertEqual(write.action, PolicyAction.DENY)
        self.assertEqual(write.rule_id, "read_only_mode")
        self.assertEqual(submit.action, PolicyAction.DENY)
        self.assertEqual(submit.rule_id, "read_only_mode")
        self.assertTrue(spec_is_scheduling_read_only(TOOL_SPECS["read_file"]))
        self.assertFalse(spec_is_scheduling_read_only(TOOL_SPECS["write_file"]))
        self.assertFalse(spec_is_scheduling_read_only(SUBMIT_FLAG))

    def test_read_only_defaults_off_and_preserves_capability_allow(self):
        policy = CapabilityPolicy({"filesystem.write"}, workspace="C:/work")
        decision = policy.authorize(self._request(
            "write_file", {"path": "a", "content": "b", "expected_sha256": "abc"}))

        self.assertFalse(policy.read_only)
        self.assertEqual(decision.action, PolicyAction.ALLOW)
        self.assertEqual(decision.rule_id, "capability_granted")

    def test_grant_snapshot_keeps_read_only_and_cannot_bypass_it(self):
        call = ToolCall("call-ro", "write_file",
                        {"path": "a", "content": "b", "expected_sha256": "abc"})
        request = PolicyRequest("session", "run", "C:/work", call,
                                TOOL_SPECS["write_file"])
        writable = CapabilityPolicy(set(), approval_required={"filesystem.write"},
                                    workspace="C:/work", version="v1")
        grant = ApprovalGrant.from_decision(
            call, writable.authorize(request), approved_by="operator")
        readonly = CapabilityPolicy(set(), approval_required={"filesystem.write"},
                                    read_only=True, workspace="C:/work", version="v1")

        snapshot = readonly.with_grant(grant)
        decision = snapshot.authorize(request)

        self.assertTrue(snapshot.read_only)
        self.assertEqual(decision.action, PolicyAction.DENY)
        self.assertEqual(decision.rule_id, "read_only_mode")

    def test_policy_package_has_no_plan_workflow_and_no_new_action(self):
        self.assertEqual(
            {item.value for item in PolicyAction},
            {"allow", "deny", "require_approval"})
        root = Path(__file__).resolve().parents[3] / "harness" / "src" / "oi_core" / "policy"
        text = "\n".join(path.read_text(encoding="utf-8")
                         for path in root.glob("*.py"))
        for token in ("pre_plan", "prePlan", "enter_plan", "exit_plan", "plan_mode"):
            self.assertNotIn(token, text)


class DenyRuleTests(unittest.TestCase):
    def test_exact_prefix_and_wildcard_patterns(self):
        exact = deny_rule_from_expression("Bash(rm -rf /)", "deny-rm")
        prefix = deny_rule_from_expression("Bash(npm:*)", "deny-npm")
        wildcard = deny_rule_from_expression("Bash(git commit *)", "deny-commit")

        self.assertTrue(command_matches(exact.rule_content, "rm -rf /"))
        self.assertFalse(command_matches(exact.rule_content, "rm -rf /tmp"))
        self.assertTrue(command_matches(prefix.rule_content, "npm test"))
        self.assertTrue(command_matches(prefix.rule_content, "npm run lint"))
        self.assertFalse(command_matches(prefix.rule_content, "git status"))
        self.assertFalse(command_matches(prefix.rule_content, "npmtest"))
        self.assertTrue(command_matches(wildcard.rule_content, "git commit -m msg"))
        self.assertTrue(command_matches(wildcard.rule_content, "git commit"))
        self.assertFalse(command_matches(wildcard.rule_content, "git"))
        self.assertFalse(command_matches(wildcard.rule_content, "git status"))
        self.assertFalse(command_matches(wildcard.rule_content, "git commitx"))

    def test_escapes_and_path_spellings_stay_literal(self):
        self.assertTrue(command_matches(r"echo \*", "echo *"))
        self.assertFalse(command_matches(r"echo \*", "echo hello"))
        self.assertTrue(command_matches("echo \\\\", "echo \\"))
        self.assertFalse(command_matches("echo \\\\", "echo \\\\extra"))
        self.assertTrue(command_matches("echo \\\\*", "echo \\hello"))
        self.assertFalse(command_matches("echo \\\\*", "echo hello"))
        linux = "rm -rf /tmp/a"
        windows = "rm -rf C:\\tmp\\a"
        self.assertTrue(command_matches(linux, linux))
        self.assertFalse(command_matches(linux, windows))
        self.assertTrue(command_matches(windows, windows))
        self.assertFalse(command_matches(windows, linux))
        source = (Path(__file__).resolve().parents[3] / "harness" / "src" / "oi_core" / "policy"
                  / "deny_rules.py").read_text(encoding="utf-8")
        self.assertNotIn("os.sep", source)
        self.assertNotIn("os.name", source)
        self.assertNotIn("sys.platform", source)

    def test_grant_cannot_override_a_deny_rule(self):
        rule = deny_rule_from_expression("Bash(rm -rf /)", "deny-rm", "baseline")
        call = ToolCall("call-rm", "bash", {"command": "rm -rf /"})
        request = PolicyRequest("session", "run", "C:/work", call, TOOL_SPECS["bash"])
        open_policy = CapabilityPolicy(
            set(), approval_required={"shell.exec"}, workspace="C:/work", version="v1")
        grant = ApprovalGrant.from_decision(
            call, open_policy.authorize(request), approved_by="operator")
        locked = CapabilityPolicy(
            set(), approval_required={"shell.exec"}, grants=(grant,),
            deny_rules=(rule,), workspace="C:/work", version="v1")

        decision = locked.with_grant(grant).authorize(request)

        self.assertEqual(decision.action, PolicyAction.DENY)
        self.assertEqual(decision.rule_id, "deny-rm")

    def test_allow_all_still_obeys_the_deny_floor(self):
        rule = deny_rule_from_expression("Bash(rm -rf /)", "deny-rm")
        call = ToolCall("call-rm", "bash", {"command": "rm -rf /"})
        request = PolicyRequest("session", "run", "", call, TOOL_SPECS["bash"])
        safe = ToolCall("call-ok", "bash", {"command": "git status"})
        safe_request = PolicyRequest("session", "run", "", safe, TOOL_SPECS["bash"])

        self.assertEqual(AllowAllPolicy().authorize(request).action, PolicyAction.ALLOW)
        denied = AllowAllPolicy(deny_rules=(rule,)).authorize(request)
        self.assertEqual(denied.action, PolicyAction.DENY)
        self.assertEqual(denied.rule_id, "deny-rm")
        self.assertEqual(
            AllowAllPolicy(deny_rules=(rule,)).authorize(safe_request).action,
            PolicyAction.ALLOW)


if __name__ == "__main__":
    unittest.main()
