"""Streamable HTTP MCP decoding and response helpers."""
from __future__ import annotations

import io
import json
import sys
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

from agent_runtime.mcp_http import MCPHttpClient, MCPHttpError, MCPSessionError, _decode_body


class MCPHttpTests(unittest.TestCase):
    def test_decodes_sse_message(self):
        body = 'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n'
        self.assertEqual(_decode_body(body)["result"], {"ok": True})

    def test_decodes_plain_json(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}})
        self.assertEqual(_decode_body(body)["result"], {"ok": True})

    def test_empty_body_is_an_empty_object(self):
        self.assertEqual(_decode_body(""), {})

    def test_tool_text_flattens_content(self):
        result = {"content": [{"type": "text", "text": "a"},
                              {"type": "text", "text": "b"}]}
        self.assertEqual(MCPHttpClient.tool_text(result), "a\nb")

    def test_invalid_body_raises(self):
        with self.assertRaises(MCPHttpError):
            _decode_body("not json")

    def test_missing_http_session_is_not_replayed(self):
        client = MCPHttpClient("https://mcp.example/rpc", token="token")
        calls = []

        def urlopen(request, timeout=None):
            calls.append(request.full_url)
            raise urllib.error.HTTPError(
                request.full_url, 404, "missing", Message(),
                io.BytesIO(b"session not found"))

        with mock.patch("oi_core.extensions.mcp_http.urllib.request.urlopen",
                        side_effect=urlopen):
            with self.assertRaises(MCPSessionError) as first:
                client.call_tool("echo", {"value": 1})
            self.assertTrue(first.exception.session_invalid)
            with self.assertRaisesRegex(MCPSessionError, "refusing to replay"):
                client.call_tool("echo", {"value": 1})
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
