"""MCP five-state lifecycle, classified backoff, and enable/disable gate."""
from __future__ import annotations

import io
import sys
import tempfile
import textwrap
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

from agent_runtime.extensions.mcp_client import MCPClient, MCPError
from agent_runtime.extensions.mcp_http import MCPHttpClient
from agent_runtime.extensions.mcp_lifecycle import (
    ConnectionLifecycle,
    ConnectionState,
    classify_error,
)

SERVER = textwrap.dedent('''
    import json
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
            result = {"protocolVersion": "2024-11-05", "capabilities": {},
                      "serverInfo": {"name": "fake", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": "echo"}]}
        elif method == "tools/call":
            result = {"content": [{"type": "text", "text": "ok"}]}
        else:
            result = {}
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}),
              flush=True)
''')


class LifecycleMachineTests(unittest.TestCase):
    def _life(self, delays: list[float]) -> ConnectionLifecycle:
        return ConnectionLifecycle(
            max_attempts=3, cap_seconds=30,
            clock=lambda: 0.0,
            sleeper=lambda delay: delays.append(delay))

    def test_transient_backoff_then_disabled(self):
        delays: list[float] = []
        life = self._life(delays)
        life.mark_connected()
        calls = {"n": 0, "inflight": 0, "peak": 0}

        def fail():
            calls["inflight"] += 1
            calls["peak"] = max(calls["peak"], calls["inflight"])
            calls["n"] += 1
            calls["inflight"] -= 1
            raise TimeoutError("request timed out")

        with self.assertRaises(TimeoutError):
            life.run_idempotent(fail)
        connected_at = life.history.index(ConnectionState.CONNECTED)
        tail = life.history[connected_at:]
        self.assertEqual(tail[0], ConnectionState.CONNECTED)
        self.assertEqual(tail[-1], ConnectionState.DISABLED)
        self.assertGreaterEqual(tail.count(ConnectionState.PENDING), 2)
        self.assertEqual(delays, [1.0, 2.0, 4.0])
        self.assertEqual(life.attempts, 3)
        self.assertEqual(calls["n"], 3)
        self.assertEqual(calls["peak"], 1)

    def test_auth_does_not_retry_or_wait(self):
        delays: list[float] = []
        life = self._life(delays)
        life.mark_connected()

        class AuthFailure(Exception):
            code = 401

        action = life.observe(AuthFailure("unauthorized"))
        self.assertEqual(action, "stop")
        self.assertEqual(life.state, ConnectionState.NEEDS_AUTH)
        self.assertEqual(life.attempts, 0)
        self.assertEqual(delays, [])
        self.assertEqual(classify_error(AuthFailure("HTTP 403 forbidden")), "auth")

    def test_fatal_is_not_retried(self):
        delays: list[float] = []
        life = self._life(delays)
        life.mark_connected()
        calls = {"n": 0}

        def fail():
            calls["n"] += 1
            raise FileNotFoundError("command not found")

        with self.assertRaises(FileNotFoundError):
            life.run_idempotent(fail)
        self.assertEqual(calls["n"], 1)
        self.assertEqual(life.state, ConnectionState.FAILED)
        self.assertEqual(life.attempts, 0)
        self.assertEqual(delays, [])

    def test_call_tool_failure_is_not_retried(self):
        delays: list[float] = []
        life = self._life(delays)
        life.mark_connected()
        calls = {"n": 0}

        def fail():
            calls["n"] += 1
            error = TimeoutError("request timed out")
            error.session_invalid = True
            raise error

        with self.assertRaises(TimeoutError):
            life.invoke_once(fail)
        self.assertEqual(calls["n"], 1)
        self.assertEqual(delays, [])
        self.assertEqual(life.attempts, 0)
        self.assertEqual(life.state, ConnectionState.PENDING)


class ClientGateTests(unittest.TestCase):
    def test_disable_then_enable_stdio(self):
        with tempfile.TemporaryDirectory() as temporary:
            server = Path(temporary) / "server.py"
            server.write_text(SERVER, encoding="utf-8")
            client = MCPClient([sys.executable, str(server)], timeout=5)
            closed: list[int] = []
            original = client.close

            def spy_close():
                closed.append(1)
                original()

            client.close = spy_close
            try:
                client.initialize()
                process = client.process
                self.assertIsNotNone(process)
                client.disable()
                self.assertEqual(closed, [1])
                self.assertIsNone(client.process)
                self.assertIsNotNone(process.poll())
                self.assertEqual(client.connection_state, ConnectionState.DISABLED)
                with self.assertRaisesRegex(MCPError, "disabled"):
                    client.call_tool("echo", {})
                info = client.enable()
                self.assertEqual(info["serverInfo"]["name"], "fake")
                self.assertEqual(client.connection_state, ConnectionState.CONNECTED)
                result = client.call_tool("echo", {})
                self.assertEqual(result["content"][0]["text"], "ok")
            finally:
                client.close()

    def test_missing_command_is_fatal_without_backoff(self):
        delays: list[float] = []
        life = ConnectionLifecycle(sleeper=lambda delay: delays.append(delay))
        client = MCPClient(["__no_such_mcp_binary__"], timeout=2, lifecycle=life)
        with self.assertRaises(MCPError):
            client.initialize()
        self.assertEqual(life.state, ConnectionState.FAILED)
        self.assertEqual(life.attempts, 0)
        self.assertEqual(delays, [])

    def test_http_auth_stops_without_retry(self):
        delays: list[float] = []
        life = ConnectionLifecycle(sleeper=lambda delay: delays.append(delay))
        client = MCPHttpClient("https://mcp.example/rpc", token="token", lifecycle=life)
        calls = {"n": 0}

        def urlopen(request, timeout=None):
            calls["n"] += 1
            raise urllib.error.HTTPError(
                request.full_url, 401, "unauthorized", Message(),
                io.BytesIO(b"invalid token"))

        with mock.patch("oi_core.extensions.mcp_http.urllib.request.urlopen",
                        side_effect=urlopen):
            with self.assertRaises(Exception):
                client.initialize()
        self.assertEqual(calls["n"], 1)
        self.assertEqual(client.connection_state, ConnectionState.NEEDS_AUTH)
        self.assertEqual(life.attempts, 0)
        self.assertEqual(delays, [])

    def test_sources_have_five_states_and_no_platform_api(self):
        root = Path(__file__).parent.parent / "oi_core" / "extensions"
        text = "\n".join(
            (root / name).read_text(encoding="utf-8")
            for name in ("mcp_lifecycle.py", "mcp_client.py", "mcp_http.py"))
        for name in ("CONNECTED", "FAILED", "NEEDS_AUTH", "PENDING", "DISABLED"):
            self.assertIn(name, text)
        self.assertNotIn("ctypes", text)
        self.assertNotIn("shell=True", text)
        self.assertNotIn("win32", text.lower())
        self.assertIn("self.command", text)


if __name__ == "__main__":
    unittest.main()
