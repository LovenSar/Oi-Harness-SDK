"""F2：决赛封装守卫经 datacon adapter 注入口装配，RuntimeHooks 单一构造。

守护行为：
- DataCon 域会话：适配器工厂提供 before_tool / before_stop 守卫钩子，合并进
  唯一的 RuntimeHooks 责任链；未自检的 pack 仍被 before_tool 拦，未交付收尾
  仍被 before_stop 拦；
- CTF 域与未知域会话：不注册任何领域守卫钩子；
- 守卫工厂失败 fail-soft：会话照常启动，不崩；
- ``_runtime`` 里 RuntimeHooks 只构造一次。
"""
from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from oi_core.engine import RuntimeHooks

from harness.tools.web_chat.server import ChatSession


class FakeModel:
    output_token_limit = 4096

    def complete(self, messages):
        return None

    def complete_with_context(self, messages, request_context):
        return None

    def estimate_request_tokens(self, messages, output_tokens: int = 0):
        return 16

    def format_tool_results(self, results):
        return []


class FakeExecutor:
    def execute(self, call):
        return "ok"


def _make_session(workspace: Path, *, domain: str | None) -> ChatSession:
    return ChatSession(
        workspace, adapter=FakeModel(), executor=FakeExecutor(), domain=domain)


def _domain_registrations(hooks: RuntimeHooks, event: str):
    return [reg for reg in hooks._chains[event] if reg.source == "domain"]


class WebChatDomainHooksTests(unittest.TestCase):
    def test_datacon_session_installs_guard_and_blocks_early_stop(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            session = _make_session(workspace, domain="datacon")
            try:
                runtime = session._runtime([])
                hooks = runtime.hooks
                tool_regs = _domain_registrations(hooks, "before_tool")
                stop_regs = _domain_registrations(hooks, "before_stop")
                self.assertEqual(len(tool_regs), 1)
                self.assertEqual(len(stop_regs), 1)

                # before_stop：空工作区没有有效交付，不允许以 completed 结束。
                stop_decision = stop_regs[0].hook(
                    SimpleNamespace(status="completed", turns=3))
                self.assertIsNotNone(stop_decision)
                self.assertFalse(stop_decision.allow)
                self.assertTrue(stop_decision.reason.strip())

                # before_tool：未自检的 pack 命令拦截，回执口径不变。
                tool_ctx = SimpleNamespace(
                    tool_name="bash",
                    arguments={"command": "python3 final_pack.py pack "
                                          + str(workspace)})
                tool_decision = tool_regs[0].hook(tool_ctx)
                self.assertFalse(tool_decision.allow)
                self.assertIn("selfcheck", tool_decision.reason)
            finally:
                session.close()

    def test_ctf_session_has_no_domain_guard(self):
        with TemporaryDirectory() as tmp:
            session = _make_session(Path(tmp), domain="ctf")
            try:
                runtime = session._runtime([])
                self.assertEqual(
                    _domain_registrations(runtime.hooks, "before_tool"), [])
                self.assertEqual(
                    _domain_registrations(runtime.hooks, "before_stop"), [])
            finally:
                session.close()

    def test_unknown_domain_session_has_no_guard(self):
        with TemporaryDirectory() as tmp:
            session = _make_session(Path(tmp), domain="research")
            try:
                runtime = session._runtime([])
                self.assertEqual(
                    _domain_registrations(runtime.hooks, "before_tool"), [])
                self.assertEqual(
                    _domain_registrations(runtime.hooks, "before_stop"), [])
            finally:
                session.close()

    def test_runtime_hooks_constructed_once(self):
        with TemporaryDirectory() as tmp:
            session = _make_session(Path(tmp), domain="datacon")
            try:
                instances: list[RuntimeHooks] = []

                class _CountingHooks(RuntimeHooks):
                    def __init__(self, *args, **kwargs):
                        super().__init__(*args, **kwargs)
                        instances.append(self)

                with patch(
                        "harness.tools.web_chat.server.RuntimeHooks",
                        _CountingHooks):
                    session._runtime([])
                self.assertEqual(len(instances), 1)
            finally:
                session.close()

    def test_guard_factory_failure_does_not_crash_session(self):
        def _failing_factory(_workspace):
            raise RuntimeError("guard unavailable")

        with TemporaryDirectory() as tmp:
            with patch("adapters.datacon.build_final_pack_hooks",
                       _failing_factory):
                session = _make_session(Path(tmp), domain="datacon")
                try:
                    runtime = session._runtime([])
                    self.assertEqual(
                        _domain_registrations(runtime.hooks, "before_tool"), [])
                    self.assertEqual(
                        _domain_registrations(runtime.hooks, "before_stop"), [])
                finally:
                    session.close()


if __name__ == "__main__":
    unittest.main()
