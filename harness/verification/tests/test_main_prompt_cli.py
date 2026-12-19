"""Prompt-file startup tests for the web launcher."""
from __future__ import annotations

import json
import os
import site
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.request import urlopen

from harness.tools import cli as launcher


ROOT = Path(__file__).resolve().parents[3]
SMOKE_TOKEN = "PROMPT_CLI_SMOKE_OK"
SMOKE_PROMPT = f"请只回复这串校验词，不要调用任何工具，不要添加其他内容：{SMOKE_TOKEN}"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _safe_child_env() -> dict[str, str]:
    """Pass only runtime paths and test settings, never inherited provider keys."""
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


class PromptWorkspaceTests(unittest.TestCase):
    def test_prompt_is_read_as_utf8_and_must_be_nonempty(self):
        with tempfile.TemporaryDirectory() as temporary:
            prompt = Path(temporary) / "task.md"
            prompt.write_bytes(b"\xef\xbb\xbf  solve this  \n")
            resolved, text = launcher._read_prompt(prompt)
            self.assertEqual(resolved, prompt.resolve())
            self.assertEqual(text, "solve this")
            prompt.write_text(" \n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "empty"):
                launcher._read_prompt(prompt)

    def test_default_workspace_uses_full_filename_and_never_reuses(self):
        with tempfile.TemporaryDirectory() as temporary:
            prompt = Path(temporary) / "same.stem.md"
            prompt.write_text("do work", encoding="utf-8")
            first = launcher._create_prompt_workspace(prompt.resolve(), None)
            second = launcher._create_prompt_workspace(prompt.resolve(), None)
            self.assertEqual(first.parent, prompt.parent)
            self.assertEqual(first.name, "same.stem.md.work")
            self.assertEqual(second.name, "same.stem.md.work-2")
            self.assertNotEqual(first, second)

    def test_explicit_workspace_is_used_as_the_exact_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prompt = root / "task.txt"
            prompt.write_text("do work", encoding="utf-8")
            requested = root / "chosen-workdir"
            actual = launcher._create_prompt_workspace(prompt.resolve(), requested)
            self.assertEqual(actual, requested.resolve())
            self.assertTrue(actual.is_dir())


class PromptLauncherEndToEndTests(unittest.TestCase):
    def test_cli_runs_prompt_in_default_and_explicit_workspaces(self):
        child_env = _safe_child_env()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prompt_dir = root / "prompts"
            prompt_dir.mkdir()
            prompt = prompt_dir / "single-run.md"
            prompt.write_text(SMOKE_PROMPT, encoding="utf-8")
            explicit = root / "explicit-workdir"
            prompt_arg = prompt.relative_to(root)

            for workdir_args, expected_workspace in (
                ([], prompt.resolve().with_name("single-run.md.work")),
                (["--workdir", "explicit-workdir"], explicit.resolve()),
            ):
                port = _free_port()
                command = [
                    sys.executable, str(ROOT / "harness" / "tools" / "cli.py"), str(prompt_arg),
                    "--host", "127.0.0.1", "--port", str(port),
                    "--base-url", launcher.DEFAULT_PROMPT_BASE_URL,
                    "--model", launcher.DEFAULT_PROMPT_MODEL,
                    "--no-browser", *workdir_args,
                ]
                process = subprocess.Popen(
                    command, cwd=root, env=child_env,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace")
                try:
                    state = None
                    deadline = time.monotonic() + 180
                    while time.monotonic() < deadline:
                        if process.poll() is not None:
                            output = process.communicate(timeout=2)[0]
                            self.fail(f"launcher exited early:\n{output}")
                        try:
                            with urlopen(
                                f"http://127.0.0.1:{port}/api/state", timeout=0.5
                            ) as response:
                                state = json.load(response)
                        except OSError:
                            time.sleep(0.05)
                            continue
                        if state.get("status") == "completed":
                            break
                        if state.get("status") in {
                            "failed", "error", "exception", "cancelled",
                        }:
                            self.fail(f"prompt run ended with {state.get('status')}")
                        time.sleep(0.05)

                    self.assertIsNotNone(state, "web console did not become ready")
                    self.assertEqual(state["status"], "completed")
                    self.assertEqual(Path(state["workspace"]), expected_workspace)
                    self.assertEqual(state["model"], launcher.DEFAULT_PROMPT_MODEL)
                    self.assertEqual(state["base_url"],
                                     launcher.DEFAULT_PROMPT_BASE_URL)
                    self.assertEqual(state["reasoning_effort"], "max")
                    contents = [str(item.get("content") or "")
                                for item in state["messages"]]
                    self.assertIn(SMOKE_PROMPT, contents)
                    self.assertTrue(any(SMOKE_TOKEN in content
                                        for content in contents), contents)
                finally:
                    subprocess.run(
                        [sys.executable, str(ROOT / "harness" / "tools" / "cli.py"), "--stop",
                         "--port", str(port)],
                        cwd=root, env=child_env, capture_output=True,
                        text=True, encoding="utf-8", errors="replace",
                        timeout=10, check=False)
                    if process.poll() is None:
                        process.wait(timeout=10)
                    process.communicate(timeout=2)


if __name__ == "__main__":
    unittest.main()
