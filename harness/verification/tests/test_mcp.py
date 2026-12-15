"""Minimal stdio MCP client tests with a local fake server."""
from __future__ import annotations

import json
import sys
import tempfile
import textwrap
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from oi_core.extensions.mcp_client import MCPClient, MCPError, MCPSessionError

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
            result = {"tools": [{"name": "echo", "description": "echo",
                                 "inputSchema": {"type": "object"}}]}
        elif method == "tools/call":
            result = {"content": [{"type": "text",
                                   "text": json.dumps(message.get("params", {}))}]}
        else:
            print(json.dumps({"jsonrpc": "2.0", "id": message["id"],
                              "error": {"code": -32601, "message": "unknown"}}), flush=True)
            continue
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
''')

REORDERED_SERVER = textwrap.dedent('''
    import json
    import sys

    requests = [json.loads(sys.stdin.readline()) for _ in range(2)]
    for message in reversed(requests):
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"],
                          "result": {"label": message["params"]["label"]}}), flush=True)
''')

NOISY_SERVER = textwrap.dedent('''
    import json
    import sys

    for line in sys.stdin:
        message = json.loads(line)
        if "id" not in message:
            continue
        for index in range(5000):
            print(json.dumps({"jsonrpc": "2.0", "method": "notifications/progress",
                              "params": {"index": index}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"],
                          "result": {"ok": True}}), flush=True)
''')

HOLD_SERVER = textwrap.dedent('''
    import json
    import sys
    import time

    for line in sys.stdin:
        message = json.loads(line)
        if "id" not in message:
            continue
        time.sleep(0.25)
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"],
                          "result": {"ok": True}}), flush=True)
''')

OVERSIZED_SERVER = textwrap.dedent('''
    import json
    import sys

    message = json.loads(sys.stdin.readline())
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"],
                      "result": {"text": "x" * 2048}}), flush=True)
''')


class MCPClientTests(unittest.TestCase):
    def test_initialize_list_and_call(self):
        with tempfile.TemporaryDirectory() as temporary:
            server = Path(temporary) / "server.py"
            server.write_text(SERVER, encoding="utf-8")
            client = MCPClient([sys.executable, str(server)], timeout=5)
            try:
                info = client.initialize()
                tools = client.list_tools()
                result = client.call_tool("echo", {"value": "ok"})
            finally:
                client.close()
        self.assertEqual(info["serverInfo"]["name"], "fake")
        self.assertEqual(tools[0]["name"], "echo")
        self.assertIn("ok", result["content"][0]["text"])

    def test_unknown_method_raises_mcp_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            server = Path(temporary) / "server.py"
            server.write_text(SERVER, encoding="utf-8")
            client = MCPClient([sys.executable, str(server)], timeout=5)
            try:
                with self.assertRaises(MCPError):
                    client.request("bad")
            finally:
                client.close()

    def test_concurrent_requests_receive_their_own_out_of_order_responses(self):
        with tempfile.TemporaryDirectory() as temporary:
            server = Path(temporary) / "server.py"
            server.write_text(REORDERED_SERVER, encoding="utf-8")
            client = MCPClient([sys.executable, str(server)], timeout=5)
            try:
                client.start()
                with ThreadPoolExecutor(max_workers=2) as executor:
                    first = executor.submit(client.request, "first", {"label": "one"})
                    second = executor.submit(client.request, "second", {"label": "two"})
                    results = (first.result(timeout=5), second.result(timeout=5))
            finally:
                client.close()
        self.assertEqual({item["label"] for item in results}, {"one", "two"})

    def test_unsolicited_notifications_are_ignored_without_blocking_response(self):
        with tempfile.TemporaryDirectory() as temporary:
            server = Path(temporary) / "server.py"
            server.write_text(NOISY_SERVER, encoding="utf-8")
            client = MCPClient([sys.executable, str(server)], timeout=5)
            try:
                self.assertEqual(client.request("tools/list"), {"ok": True})
            finally:
                client.close()

    def test_pending_request_count_is_bounded(self):
        with tempfile.TemporaryDirectory() as temporary:
            server = Path(temporary) / "server.py"
            server.write_text(HOLD_SERVER, encoding="utf-8")
            client = MCPClient([sys.executable, str(server)], timeout=5,
                               max_pending_requests=1)
            try:
                client.start()
                with ThreadPoolExecutor(max_workers=1) as executor:
                    first = executor.submit(client.request, "first")
                    with client._condition:
                        self.assertTrue(client._condition.wait_for(
                            lambda: len(client._pending) == 1, timeout=2))
                    with self.assertRaisesRegex(MCPError, "in-flight request limit"):
                        client.request("second")
                    self.assertEqual(first.result(timeout=5), {"ok": True})
            finally:
                client.close()

    def test_pending_request_limit_must_be_bounded_and_positive(self):
        for value in (0, 257, True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                MCPClient([sys.executable, "-c", "pass"], max_pending_requests=value)

    def test_oversized_server_message_fails_the_connection(self):
        with tempfile.TemporaryDirectory() as temporary:
            server = Path(temporary) / "server.py"
            server.write_text(OVERSIZED_SERVER, encoding="utf-8")
            client = MCPClient([sys.executable, str(server)], timeout=5,
                               maximum_message_chars=1024)
            try:
                with self.assertRaisesRegex(MCPError, "size limit"):
                    client.request("tools/call")
            finally:
                client.close()

    def test_message_size_limit_must_be_bounded(self):
        for value in (0, 1023, 16_000_001, True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                MCPClient([sys.executable, "-c", "pass"], maximum_message_chars=value)

    def test_empty_command_is_rejected(self):
        with self.assertRaises(ValueError):
            MCPClient([])

    def test_timeout_invalidates_the_session_and_does_not_replay(self):
        with tempfile.TemporaryDirectory() as temporary:
            server = Path(temporary) / "server.py"
            count = Path(temporary) / "count.txt"
            server.write_text(textwrap.dedent(f'''
                import json
                import sys
                from pathlib import Path
                count = Path({str(count)!r})
                for line in sys.stdin:
                    if not line.strip():
                        continue
                    seen = int(count.read_text(encoding="utf-8") or "0") if count.exists() else 0
                    count.write_text(str(seen + 1), encoding="utf-8")
            '''), encoding="utf-8")
            client = MCPClient([sys.executable, str(server)], timeout=0.2)
            try:
                with self.assertRaises(MCPSessionError) as first:
                    client.call_tool("echo", {"value": 1})
                self.assertTrue(first.exception.session_invalid)
                with self.assertRaisesRegex(MCPSessionError, "refusing to replay"):
                    client.call_tool("echo", {"value": 1})
                self.assertEqual(count.read_text(encoding="utf-8"), "1")
            finally:
                client.close()


if __name__ == "__main__":
    unittest.main()
