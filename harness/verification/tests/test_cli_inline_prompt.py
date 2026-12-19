"""One-shot inline prompt CLI tests for ``python main.py "<prompt>"``."""
from __future__ import annotations

import json
import os
import site
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from harness.tools import cli as launcher

ROOT = Path(__file__).resolve().parents[3]


class _LoopbackServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False


def _start_provider():
    state = {"prompts": []}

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
            self._send(200, {
                "choices": [{"message": {"role": "assistant",
                                          "content": "INLINE_CLI_SMOKE_OK"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 2},
            })

    server = _LoopbackServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, state, f"http://127.0.0.1:{server.server_port}/v1"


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

    def test_inline_prompt_runs_headlessly_and_prints_answer(self):
        provider, provider_thread, state, base_url = _start_provider()
        try:
            with tempfile.TemporaryDirectory() as temporary:
                workdir = Path(temporary) / "work"
                command = [
                    sys.executable, str(ROOT / "main.py"),
                    "inline smoke prompt",
                    "--base-url", base_url, "--model", "prompt-test-model",
                    "--workdir", str(workdir), "--no-browser",
                ]
                finished = subprocess.run(
                    command, cwd=ROOT, env=_safe_child_env(),
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=60)
                self.assertEqual(finished.returncode, 0, finished.stderr)
                self.assertIn("INLINE_CLI_SMOKE_OK", finished.stdout)
                self.assertIn("[config]", finished.stderr)
                self.assertIn("[done] status=completed", finished.stderr)
                self.assertTrue(workdir.is_dir())
                self.assertEqual(state["prompts"], ["inline smoke prompt"])
        finally:
            provider.shutdown()
            provider.server_close()
            provider_thread.join(timeout=5)

    def test_existing_file_is_still_a_prompt_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            prompt = Path(temporary) / "task.md"
            prompt.write_text("do work", encoding="utf-8")
            self.assertEqual(launcher._existing_prompt_file(str(prompt)),
                             prompt.resolve())
            self.assertIsNone(launcher._existing_prompt_file("plain prompt"))


if __name__ == "__main__":
    unittest.main()
