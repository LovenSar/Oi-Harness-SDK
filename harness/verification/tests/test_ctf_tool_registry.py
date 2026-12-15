"""注册表驱动的单工具调用独立测试。

本文件不 import ``champion_agent``：直接构造最小 ``CTFToolContext`` 与注册表，
验证 shell/files/browser/oob/mcp 工具绑定可解析、可调用，未知工具无绑定，
规格校验生效。
"""
from __future__ import annotations

import json
import os
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from adapters.ctf.tools import merged_tool_specs
from agent_runtime.domains.ctf_context import CTFToolContext, RunLimits
from agent_runtime.domains.ctf_tools import ToolBinding, build, missing_specs
from agent_runtime.domains.ctf_tools import browser as ctf_browser
from agent_runtime.tools import TOOL_SPECS, read_only_tool_names

SPECS = merged_tool_specs(TOOL_SPECS)


def _make_ctx(work_dir: Path, registry: dict | None = None) -> CTFToolContext:
    services = SimpleNamespace(
        log=lambda _msg: None,
        redact=lambda value: value,
        worker_mode=lambda: False,
    )
    return CTFToolContext(
        work_dir=work_dir,
        task={"questions": []},
        blackboard=None,
        browser_state=None,
        cancel_event=threading.Event(),
        deadline=None,
        lease=None,
        limits=RunLimits(
            max_turns=3,
            model_token_limit=None,
            context_window_limit=262144,
            llm_max_tokens=4096,
            llm_retries=2,
        ),
        services=services,
        tool_specs=SPECS,
        read_only_tools=read_only_tool_names(SPECS),
        registry=registry or {},
        tool_history=[],
    )


class ToolRegistryDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self._testMethodName)
        self.tmp.mkdir(exist_ok=True)
        self.ctx = _make_ctx(self.tmp)
        self.registry = build(self.ctx)

    def tearDown(self) -> None:
        for child in self.tmp.iterdir():
            child.unlink()
        self.tmp.rmdir()

    def test_default_bindings_resolve_every_shell_file_spec(self) -> None:
        for name in ("bash", "bash_batch", "read_file", "read_files", "write_file"):
            self.assertIn(name, self.registry)
            binding = self.registry[name]
            self.assertIsInstance(binding, ToolBinding)
            self.assertEqual(binding.spec.name, name)
            self.assertTrue(callable(binding.run))

    def test_read_file_single_call_reads_workspace_file(self) -> None:
        (self.tmp / "notes.txt").write_text("hello-notes-123", encoding="utf-8")
        binding = self.registry["read_file"]
        result = binding.run(self.ctx, {"tool": "read_file", "path": "notes.txt"})
        self.assertIsInstance(result, str)
        self.assertIn("hello-notes-123", result)

    def test_bash_single_call_runs_or_reports_missing_shell(self) -> None:
        binding = self.registry["bash"]
        result = binding.run(
            self.ctx, {"tool": "bash", "command": "printf 'ctfd24-marker\\n'"})
        self.assertIsInstance(result, str)
        self.assertTrue(result)
        # 有可用 shell 时应出现标记；无 shell（精简安装环境）则返回 not-found 文案。
        self.assertTrue(
            "ctfd24-marker" in result or "bash not found" in result or "(no output)" in result)

    def test_kb_bindings_resolve_and_return_text(self) -> None:
        for name in ("kb_search", "read_case_dossier"):
            self.assertIn(name, self.registry)
            binding = self.registry[name]
            self.assertEqual(binding.spec.name, name)
            self.assertTrue(callable(binding.run))
        kb_result = self.registry["kb_search"].run(
            self.ctx, {"tool": "kb_search", "query": "tomcat"})
        dossier_result = self.registry["read_case_dossier"].run(
            self.ctx, {"tool": "read_case_dossier", "challenge_id": "CTFARENA-1"})
        self.assertIsInstance(kb_result, str)
        self.assertIsInstance(dossier_result, str)

    def test_unknown_tool_has_no_binding(self) -> None:
        self.assertNotIn("no_such_tool", self.registry)
        self.assertIsNone(self.registry.get("no_such_tool"))

    def test_missing_specs_lists_unbound_tools(self) -> None:
        missing = missing_specs(self.registry, SPECS)
        self.assertNotIn("bash", missing)
        self.assertNotIn("read_file", missing)
        # 提交类与平台配置工具由装配层/adapter 后续绑定，本阶段不在默认绑定内。
        self.assertIn("submit_flag", missing)
        self.assertIn("record_answer", missing)

    def test_build_rejects_non_callable_binding(self) -> None:
        bad = _make_ctx(self.tmp, registry={
            "bash": ToolBinding(spec=TOOL_SPECS["bash"], run="not-callable")})
        with self.assertRaises(ValueError):
            build(bad)

    def test_build_rejects_binding_without_spec(self) -> None:
        bad = _make_ctx(self.tmp, registry={
            "zzz": ToolBinding(spec=None, run=lambda *_a, **_k: "")})
        with self.assertRaises(ValueError):
            build(bad)


