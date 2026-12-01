"""Deny rules cover batches, shell wrappers and command substitutions."""
from __future__ import annotations

import unittest

from oi_core.contracts import ToolCall
from oi_core.policy import (
    CapabilityPolicy,
    PolicyAction,
    PolicyRequest,
    default_deny_rules,
)
from oi_core.policy.deny_rules import matching_deny
from oi_core.tools import TOOL_SPECS


def _request(name: str, arguments: dict) -> PolicyRequest:
    return PolicyRequest("session", "run", "C:/work",
                         ToolCall("call-1", name, arguments), TOOL_SPECS[name])


def _denied(request: PolicyRequest) -> bool:
    return matching_deny(request, default_deny_rules()) is not None


class DenyVariantTests(unittest.TestCase):
    def test_plain_destructive_command_is_denied(self):
        self.assertTrue(_denied(_request("bash", {"command": "rm -rf /"})))

    def test_compound_command_is_denied_by_its_segment(self):
        self.assertTrue(_denied(_request(
            "bash", {"command": "cd /tmp && rm -rf /"})))

    def test_sudo_wrapper_is_stripped(self):
        self.assertTrue(_denied(_request("bash", {"command": "sudo rm -rf /"})))

    def test_shell_c_script_is_unwrapped(self):
        self.assertTrue(_denied(_request(
            "bash", {"command": "bash -c 'rm -rf /'"})))

    def test_env_wrapper_is_stripped(self):
        self.assertTrue(_denied(_request(
            "bash", {"command": "env FOO=1 rm -rf /"})))

    def test_command_substitution_is_inspected(self):
        self.assertTrue(_denied(_request(
            "bash", {"command": "echo $(rm -rf /)"})))

    def test_batch_checks_each_command_not_the_json_blob(self):
        self.assertTrue(_denied(_request(
            "bash_batch", {"commands": ["ls -la", "rm -rf /"]})))

    def test_batch_accepts_command_objects(self):
        self.assertTrue(_denied(_request(
            "bash_batch", {"commands": [{"command": "rm -rf /"}]})))

    def test_a_harmless_absolute_path_is_not_denied(self):
        self.assertFalse(_denied(_request(
            "bash", {"command": "rm -rf /tmp/workdir"})))

    def test_a_quoted_mention_is_not_denied(self):
        self.assertFalse(_denied(_request(
            "bash", {"command": 'echo "rm -rf /"'})))

    def test_capability_policy_enforces_the_default_rules(self):
        policy = CapabilityPolicy({"shell.exec"}, workspace="C:/work",
                                  deny_rules=default_deny_rules())
        decision = policy.authorize(_request("bash", {"command": "rm -rf /"}))
        self.assertEqual(decision.action, PolicyAction.DENY)
        self.assertEqual(decision.rule_id, "default.rm_root")

    def test_default_rules_are_not_empty(self):
        self.assertGreaterEqual(len(default_deny_rules()), 5)

    def test_a_launcher_wrapper_is_stripped(self):
        # nohup only starts the next program; it changes nothing about what
        # the inner command does.
        self.assertTrue(_denied(_request(
            "bash", {"command": "nohup rm -rf /"})))

    def test_long_options_match_their_short_spelling(self):
        self.assertTrue(_denied(_request(
            "bash", {"command": "rm --recursive --force /"})))

    def test_the_root_preserving_flag_is_stripped(self):
        self.assertTrue(_denied(_request(
            "bash", {"command": "rm -rf / --no-preserve-root"})))

    def test_a_launcher_wrapper_does_not_deny_a_harmless_command(self):
        self.assertFalse(_denied(_request(
            "bash", {"command": "nohup sleep 100 &"})))

    def test_long_options_do_not_deny_a_harmless_command(self):
        self.assertFalse(_denied(_request(
            "bash", {"command": "rm -rf /tmp/workdir --force"})))


if __name__ == "__main__":
    unittest.main()
