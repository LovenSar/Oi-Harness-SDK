"""Prompt-file startup tests for the web launcher."""
from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import site
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.request import urlopen

from harness.tools import cli as launcher


ROOT = Path(__file__).resolve().parents[3]


class _LoopbackServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _start_provider():
    state = {"prompts": [], "authorization": [], "reasoning_efforts": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def _send(self, status: int, payload: dict) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/v1/models":
                self._send(200, {"data": [{
                    "id": "prompt-test-model",
                    "context_length": 8192,
                    "max_output_tokens": 1024,
                    "tool_call": False,
                }]})
                return
            self._send(404, {"error": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            if self.path != "/v1/chat/completions":
                self._send(404, {"error": "not found"})
                return
            messages = payload.get("messages") or []
            prompt = next((str(item.get("content") or "")
                           for item in reversed(messages)
                           if item.get("role") == "user"), "")
            state["prompts"].append(prompt)
            state["authorization"].append(self.headers.get("Authorization"))
            state["reasoning_efforts"].append(payload.get("reasoning_effort"))
            self._send(200, {
                "choices": [{"message": {"role": "assistant",
                                          "content": "PROMPT_CLI_SMOKE_OK"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 2},
            })

    server = _LoopbackServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}/v1"
    return server, thread, state, base_url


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
        provider, provider_thread, provider_state, base_url = _start_provider()
        child_env = _safe_child_env()
        try:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                prompt_dir = root / "prompts"
                prompt_dir.mkdir()
                prompt = prompt_dir / "single-run.md"
                prompt.write_text("Return the result for prompt CLI smoke test.",
                                  encoding="utf-8")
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
                        "--base-url", base_url, "--model", "prompt-test-model",
                        "--no-browser", *workdir_args,
                    ]
                    process = subprocess.Popen(
                        command, cwd=root, env=child_env,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True, encoding="utf-8", errors="replace")
                    try:
                        state = None
                        deadline = time.monotonic() + 20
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
                            time.sleep(0.05)

                        self.assertIsNotNone(state, "web console did not become ready")
                        self.assertEqual(state["status"], "completed")
                        self.assertEqual(Path(state["workspace"]), expected_workspace)
                        contents = [str(item.get("content") or "")
                                    for item in state["messages"]]
                        self.assertIn("Return the result for prompt CLI smoke test.",
                                      contents)
                        self.assertIn("PROMPT_CLI_SMOKE_OK", contents)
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

                self.assertEqual(provider_state["prompts"], [
                    "Return the result for prompt CLI smoke test.",
                    "Return the result for prompt CLI smoke test.",
                ])
                self.assertEqual(provider_state["authorization"], [None, None])
                self.assertEqual(provider_state["reasoning_efforts"], ["max", "max"])
        finally:
            provider.shutdown()
            provider.server_close()
            provider_thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
