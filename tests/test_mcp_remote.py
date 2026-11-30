"""Remote Streamable HTTP MCP transport and transport selection."""
from __future__ import annotations

import json
import sys
import unittest

from oi_core.extensions.mcp_client import MCPClient, open_mcp_client
from oi_core.extensions.mcp_http import MCPHttpClient, MCPHttpError
from oi_core.extensions.mcp_errors import MCPSessionError


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, payload, headers, timeout, maximum):
        self.calls.append({"url": url, "payload": payload,
                           "headers": dict(headers), "timeout": timeout})
        return self.responses.pop(0)


def _jsonrpc(request_id: int, result: dict) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result})


class RemoteMCPTests(unittest.TestCase):
    def test_initialize_captures_the_session_id(self):
        transport = FakeTransport([
            (200, {"Mcp-Session-Id": "sess-1"},
             _jsonrpc(1, {"protocolVersion": "2024-11-05"})),
            (202, {}, ""),
            (200, {}, _jsonrpc(2, {"tools": [{"name": "echo"}]})),
        ])
        client = MCPHttpClient("https://mcp.example/rpc",
                               transport=transport)
        client.initialize()
        tools = client.list_tools()
        self.assertEqual(tools, [{"name": "echo"}])
        self.assertEqual(transport.calls[2]["headers"]["Mcp-Session-Id"],
                         "sess-1")

    def test_sse_responses_pick_the_matching_request_id(self):
        body = (
            "event: message\n"
            'data: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n'
            "event: message\n"
            'data: {"jsonrpc":"2.0","id":1,"result":{"content":[{"type":"text","text":"ok"}]}}\n\n'
        )
        transport = FakeTransport([(200, {}, body)])
        client = MCPHttpClient("https://mcp.example/rpc",
                               transport=transport)
        result = client.call_tool("echo", {"value": 1})
        self.assertEqual(MCPHttpClient.tool_text(result), "ok")

    def test_http_500_is_a_plain_error(self):
        transport = FakeTransport([(500, {}, "upstream exploded")])
        client = MCPHttpClient("https://mcp.example/rpc",
                               transport=transport)
        with self.assertRaises(MCPHttpError):
            client.call_tool("echo")

    def test_empty_request_response_is_not_treated_as_success(self):
        client = MCPHttpClient("https://mcp.example/rpc",
                               transport=FakeTransport([(202, {}, "")]))
        with self.assertRaisesRegex(MCPHttpError, "matching request id"):
            client.call_tool("echo")

    def test_notification_only_sse_is_not_treated_as_request_response(self):
        body = ('event: message\ndata: '
                '{"jsonrpc":"2.0","method":"notifications/progress"}\n\n')
        client = MCPHttpClient("https://mcp.example/rpc",
                               transport=FakeTransport([(200, {}, body)]))
        with self.assertRaisesRegex(MCPHttpError, "matching request id"):
            client.call_tool("echo")

    def test_sse_multiline_data_is_joined_before_json_decode(self):
        body = ('event: message\n'
                'data: {"jsonrpc":"2.0",\n'
                'data: "id":1,"result":{"ok":true}}\n\n')
        client = MCPHttpClient("https://mcp.example/rpc",
                               transport=FakeTransport([(200, {}, body)]))
        self.assertEqual(client.call_tool("echo"), {"ok": True})

    def test_boolean_id_does_not_match_integer_request_id(self):
        body = json.dumps({"jsonrpc": "2.0", "id": True,
                           "result": {"ok": True}})
        client = MCPHttpClient("https://mcp.example/rpc",
                               transport=FakeTransport([(200, {}, body)]))
        with self.assertRaisesRegex(MCPHttpError, "matching request id"):
            client.call_tool("echo")

    def test_multibyte_response_limit_counts_utf8_bytes(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 1,
                           "result": {"text": "界" * 600}},
                          ensure_ascii=False)
        self.assertLess(len(body), 1024)
        self.assertGreater(len(body.encode("utf-8")), 1024)
        client = MCPHttpClient("https://mcp.example/rpc", maximum=1024,
                               transport=FakeTransport([(200, {}, body)]))
        with self.assertRaisesRegex(MCPHttpError, "size limit"):
            client.call_tool("echo")

    def test_missing_session_is_not_replayed(self):
        transport = FakeTransport([(404, {}, "session not found")])
        client = MCPHttpClient("https://mcp.example/rpc",
                               transport=transport)
        with self.assertRaises(MCPSessionError):
            client.call_tool("echo")
        with self.assertRaisesRegex(MCPSessionError, "refusing to replay"):
            client.call_tool("echo")
        self.assertEqual(len(transport.calls), 1)

    def test_token_is_optional(self):
        transport = FakeTransport([
            (200, {}, _jsonrpc(1, {"ok": True})),
            (202, {}, ""),
        ])
        client = MCPHttpClient("https://mcp.example/rpc",
                               transport=transport)
        client.initialize()
        self.assertNotIn("Authorization", transport.calls[0]["headers"])

    def test_open_mcp_client_selects_the_transport(self):
        http = open_mcp_client({"url": "https://mcp.example/rpc",
                                "token": "t"})
        stdio = open_mcp_client({"command": [sys.executable, "-c", "pass"]})
        self.assertIsInstance(http, MCPHttpClient)
        self.assertIsInstance(stdio, MCPClient)
        with self.assertRaises(ValueError):
            open_mcp_client({"url": "https://x", "command": ["x"]})
        with self.assertRaises(ValueError):
            open_mcp_client({})


if __name__ == "__main__":
    unittest.main()
