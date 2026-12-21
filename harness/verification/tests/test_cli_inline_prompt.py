"""One-shot inline prompt CLI tests for ``python main.py "<prompt>"``."""
from __future__ import annotations

import os
import site
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from harness.tools import cli as launcher

ROOT = Path(__file__).resolve().parents[3]
SMOKE_TOKEN = "INLINE_CLI_SMOKE_OK"
SMOKE_PROMPT = f"请只回复这串校验词，不要调用任何工具，不要添加其他内容：{SMOKE_TOKEN}"


def _safe_child_env() -> dict[str, str]:
    package_paths = [*site.getsitepackages(), site.getusersitepackages()]
    env = {
        "PATH": os.defpath,
        "OI_WEB_API_KEY": "",
        "OI_WEB_STREAM": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": os.pathsep.join([str(ROOT), *package_paths]),
    }
    for name in ("SYSTEMROOT", "TEMP", "TMP"):
        value = os.environ.get(name)
        if value:
            env[name] = value
    return env


class InlinePromptCliTests(unittest.TestCase):
    def test_defaults_target_local_gateway_and_flash_model(self):
        self.assertEqual(launcher.DEFAULT_PROMPT_BASE_URL,
                         "http://127.0.0.1:3425/v1")
        self.assertEqual(launcher.DEFAULT_PROMPT_MODEL,
                         "opencode-go/deepseek-v4.1-flash")

    def test_inline_prompt_uses_default_real_model_and_prints_answer(self):
        with tempfile.TemporaryDirectory() as temporary:
            workdir = Path(temporary) / "work"
            command = [
                sys.executable, str(ROOT / "main.py"), SMOKE_PROMPT,
                "--workdir", str(workdir), "--no-browser",
            ]
            finished = subprocess.run(
                command, cwd=ROOT, env=_safe_child_env(),
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=180)
            self.assertEqual(finished.returncode, 0, finished.stderr)
            self.assertIn(SMOKE_TOKEN, finished.stdout)
            self.assertIn(
                f"[config] base_url={launcher.DEFAULT_PROMPT_BASE_URL} "
                f"model={launcher.DEFAULT_PROMPT_MODEL}",
                finished.stderr)
            self.assertIn("[done] status=completed", finished.stderr)
            self.assertTrue(workdir.is_dir())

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
