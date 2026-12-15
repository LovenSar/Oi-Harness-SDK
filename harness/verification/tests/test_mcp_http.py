"""Streamable HTTP MCP decoding and response helpers."""
from __future__ import annotations

from contextlib import contextmanager
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from agent_runtime.mcp_http import MCPHttpClient, MCPHttpError, MCPSessionError, _decode_body


class MCPHttpTests(unittest.TestCase):
    def test_decodes_sse_message(self):
        body = 'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n'
        self.assertEqual(_decode_body(body)["result"], {"ok": True})

    def test_decodes_sse_message_matching_expected_id(self):
        body = (
            'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress","params":{"p":1}}\n\n'
            'event: message\ndata: {"jsonrpc":"2.0","id":99,"result":{"wrong":true}}\n\n'
            'event: message\ndata: {"jsonrpc":"2.0","id":2,"result":{"matched":true}}\n\n'
        )
        self.assertEqual(_decode_body(body, expected_id=2)["result"], {"matched": True})
        with self.assertRaises(MCPHttpError):
            _decode_body(body, expected_id=3)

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

        @contextmanager
        def fake_stream(method, url, **kwargs):
            calls.append(url)
            yield httpx.Response(404, content=b"session not found")

        with mock.patch("oi_core.extensions.mcp_http.stream_request",
                        side_effect=fake_stream):
            with self.assertRaises(MCPSessionError) as first:
                client.call_tool("echo", {"value": 1})
            self.assertTrue(first.exception.session_invalid)
            with self.assertRaisesRegex(MCPSessionError, "refusing to replay"):
                client.call_tool("echo", {"value": 1})
        self.assertEqual(len(calls), 1)

    def test_sse_stream_enforces_byte_cap_without_newlines(self):
        client = MCPHttpClient("https://mcp.example/rpc", maximum=1024)

        class _OverSizedResponse:
            def iter_bytes(self):
                yield b"data: " + b"x" * 600
                yield b"y" * 600
                raise AssertionError("should not read past byte cap")

        with self.assertRaisesRegex(MCPHttpError, "size limit"):
            client._read_sse_stream(_OverSizedResponse(), expected_id=1)

    def test_sse_rejects_duplicate_matching_request_ids(self):
        body = (
            'event: message\ndata: {"jsonrpc":"2.0","id":2,"result":{"a":1}}\n\n'
            'event: message\ndata: {"jsonrpc":"2.0","id":2,"result":{"b":2}}\n\n'
        )
        with self.assertRaisesRegex(MCPHttpError, "exactly one matching request id"):
            _decode_body(body, expected_id=2)

        client = MCPHttpClient("https://mcp.example/rpc")

        class _DupResponse:
            def iter_bytes(self):
                yield body.encode("utf-8")

        with self.assertRaisesRegex(MCPHttpError, "exactly one matching request id"):
            client._read_sse_stream(_DupResponse(), expected_id=2)

    def test_sse_rejects_malformed_json_frame(self):
        body = "event: message\ndata: {bad json\n\n"
        with self.assertRaisesRegex(MCPHttpError, "invalid JSON"):
            _decode_body(body, expected_id=1)

        client = MCPHttpClient("https://mcp.example/rpc")

        class _BadJsonResponse:
            def iter_bytes(self):
                yield body.encode("utf-8")

        with self.assertRaisesRegex(MCPHttpError, "invalid JSON"):
            client._read_sse_stream(_BadJsonResponse(), expected_id=1)


if __name__ == "__main__":
    unittest.main()
