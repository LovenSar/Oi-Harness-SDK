"""平台能力包条件注册与无平台降级测试（D39-D43、D49）。

无平台环境（无 CORTEX_AGENT_URL、无 CTFY_PLATFORM_URL+CTFY_TOKEN、无邮箱、
无路由状态）时，平台包不向核心注册表贡献任何绑定；本地流程工具不受
影响。平台客户端凭据与传输由装配层注入，工具层不直接持有 URL/token。
"""
from __future__ import annotations

import os
import unittest
from unittest.mock import patch

import champion_agent as agent
from agent_runtime.domains.ctf_platform import (
    PlatformClient, available_platform_tools, read_platform_config)

PLATFORM_TOOLS = ("send_message", "fleet_status", "configure_platform")
LOCAL_TOOLS = ("bash", "read_file", "write_file", "kb_search")


class PlatformConfigTests(unittest.TestCase):
    def test_empty_environment_yields_no_config(self):
        self.assertIsNone(read_platform_config({}))

    def test_ctfy_url_and_token_are_required_together(self):
        self.assertIsNone(read_platform_config({"CTFY_PLATFORM_URL": "https://x.invalid"}))
        self.assertIsNone(read_platform_config({"CTFY_TOKEN": "t"}))
        config = read_platform_config(
            {"CTFY_PLATFORM_URL": "https://x.invalid/", "CTFY_TOKEN": "t"})
        self.assertEqual(config.base_url, "https://x.invalid")
        self.assertEqual(config.token, "t")
        self.assertFalse(config.is_cortex)

    def test_cortex_gateway_takes_precedence(self):
        config = read_platform_config({
            "CORTEX_AGENT_URL": "https://gateway.invalid",
            "CORTEX_AGENT_TOKEN": "short",
            "CTFY_PLATFORM_URL": "https://ctfy.invalid", "CTFY_TOKEN": "t"})
        self.assertTrue(config.is_cortex)
        self.assertEqual(config.cortex_token, "short")

    def test_client_blocks_out_of_scope_cortex_calls_without_transport(self):
        config = read_platform_config({"CORTEX_AGENT_URL": "https://gateway.invalid"})
        client = PlatformClient(config, transport=lambda *a, **k: {})
        blocked = client.api("GET", "/api/v1/submissions")
        self.assertTrue(blocked["not_started"])
        self.assertEqual(blocked["error"], "operation outside job scope")

    def test_client_reports_no_platform_when_unconfigured(self):
        client = PlatformClient(
            read_platform_config({"CTFY_PLATFORM_URL": "https://x.invalid"}),
            transport=lambda *a, **k: {})
        receipt = client.api("GET", "/api/v1/submissions")
        self.assertTrue(receipt["not_started"])
        self.assertEqual(receipt["error"], "no_platform")


class AvailableToolTests(unittest.TestCase):
    def test_no_platform_environment_exposes_no_platform_tools(self):
        self.assertEqual(available_platform_tools({}, worker=False), frozenset())

    def test_mailbox_enables_send_message(self):
        names = available_platform_tools(
            {"CTF_MAILBOX_DB": "mail.sqlite3", "CTF_MAILBOX_ID": "C1"}, worker=False)
        self.assertIn("send_message", names)
        self.assertNotIn("fleet_status", names)

    def test_router_status_enables_fleet_status(self):
        names = available_platform_tools(
            {"CTF_ROUTER_STATUS": "status.json"}, worker=False)
        self.assertIn("fleet_status", names)

    def test_configure_platform_needs_a_configured_platform(self):
        self.assertNotIn("configure_platform",
                         available_platform_tools({}, worker=False))
        names = available_platform_tools(
            {"CTFY_PLATFORM_URL": "https://x.invalid", "CTFY_TOKEN": "t"},
            worker=False)
        self.assertIn("configure_platform", names)

    def test_worker_never_gets_configure_platform(self):
        names = available_platform_tools(
            {"CTFY_PLATFORM_URL": "https://x.invalid", "CTFY_TOKEN": "t"},
            worker=True)
        self.assertNotIn("configure_platform", names)


class RegistryConditionTests(unittest.TestCase):
    def test_no_platform_registry_keeps_only_local_tools(self):
        with patch.dict(os.environ, {}, clear=True):
            registry = agent._build_tool_registry()
        for name in PLATFORM_TOOLS:
            self.assertNotIn(name, registry)
        for name in LOCAL_TOOLS:
            self.assertIn(name, registry)

    def test_mailbox_environment_registers_send_message(self):
        with patch.dict(os.environ, {
                "CTF_MAILBOX_DB": "mail.sqlite3", "CTF_MAILBOX_ID": "C1"},
                clear=True):
            registry = agent._build_tool_registry()
        self.assertIn("send_message", registry)
        self.assertNotIn("fleet_status", registry)
        self.assertNotIn("configure_platform", registry)

    def test_configured_platform_registers_configure_platform(self):
        with patch.dict(os.environ, {
                "CTFY_PLATFORM_URL": "https://x.invalid", "CTFY_TOKEN": "t"},
                clear=True):
            registry = agent._build_tool_registry()
        self.assertIn("configure_platform", registry)


if __name__ == "__main__":
    unittest.main()
