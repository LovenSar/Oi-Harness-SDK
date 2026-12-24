"""F1：web_chat 装配层按会话域注入 DomainCapabilities。

守护行为：
- CTF 域绑 ``ctf_capabilities``（flag 抽取器 + FlagRetainedValuePolicy）；
- DataCon 域绑 ``datacon_capabilities``（交付物抽取器 + DataCon 保留值策略）；
- 未配置域或未知域 fail-closed 回落 ``default_capabilities()``（全 None 的
  Null 能力），不抛错、不猜测平台契约。
"""
from __future__ import annotations

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from oi_core.capabilities import default_capabilities
from oi_core.contracts import NullRetainedValuePolicy

from adapters.ctf.verifier import FlagRetainedValuePolicy
from adapters.datacon import DataConRetainedValuePolicy

from harness.tools.web_chat.server import ChatSession


class FakeModel:
    output_token_limit = 4096

    def complete(self, messages):
        return None

    def complete_with_context(self, messages, request_context):
        return None

    def estimate_request_tokens(self, messages, output_tokens: int = 0) -> int:
        return 16

    def format_tool_results(self, results):
        return []


class FakeExecutor:
    def execute(self, call):
        return "ok"


def _make_session(workspace: Path, *, domain: str | None) -> ChatSession:
    return ChatSession(
        workspace, adapter=FakeModel(), executor=FakeExecutor(), domain=domain)


class DomainCapabilitiesWiringTests(unittest.TestCase):
    def test_ctf_session_injects_ctf_capabilities(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "notes.md").write_text("- target is 10.0.0.7\n",
                                                encoding="utf-8")
            (workspace / "ledger.md").write_text(
                "12:00:00 | bash | completed | values=- | cmd=curl | "
                "out=FLAG{deadbeef99}\n", encoding="utf-8")
            session = _make_session(workspace, domain="ctf")
            try:
                runtime = session._runtime([])
                caps = runtime._capabilities
                retained = caps.retained()
                self.assertIsInstance(retained, FlagRetainedValuePolicy)
                self.assertNotIsInstance(retained, NullRetainedValuePolicy)
                # 领域抽取器与保留策略真正接到了内核请求准备链路上。
                self.assertEqual(
                    caps.values("rotation_flag=FLAG{cad5f52c4863291f}"),
                    ["FLAG{cad5f52c4863291f}"])
                self.assertIn("FLAG{deadbeef99}", caps.weights(str(workspace)))
                self.assertIn("10.0.0.7", caps.summary(str(workspace)))
                # world_state 未绑定：简报回落空串，不崩。
                self.assertEqual(caps.briefing(str(workspace)), "")
            finally:
                session.close()

    def test_datacon_session_injects_datacon_capabilities(self):
        datacon_text = (
            "selfcheck 通过 rc=0；最终 ZIP: 48888-CVE-2025-15208.zip；"
            "镜像 48888:cve-2025-15208；"
            "回执 .final_pack_receipts/48888-CVE-2025-15208.json；"
            "job_id=9f3c2a71b4d8；verify accepted；"
            "TRIGGERED: admin login as root")
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "notes.md").write_text("- deliverable pending\n",
                                                encoding="utf-8")
            session = _make_session(workspace, domain="datacon")
            try:
                runtime = session._runtime([])
                caps = runtime._capabilities
                retained = caps.retained()
                self.assertIsInstance(retained, DataConRetainedValuePolicy)
                self.assertNotIsInstance(retained, NullRetainedValuePolicy)
                values = caps.values(datacon_text)
                self.assertIn("48888-CVE-2025-15208.zip", values)
                self.assertIn("48888:cve-2025-15208", values)
                self.assertIn(
                    ".final_pack_receipts/48888-CVE-2025-15208.json", values)
                self.assertIn("job 9f3c2a71b4d8", values)
                self.assertIn("verify accepted", values)
                self.assertIn("TRIGGERED: admin login as root", values)
                self.assertIn("deliverable pending", caps.summary(str(workspace)))
                self.assertEqual(caps.briefing(str(workspace)), "")
            finally:
                session.close()

    def test_missing_domain_falls_back_to_null_without_crash(self):
        env = {"OI_DOMAIN": "", "OI_FINAL_SUBMIT_GUARD": ""}
        with patch.dict(os.environ, env, clear=False):
            with TemporaryDirectory() as tmp:
                session = _make_session(Path(tmp), domain=None)
                try:
                    runtime = session._runtime([])
                    caps = runtime._capabilities
                    self.assertIsInstance(caps.retained(), NullRetainedValuePolicy)
                    self.assertEqual(caps.weights(str(tmp)), {})
                    self.assertEqual(caps.briefing(str(tmp)), "")
                    self.assertEqual(caps.values("anything"), [])
                finally:
                    session.close()

    def test_unknown_domain_falls_back_to_null(self):
        with TemporaryDirectory() as tmp:
            session = _make_session(Path(tmp), domain="research")
            try:
                self.assertEqual(session._domain, "")
                runtime = session._runtime([])
                caps = runtime._capabilities
                self.assertIsInstance(caps.retained(), NullRetainedValuePolicy)
                self.assertEqual(caps.values("48888-CVE-2025-15208.zip"), [])
            finally:
                session.close()

    def test_guard_env_fallback_is_resolved_by_datacon_adapter(self):
        env = {"OI_DOMAIN": "", "OI_FINAL_SUBMIT_GUARD": "1"}
        with patch.dict(os.environ, env, clear=False):
            with TemporaryDirectory() as tmp:
                session = _make_session(Path(tmp), domain=None)
                try:
                    self.assertEqual(session._domain, "datacon")
                finally:
                    session.close()
        with patch.dict(os.environ, env, clear=False):
            self.assertEqual(
                ChatSession._resolve_domain("unknown"), "")
            self.assertEqual(
                ChatSession._resolve_domain(" CTF "), "ctf")

    def test_env_domain_resolves_before_guard_fallback(self):
        env = {"OI_DOMAIN": "datacon", "OI_FINAL_SUBMIT_GUARD": ""}
        with patch.dict(os.environ, env, clear=False):
            with TemporaryDirectory() as tmp:
                session = _make_session(Path(tmp), domain=None)
                try:
                    self.assertEqual(session._domain, "datacon")
                    self.assertIsInstance(
                        session._domain_capabilities().retained(),
                        DataConRetainedValuePolicy)
                finally:
                    session.close()


if __name__ == "__main__":
    unittest.main()
