"""D13 技能/插件信任分级：级别排序、签名校验、摘要篡改、权限越权、脚本审批、符号链接拒绝、MCP 禁内联执行。

全部用 ``tempfile.TemporaryDirectory``，跨平台，密钥只在内存中注入。
"""
from __future__ import annotations

import hashlib
import hmac
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from oi_core.extensions.trust import (
    TrustDecision,
    TrustError,
    TrustLevel,
    TrustPolicy,
    directory_digest,
)


def _make_skill(root: Path, *, with_script: bool = False, body: str = "# skill\n") -> Path:
    skill = root / "skill"
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text(body, encoding="utf-8")
    if with_script:
        scripts = skill / "scripts"
        scripts.mkdir(parents=True, exist_ok=True)
        (scripts / "run.sh").write_text("#!/bin/sh\necho run\n", encoding="utf-8")
    return skill


def _sign(digest: str, key: bytes, key_id: str = "k1") -> str:
    return f"{key_id}:" + hmac.new(
        key, digest.encode("utf-8"), hashlib.sha256
    ).hexdigest()


class TrustLevelOrderingTests(unittest.TestCase):
    def test_levels_are_ordered_low_to_high(self):
        order = [
            TrustLevel.UNTRUSTED,
            TrustLevel.WORKSPACE,
            TrustLevel.PROJECT,
            TrustLevel.USER,
            TrustLevel.VERIFIED,
            TrustLevel.BUILTIN,
        ]
        for lower, higher in zip(order, order[1:]):
            self.assertLess(lower, higher)
            self.assertLessEqual(lower, higher)
        self.assertEqual(TrustLevel.UNTRUSTED.value, 0)

    def test_unknown_source_degrades_to_untrusted(self):
        policy = TrustPolicy()
        with tempfile.TemporaryDirectory() as temporary:
            skill = _make_skill(Path(temporary))
            decision = policy.evaluate(root=skill, source="some-future-platform")
            self.assertEqual(decision.level, TrustLevel.UNTRUSTED)


