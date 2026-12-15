"""Capability routing: one request, one auditable capability set."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness" / "tools"))
import local_chat
from agent_runtime.domains.capability_router import route_request
from agent_runtime.storage import SQLiteRuntimeStore
from local_chat_fakes import FakeAgent


class CapabilityRouterTests(unittest.TestCase):
    def test_a_challenge_request_routes_to_ctf(self):
        plan = route_request("solve SECQA-0180 and get the flag")
        self.assertEqual(plan.domain, "ctf")
        self.assertEqual(plan.confidence, "explicit")
        self.assertIn("challenge-id:SECQA-0180", plan.reasons)

    def test_a_code_request_routes_to_programming(self):
        plan = route_request("修复这个函数，让 pytest 通过")
        self.assertEqual(plan.domain, "programming")
        self.assertEqual(plan.mode, "programming")
        self.assertEqual(plan.confidence, "detected")

    def test_a_request_without_a_signal_uses_the_default(self):
        plan = route_request("hello there")
        self.assertEqual(plan.domain, "ctf")
        self.assertEqual(plan.confidence, "fallback")
        self.assertEqual(plan.reasons, ())

    def test_the_ctf_mode_follows_the_platform_configuration(self):
        self.assertEqual(route_request("ctf", platform_configured=True).mode,
                         "ctf_router")
        self.assertEqual(route_request("ctf", platform_configured=False).mode,
                         "ctf_single")

    def test_the_default_domain_can_be_pinned_by_the_caller(self):
        plan = route_request("hello there", default_domain="programming")
        self.assertEqual(plan.domain, "programming")

    def test_routing_is_deterministic(self):
        text = "分析 SECQA-0180 的攻击链并复现漏洞利用"
        self.assertEqual(route_request(text), route_request(text))


class CapabilityRoutingEntryTests(unittest.TestCase):
    def test_the_routing_decision_is_recorded_with_the_session(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            try:
                plan = route_request("修复这个函数，让 pytest 通过")
                chat = local_chat.Chat(FakeAgent(), work, None, store=store,
                                       domain=plan.domain,
                                       capability_plan=plan.to_dict())
                record = store.get_session(chat.session_id)
                self.assertEqual(record["metadata"]["capability_routing"],
                                 plan.to_dict())
                self.assertEqual(record["metadata"]["capability_routing"]["domain"],
                                 "programming")
            finally:
                chat.shutdown()
                store.close()


if __name__ == "__main__":
    unittest.main()