class FakeMcpClient:
    """测试用假平台 MCP 客户端，协议面对齐 MCPHttpClient。"""

    def __init__(self, url, token=None):
        self.url = url
        self.token = token
        self.initialized = False
        self.calls = []

    def initialize(self):
        self.initialized = True

    def list_tools(self):
        return [{"name": "get_me", "description": "current user"}]

    def call_tool(self, name, arguments=None):
        self.calls.append((name, arguments))
        return {"content": [{"type": "text", "text": f"hello {name}"}]}

    @staticmethod
    def tool_text(result):
        return result["content"][0]["text"]


class McpToolRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self._testMethodName)
        self.tmp.mkdir(exist_ok=True)
        self.ctx = _make_ctx(self.tmp)
        self.fake = FakeMcpClient("https://example.invalid", token="t")
        self.ctx.services = SimpleNamespace(
            redact=lambda value: value,
            worker_mode=lambda: False,
            mcp_client_factory=lambda url, token=None: self.fake)
        self.registry = build(self.ctx)

    def tearDown(self) -> None:
        for child in self.tmp.iterdir():
            child.unlink()
        self.tmp.rmdir()

    def test_call_tool_returns_text_and_caches_client(self) -> None:
        with patch.dict(os.environ, {"CTFY_TOKEN": "t",
                                     "CTFY_PLATFORM_URL": "https://example.invalid"}):
            result = self.registry["mcp"].run(
                self.ctx, {"tool": "mcp", "name": "get_me", "arguments": {}})
        self.assertEqual(result, "hello get_me")
        self.assertTrue(self.fake.initialized)
        self.assertIs(self.ctx.mcp_client, self.fake)

    def test_list_tools_serializes_remote_tools(self) -> None:
        with patch.dict(os.environ, {"CTFY_TOKEN": "t",
                                     "CTFY_PLATFORM_URL": "https://example.invalid"}):
            result = self.registry["mcp"].run(
                self.ctx, {"tool": "mcp", "action": "list"})
        data = json.loads(result)
        self.assertEqual(data[0]["name"], "get_me")

    def test_worker_mode_rejects_mcp(self) -> None:
        self.ctx.services = SimpleNamespace(
            redact=lambda value: value, worker_mode=lambda: True,
            mcp_client_factory=lambda url, token=None: self.fake)
        result = self.registry["mcp"].run(
            self.ctx, {"tool": "mcp", "name": "get_me"})
        self.assertIn("disabled", result)
        self.assertIsNone(self.ctx.mcp_client)

    def test_missing_credentials_reports_unavailable(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            result = self.registry["mcp"].run(
                self.ctx, {"tool": "mcp", "name": "get_me"})
        self.assertIn("MCP unavailable", result)


class BrowserOobCancelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self._testMethodName)
        self.tmp.mkdir(exist_ok=True)
        self.ctx = _make_ctx(self.tmp)
        self.registry = build(self.ctx)

    def tearDown(self) -> None:
        for child in self.tmp.iterdir():
            child.unlink()
        self.tmp.rmdir()

    def test_oob_unavailable_without_state(self) -> None:
        result = self.registry["oob"].run(self.ctx, {"tool": "oob", "action": "poll"})
        self.assertIn("OOB unavailable", result)

    def test_cancelled_browser_oob_mcp_return_cancelled(self) -> None:
        event = threading.Event()
        event.set()
        for name in ("browser", "oob", "mcp"):
            with self.subTest(tool=name):
                result = self.registry[name].run(
                    self.ctx, {"tool": name}, cancel_event=event)
                self.assertEqual(result, "[CANCELLED]")

    def test_stop_oob_state_terminates_background_process(self) -> None:
        from unittest.mock import Mock
        proc = Mock()
        proc.poll.return_value = None
        state = ctf_browser.OobState(proc=proc)
        ctf_browser.stop_oob_state(state)
        proc.terminate.assert_called_once()
        self.assertIsNone(state.proc)

    def test_adapter_release_resources_closes_browser_and_oob(self) -> None:
        from unittest.mock import Mock
        from agent_runtime.domains.ctf_run_adapter import CTFRunAdapter
        adapter = CTFRunAdapter.__new__(CTFRunAdapter)
        browser_mock, pw_mock, page_mock = Mock(), Mock(), Mock()
        browser_state = {"browser": browser_mock, "pw": pw_mock, "page": page_mock}
        proc = Mock()
        proc.poll.return_value = None
        oob = ctf_browser.OobState(proc=proc)
        adapter.ctx = SimpleNamespace(oob_state=oob)
        adapter.browser_state = browser_state
        adapter._release_resources()
        browser_mock.close.assert_called_once()
        pw_mock.stop.assert_called_once()
        proc.terminate.assert_called_once()
        self.assertIsNone(oob.proc)


if __name__ == "__main__":
    unittest.main()