class SignatureAndDigestTests(unittest.TestCase):
    def test_valid_signature_promotes_to_verified(self):
        key = b"trusted-secret"
        policy = TrustPolicy(
            trusted_keys={"k1": key}, granted_permissions={"read"}
        )
        with tempfile.TemporaryDirectory() as temporary:
            skill = _make_skill(Path(temporary))
            digest = directory_digest(skill)
            decision = policy.evaluate(
                root=skill,
                source="workspace",
                signature=_sign(digest, key),
                declared_permissions=("read",),
            )
            self.assertEqual(decision.level, TrustLevel.VERIFIED)
            self.assertTrue(decision.allowed)
            self.assertEqual(decision.digest, digest)

    def test_bad_signature_is_denied(self):
        policy = TrustPolicy(
            trusted_keys={"k1": b"real-key"}, granted_permissions={"read"}
        )
        with tempfile.TemporaryDirectory() as temporary:
            skill = _make_skill(Path(temporary))
            decision = policy.evaluate(
                root=skill,
                source="workspace",
                signature="k1:deadbeef",
                declared_permissions=("read",),
            )
            self.assertFalse(decision.allowed)
            self.assertTrue(any("signature" in reason for reason in decision.reasons))

    def test_unknown_key_is_denied(self):
        policy = TrustPolicy(
            trusted_keys={"k1": b"real-key"}, granted_permissions={"read"}
        )
        with tempfile.TemporaryDirectory() as temporary:
            skill = _make_skill(Path(temporary))
            digest = directory_digest(skill)
            decision = policy.evaluate(
                root=skill,
                source="workspace",
                signature=_sign(digest, b"wrong-key", key_id="k9"),
                declared_permissions=("read",),
            )
            self.assertFalse(decision.allowed)

    def test_digest_mismatch_is_denied(self):
        policy = TrustPolicy(granted_permissions={"read"})
        with tempfile.TemporaryDirectory() as temporary:
            skill = _make_skill(Path(temporary))
            decision = policy.evaluate(
                root=skill,
                source="workspace",
                expected_digest="0" * 64,
                declared_permissions=("read",),
            )
            self.assertFalse(decision.allowed)
            self.assertTrue(any("digest mismatch" in reason for reason in decision.reasons))

    def test_digest_is_deterministic_and_changes_with_content(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            first = _make_skill(base / "a", body="# v1\n")
            second = _make_skill(base / "b", body="# v1\n")
            self.assertEqual(directory_digest(first), directory_digest(second))
            (second / "SKILL.md").write_text("# v2\n", encoding="utf-8")
            self.assertNotEqual(directory_digest(first), directory_digest(second))


class PermissionAndScriptTests(unittest.TestCase):
    def test_permission_overreach_is_denied(self):
        policy = TrustPolicy(granted_permissions={"read"})
        with tempfile.TemporaryDirectory() as temporary:
            skill = _make_skill(Path(temporary))
            decision = policy.evaluate(
                root=skill,
                source="project",
                declared_permissions=("read", "delete"),
            )
            self.assertFalse(decision.allowed)
            self.assertTrue(any("permission not granted" in reason for reason in decision.reasons))

    def test_granted_permission_is_allowed(self):
        policy = TrustPolicy(granted_permissions={"read", "exec"})
        with tempfile.TemporaryDirectory() as temporary:
            skill = _make_skill(Path(temporary))
            decision = policy.evaluate(
                root=skill,
                source="user",
                declared_permissions=("read", "exec"),
            )
            self.assertTrue(decision.allowed)
            self.assertFalse(decision.requires_approval)

    def test_untrusted_scripts_require_approval(self):
        policy = TrustPolicy(granted_permissions={"read"})
        with tempfile.TemporaryDirectory() as temporary:
            skill = _make_skill(Path(temporary), with_script=True)
            pending = policy.evaluate(
                root=skill, source="workspace", declared_permissions=("read",)
            )
            self.assertFalse(pending.allowed)
            self.assertTrue(pending.requires_approval)
            self.assertTrue(any("approval required" in reason for reason in pending.reasons))

            approved = policy.evaluate(
                root=skill,
                source="workspace",
                declared_permissions=("read",),
                explicit_approval=True,
            )
            self.assertTrue(approved.allowed)
            self.assertTrue(approved.requires_approval)
            self.assertTrue(
                any("explicit approval granted" in reason for reason in approved.reasons)
            )

    def test_trusted_user_source_without_script_needs_no_approval(self):
        policy = TrustPolicy(granted_permissions={"read"})
        with tempfile.TemporaryDirectory() as temporary:
            skill = _make_skill(Path(temporary))
            decision = policy.evaluate(
                root=skill, source="user", declared_permissions=("read",)
            )
            self.assertTrue(decision.allowed)
            self.assertFalse(decision.requires_approval)


class SymlinkAndMcpTests(unittest.TestCase):
    def test_symlink_inside_directory_is_rejected(self):
        policy = TrustPolicy(granted_permissions={"read"})
        with tempfile.TemporaryDirectory() as temporary:
            skill = _make_skill(Path(temporary))
            link = skill / "link"
            with mock.patch.object(Path, "is_symlink", autospec=True) as sym, \
                    mock.patch.object(Path, "rglob", autospec=True) as rglob:
                sym.side_effect = lambda self: self.name == "link"
                rglob.side_effect = lambda self, pattern: iter([link])
                with self.assertRaises(TrustError):
                    directory_digest(skill)
                with self.assertRaises(TrustError):
                    policy.evaluate(root=skill, source="workspace")

    def test_mcp_skill_blocks_inline_shell_execution(self):
        policy = TrustPolicy(granted_permissions={"read"})
        with tempfile.TemporaryDirectory() as temporary:
            skill = _make_skill(Path(temporary))
            decision = policy.evaluate_skill(root=skill, source="mcp")
            self.assertFalse(decision.allowed_exec)
            self.assertTrue(decision.allowed)

            scripted = _make_skill(Path(temporary) / "x", with_script=True)
            blocked = policy.evaluate_skill(root=scripted, source="mcp")
            self.assertFalse(blocked.allowed_exec)
            self.assertFalse(blocked.allowed)
            self.assertTrue(
                any("inline shell" in reason for reason in blocked.reasons)
            )

    def test_decision_is_frozen_and_serializable(self):
        policy = TrustPolicy(granted_permissions={"read"})
        with tempfile.TemporaryDirectory() as temporary:
            skill = _make_skill(Path(temporary))
            decision = policy.evaluate(root=skill, source="user")
            self.assertIsInstance(decision, TrustDecision)
            with self.assertRaises(AttributeError):
                decision.allowed = False  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()
