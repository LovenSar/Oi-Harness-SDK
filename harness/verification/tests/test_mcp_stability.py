"""Stability tests for stdio MCPClient: env allowlist, stderr capture, process reaping."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from oi_core.extensions.mcp_client import MCPClient, MCPError, MCPSessionError, SAFE_ENV_KEYS
from oi_core.extensions.mcp_lifecycle import ConnectionLifecycle


ENV_ECHO_SERVER = textwrap.dedent('''
    import json
    import os
    import sys

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        if "id" not in message:
            continue
        method = message.get("method")
        if method == "initialize":
            result = {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "serverInfo": {"name": "env-echo", "version": "1"},
            }
        elif method == "tools/call":
            result = {"env": dict(os.environ)}
        else:
            result = {}
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}),
              flush=True)
''')

CRASH_WITH_STDERR_SERVER = textwrap.dedent('''
    import sys

    sys.stderr.write("diagnostic-line-1: missing config\\n")
    sys.stderr.write("diagnostic-line-2: fatal crash\\n")
    sys.stderr.flush()
    sys.exit(2)
''')

NOISY_STDERR_CRASH_SERVER = textwrap.dedent('''
    import sys

    for i in range(60):
        sys.stderr.write(f"noise-line-{i:02d}-" + ("x" * 120) + "\\n")
    sys.stderr.write("final-crash-marker\\n")
    sys.stderr.flush()
    sys.exit(1)
''')

STUBBORN_SERVER = textwrap.dedent('''
    import json
    import signal
    import subprocess
    import sys
    import time

    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    # Spawn a child holding stdout/stderr open to verify process-group kill.
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        if "id" not in message:
            continue
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": {"pid": child.pid}}),
              flush=True)
    while True:
        time.sleep(1)
''')


class MCPClientStabilityTests(unittest.TestCase):
    def test_env_allowlist_strips_secrets_and_passes_explicit_env(self):
        self.assertIn("PATH", SAFE_ENV_KEYS)
        self.assertNotIn("LLM_API_KEY", SAFE_ENV_KEYS)
        self.assertNotIn("CTFY_TOKEN", SAFE_ENV_KEYS)

        with tempfile.TemporaryDirectory() as temporary:
            server = Path(temporary) / "env_server.py"
            server.write_text(ENV_ECHO_SERVER, encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {
                    "LLM_API_KEY": "secret-llm-key",
                    "OPENAI_API_KEY": "secret-openai-key",
                    "CTFY_TOKEN": "secret-ctfy-token",
                    "CUSTOM_UNSAFE_VAR": "should-not-leak",
                },
                clear=False,
            ):
                client = MCPClient(
                    [sys.executable, str(server)],
                    timeout=5,
                    env={"FOO": "bar"},
                )
                try:
                    client.initialize()
                    result = client.call_tool("dump_env", {})
                finally:
                    client.close()
        child_env = result["env"]
        self.assertNotIn("LLM_API_KEY", child_env)
        self.assertNotIn("OPENAI_API_KEY", child_env)
        self.assertNotIn("CTFY_TOKEN", child_env)
        self.assertNotIn("CUSTOM_UNSAFE_VAR", child_env)
        self.assertEqual(child_env.get("FOO"), "bar")
        self.assertIn("PATH", child_env)

    def test_stderr_diagnostic_included_on_startup_crash(self):
        with tempfile.TemporaryDirectory() as temporary:
            server = Path(temporary) / "crash_server.py"
            server.write_text(CRASH_WITH_STDERR_SERVER, encoding="utf-8")
            life = ConnectionLifecycle(max_attempts=0)
            client = MCPClient(
                [sys.executable, str(server)],
                timeout=5,
                lifecycle=life,
            )
            try:
                with self.assertRaises(MCPSessionError) as ctx:
                    client.initialize()
                self.assertIsInstance(ctx.exception, MCPError)
                msg = str(ctx.exception)
                self.assertIn("diagnostic-line-1: missing config", msg)
                self.assertIn("diagnostic-line-2: fatal crash", msg)
            finally:
                client.close()

    def test_stderr_ring_buffer_is_bounded_and_keeps_tail(self):
        with tempfile.TemporaryDirectory() as temporary:
            server = Path(temporary) / "noisy_crash.py"
            server.write_text(NOISY_STDERR_CRASH_SERVER, encoding="utf-8")
            client = MCPClient([sys.executable, str(server)], timeout=5)
            try:
                with self.assertRaises(MCPSessionError) as ctx:
                    client.request("tools/list")
                msg = str(ctx.exception)
                self.assertIn("final-crash-marker", msg)
                self.assertNotIn("noise-line-00-", msg)
                self.assertLessEqual(len(msg), 5000)
            finally:
                client.close()

    def test_close_kills_stubborn_process_group_and_reaps_without_zombie(self):
        with tempfile.TemporaryDirectory() as temporary:
            server = Path(temporary) / "stubborn.py"
            server.write_text(STUBBORN_SERVER, encoding="utf-8")
            client = MCPClient([sys.executable, str(server)], timeout=5)
            client.start()
            process = client.process
            self.assertIsNotNone(process)
            info = client.request("ping")
            child_pid = info["pid"]
            client.close()

            self.assertIsNone(client.process)
            self.assertIsNotNone(process.returncode)
            self.assertIsNotNone(process.poll())
            if client._reader is not None:
                self.assertFalse(client._reader.is_alive())
            if client._stderr_reader is not None:
                self.assertFalse(client._stderr_reader.is_alive())
            # Grandchild in the same session/pgid should also be terminated on POSIX.
            if os.name != "nt":
                deadline = time.monotonic() + 1.0
                while True:
                    try:
                        os.kill(child_pid, 0)
                    except ProcessLookupError:
                        break
                    if time.monotonic() >= deadline:
                        self.fail(f"grandchild pid {child_pid} still alive after close()")
                    time.sleep(0.02)


if __name__ == "__main__":
    unittest.main()
