"""One-shot inline prompt CLI tests for ``python main.py "<prompt>"``."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

from harness.tools import cli as launcher


def _stub_chat_session(seen: dict[str, object]):
    from types import SimpleNamespace
    from unittest import mock

    session = mock.MagicMock()
    session.session_id = "stub-session"
    session.adapter = SimpleNamespace(
        base_url="", model="", input_tokens=0, output_tokens=0)
    session.messages = [{"role": "assistant", "content": "done"}]
    session.status = "completed"
    session.last_run = {}
    session.thread = None
    session.start_run.return_value = True

    def factory(workspace, **kwargs):
        seen.update(kwargs)
        seen["workspace"] = workspace
        return session

    return factory


class InlinePromptCliTests(unittest.TestCase):
    def test_compat_prompt_config_uses_only_public_svip_values(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from unittest import mock

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / ".env").write_text(
                "SVIP_BASE_URL=https://file.example/v1\n"
                "SVIP_MODEL_NAME=file-model\n"
                "SVIP_API_KEY=sentinel-api-key\n",
                encoding="utf-8")
            output = io.StringIO()
            with mock.patch.object(launcher, "ROOT", root), \
                    mock.patch.dict(os.environ, {}, clear=True), \
                    mock.patch(
                        "adapters.model.openai_chat.resolve_default_config",
                        side_effect=AssertionError(
                            "compat config must not use the legacy resolver")) \
                    as legacy_resolver, \
                    redirect_stdout(output), redirect_stderr(output):
                config = launcher._resolve_compat_prompt_config()
                self.assertNotIn("SVIP_API_KEY", os.environ)
                self.assertNotIn("sentinel-api-key", output.getvalue())

            self.assertEqual(config,
                             ("https://file.example/v1", "file-model"))
            legacy_resolver.assert_not_called()

    def test_defaults_use_complete_svip_configuration(self):
        from unittest import mock

        seen: dict[str, object] = {}
        resolver = mock.Mock(return_value={
            "base_url": "https://svip.example/v1",
            "model": "svip-model",
            "source": "svip",
        })
        with tempfile.TemporaryDirectory() as temporary, \
                mock.patch("harness.tools.web_chat.server.ChatSession",
                           _stub_chat_session(seen)), \
                mock.patch(
                    "harness.tools.web_chat.providers.resolve_svip_config",
                    resolver), \
                mock.patch("harness.tools.langfuse_trace.trace_config_from_env",
                           return_value=None):
            args = launcher.build_parser().parse_args(
                ["--workdir", str(Path(temporary) / "work")])
            code = launcher._run_inline_prompt("solve it", args, "low")
        self.assertEqual(code, 0)
        resolver.assert_called_once_with()
        self.assertEqual(seen.get("base_url"), "https://svip.example/v1")
        self.assertEqual(seen.get("model"), "svip-model")

    def test_missing_or_partial_svip_fails_before_session_without_secrets(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from unittest import mock

        cases = (
            ({}, {"source": "none"},
             "[fail] missing SVIP_BASE_URL, SVIP_MODEL_NAME, SVIP_API_KEY"),
            ({
                "SVIP_BASE_URL": "https://svip.example/v1",
                "SVIP_MODEL_NAME": "svip-model",
            }, {"source": "partial"},
             "[fail] missing SVIP_BASE_URL, SVIP_MODEL_NAME, SVIP_API_KEY"),
        )
        for environment, config, expected in cases:
            with self.subTest(expected=expected), \
                    tempfile.TemporaryDirectory() as temporary, \
                    mock.patch.dict(os.environ, environment, clear=True), \
                    mock.patch("harness.tools.web_chat.server.ChatSession") as session_cls, \
                    mock.patch(
                        "harness.tools.web_chat.providers.resolve_svip_config",
                        return_value=config) as resolver:
                output = io.StringIO()
                args = launcher.build_parser().parse_args(
                    ["--workdir", str(Path(temporary) / "work")])
                with redirect_stdout(output), redirect_stderr(output):
                    code = launcher._run_inline_prompt("solve it", args, "low")
                self.assertEqual(code, 2)
                session_cls.assert_not_called()
                resolver.assert_called_once_with()
                self.assertEqual(output.getvalue().strip(), expected)
                self.assertNotIn("https://svip.example/v1", output.getvalue())
                self.assertNotIn("svip-model", output.getvalue())

    def test_explicit_overrides_are_compatible(self):
        from unittest import mock

        cases = (
            ("base only", "https://cli.example/v1", None,
             "https://cli.example/v1", "svip-model", True),
            ("model only", None, "cli-model",
             "https://svip.example/v1", "cli-model", True),
            ("both", "https://cli.example/v1", "cli-model",
             "https://cli.example/v1", "cli-model", False),
        )
        for label, base_url, model, expected_base, expected_model, resolve in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temporary:
                seen: dict[str, object] = {}
                resolver = mock.Mock(return_value={
                    "base_url": "https://svip.example/v1",
                    "model": "svip-model",
                    "source": "svip",
                })
                with mock.patch.dict(os.environ, {}, clear=True), \
                        mock.patch("harness.tools.web_chat.server.ChatSession",
                                   _stub_chat_session(seen)), \
                        mock.patch(
                            "harness.tools.web_chat.providers.resolve_svip_config",
                            resolver), \
                        mock.patch(
                            "harness.tools.langfuse_trace.trace_config_from_env",
                            return_value=None):
                    args = launcher.build_parser().parse_args(
                        ["--workdir", str(Path(temporary) / "work")])
                    args.base_url = base_url
                    args.model = model
                    code = launcher._run_inline_prompt("solve it", args, "low")
                self.assertEqual(code, 0)
                self.assertEqual(seen.get("base_url"), expected_base)
                self.assertEqual(seen.get("model"), expected_model)
                if resolve:
                    resolver.assert_called_once_with()
                else:
                    resolver.assert_not_called()

    def test_existing_file_is_still_a_prompt_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            prompt = Path(temporary) / "task.md"
            prompt.write_text("do work", encoding="utf-8")
            self.assertEqual(launcher._existing_prompt_file(str(prompt)),
                             prompt.resolve())
            self.assertIsNone(launcher._existing_prompt_file("plain prompt"))

    def test_prompt_file_stdin_runs_inline_without_argv_text(self):
        import argparse
        import io
        from unittest import mock

        seen: dict[str, object] = {}

        def fake_inline(text, args, reasoning, system_prompt=None):
            seen["text"] = text
            seen["args"] = args
            return 0

        parser = launcher.build_parser()
        args = parser.parse_args(["--prompt-file", "-", "--workdir", "work"])
        with mock.patch.object(launcher, "_load_local_env"), \
                mock.patch.object(launcher, "_run_inline_prompt",
                                  side_effect=fake_inline), \
                mock.patch.object(sys, "stdin", io.StringIO("读 stdin 的任务")), \
                mock.patch.dict(os.environ, {"OI_WEB_REASONING": "low"}):
            code = launcher.run(args)
        self.assertEqual(code, 0)
        self.assertEqual(seen["text"], "读 stdin 的任务")
        self.assertEqual(getattr(seen["args"], "prompt_file"), "-")

    def test_inline_prompt_session_gets_direction_check_arbitrator(self):
        import argparse
        from types import SimpleNamespace
        from unittest import mock

        seen: dict[str, object] = {}

        class _StubSession:
            def __init__(self, workspace, **kwargs):
                seen.update(kwargs)
                seen["workspace"] = workspace
                self.session_id = kwargs.get("session_id", "")
                self.adapter = SimpleNamespace(
                    base_url="", model="", input_tokens=0, output_tokens=0)
                self.messages = [{"role": "assistant", "content": "done"}]
                self.status = "completed"
                self.last_run = {}
                self.thread = None

            def _on_event(self, event):
                pass

            def _on_response(self, response):
                pass

            def start_run(self, text):
                return True

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as temporary, \
                mock.patch("harness.tools.web_chat.server.ChatSession",
                           _StubSession), \
                mock.patch("harness.tools.langfuse_trace.trace_config_from_env",
                           return_value=None):
            args = argparse.Namespace(
                workspace=str(Path(temporary) / "work"), workdir=None,
                base_url="http://127.0.0.1:1/v1", model="m",
                context_window=None, compact_budget=None, approval=False,
                deadline_epoch=1799999999.0)
            self.assertEqual(launcher._run_inline_prompt("solve it", args, "low"), 0)
        from adapters.harnessbench import ProgrammingIntentArbitrator
        self.assertIsInstance(seen.get("intent_arbitrator"),
                              ProgrammingIntentArbitrator)
        self.assertEqual(seen.get("run_deadline_epoch"), 1799999999.0)

    def test_inline_prompt_passes_custom_system_prompt_to_session(self):
        import argparse
        from types import SimpleNamespace
        from unittest import mock

        seen: dict[str, object] = {}

        class _StubSession:
            def __init__(self, workspace, **kwargs):
                seen.update(kwargs)
                self.session_id = kwargs.get("session_id", "")
                self.adapter = SimpleNamespace(
                    base_url="", model="", input_tokens=0, output_tokens=0)
                self.messages = [{"role": "assistant", "content": "done"}]
                self.status = "completed"
                self.last_run = {}
                self.thread = None

            def _on_event(self, event):
                pass

            def _on_response(self, response):
                pass

            def start_run(self, text):
                return True

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as temporary, \
                mock.patch("harness.tools.web_chat.server.ChatSession",
                           _StubSession), \
                mock.patch("harness.tools.langfuse_trace.trace_config_from_env",
                           return_value=None):
            args = argparse.Namespace(
                workspace=str(Path(temporary) / "work"), workdir=None,
                base_url="http://127.0.0.1:1/v1", model="m",
                context_window=None, compact_budget=None, approval=False)
            self.assertEqual(
                launcher._run_inline_prompt("solve it", args, "low",
                                            system_prompt="SYS_OVERRIDE"), 0)
        self.assertEqual(seen.get("system_prompt"), "SYS_OVERRIDE")

    def test_parser_accepts_system_prompt_file(self):
        parser = launcher.build_parser()
        args = parser.parse_args(
            ["hello", "--system-prompt-file", "competition/system_prompt.md"])
        self.assertEqual(args.system_prompt_file,
                         Path("competition/system_prompt.md"))

    def test_parser_accepts_deadline_epoch(self):
        parser = launcher.build_parser()
        args = parser.parse_args(["hello", "--deadline-epoch", "1799999999"])
        self.assertEqual(args.deadline_epoch, 1799999999.0)

    def test_console_session_manager_passes_direction_check_arbitrator(self):
        from unittest import mock

        seen: dict[str, object] = {}

        class _StubSession:
            def __init__(self, workspace, **kwargs):
                seen.update(kwargs)

        with tempfile.TemporaryDirectory() as temporary, \
                mock.patch("harness.tools.web_chat.server.ChatSession",
                           _StubSession):
            from harness.tools.web_chat.sessions import SessionManager
            judge = object()
            SessionManager(Path(temporary) / "console",
                           intent_arbitrator=judge)
        self.assertIs(seen.get("intent_arbitrator"), judge)


if __name__ == "__main__":
    unittest.main()
