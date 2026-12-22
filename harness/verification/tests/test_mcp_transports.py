"""Transport selection and injected-transport tests for the MCP clients.

Every test uses an in-memory fake session: no real socket is opened and no
external process is started.  Covers WebSocket, legacy HTTP+SSE, in-process
SDK transports and the :func:`open_mcp_client` selection rules.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from oi_core.extensions.mcp_client import MCPClient, open_mcp_client
from oi_core.extensions.mcp_errors import MCPError, MCPSessionError
from oi_core.extensions.mcp_http import MCPHttpClient
from oi_core.extensions.mcp_lifecycle import ConnectionState
from oi_core.extensions.mcp_sdk import MCPInProcessClient
from oi_core.extensions.mcp_sse import MCPSseClient, MCPSseError, _extract_endpoint
from oi_core.extensions.mcp_ws import MCPWebSocketClient, MCPWebSocketError
from oi_core.transport import iter_sse_events


# ---------------------------------------------------------------------------
# WebSocket fakes
# ---------------------------------------------------------------------------


class FakeWsSession:
    """In-memory WebSocket session answering from a method -> result map."""

    def __init__(self, routes: dict, *, fail_on: str | None = None,
                 oversized: bool = False):
        self.routes = routes
        self.fail_on = fail_on
        self.oversized = oversized
        self.sent: list[dict] = []
        self.closed = False

    def send_text(self, payload: str) -> None:
        self.sent.append(json.loads(payload))

    def recv(self) -> str:
        request = self.sent[-1]
        method = request.get("method")
        if self.fail_on == method:
            raise ConnectionError("boom")
        if self.oversized:
            return json.dumps({
                "jsonrpc": "2.0", "id": request["id"],
                "result": {"text": "x" * 2048},
            })
        result = self.routes.get(method, {
            "error": {"code": -32601, "message": "unknown"},
        })
        return json.dumps({
            "jsonrpc": "2.0", "id": request["id"], "result": result,
        })

    def close(self) -> None:
        self.closed = True


WS_ROUTES = {
    "initialize": {
        "protocolVersion": "2024-11-05",
        "serverInfo": {"name": "fake-ws"},
    },
    "tools/list": {"tools": [{"name": "echo"}]},
    "tools/call": {"content": [{"type": "text", "text": "ok"}]},
}


class WebSocketTransportTests(unittest.TestCase):
    def test_initialize_list_and_call(self):
        session = FakeWsSession(WS_ROUTES)
        client = MCPWebSocketClient("wss://mcp.example/ws", token="t",
                                     transport=session)
        try:
            info = client.initialize()
            tools = client.list_tools()
            result = client.call_tool("echo", {"value": 1})
        finally:
            client.close()
        self.assertEqual(info["serverInfo"]["name"], "fake-ws")
        self.assertEqual(tools, [{"name": "echo"}])
        self.assertEqual(MCPHttpClient.tool_text(result), "ok")
        self.assertTrue(session.closed)

    def test_token_and_headers_reach_the_factory(self):
        captured: dict[str, str] = {}

        def factory(url, headers, timeout, maximum):
            captured.update(headers)
            return FakeWsSession(WS_ROUTES)

        client = MCPWebSocketClient("wss://mcp.example/ws", token="t",
                                    headers={"X-Test": "1"}, transport=factory)
        try:
            client.initialize()
        finally:
            client.close()
        self.assertEqual(captured["Authorization"], "Bearer t")
        self.assertEqual(captured["X-Test"], "1")

    def test_url_must_be_a_ws_scheme(self):
        for url in ("https://mcp.example/rpc", "http://mcp.example/rpc",
                    "ftp://mcp.example/x", ""):
            with self.subTest(url=url), self.assertRaises(ValueError):
                MCPWebSocketClient(url)

    def test_missing_websockets_package_raises_a_clear_error(self):
        client = MCPWebSocketClient("wss://mcp.example/ws")
        with mock.patch.dict(sys.modules, {"websockets": None}):
            with self.assertRaisesRegex(MCPError, "websockets"):
                client.initialize()

    def test_call_failure_invalidates_the_session_without_replay(self):
        session = FakeWsSession({}, fail_on="tools/call")
        client = MCPWebSocketClient("wss://mcp.example/ws", transport=session)
        with self.assertRaises(MCPSessionError):
            client.call_tool("echo", {"value": 1})
        self.assertEqual(len(session.sent), 1)
        with self.assertRaisesRegex(MCPSessionError, "refusing to replay"):
            client.call_tool("echo", {"value": 1})
        self.assertEqual(len(session.sent), 1)

    def test_oversized_response_fails_the_connection(self):
        session = FakeWsSession({}, oversized=True)
        client = MCPWebSocketClient("wss://mcp.example/ws", maximum=1024,
                                    transport=session)
        with self.assertRaisesRegex(MCPWebSocketError, "size limit"):
            client.call_tool("echo")
        self.assertTrue(client.session_invalid)

    def test_constructor_validates_bounds(self):
        for value in (0, 1023, True):
            with self.subTest(maximum=value), self.assertRaises(ValueError):
                MCPWebSocketClient("wss://mcp.example/ws", maximum=value)
        for value in (0, -1, True):
            with self.subTest(timeout=value), self.assertRaises(ValueError):
                MCPWebSocketClient("wss://mcp.example/ws", timeout=value)


# ---------------------------------------------------------------------------
# Legacy HTTP+SSE fakes
# ---------------------------------------------------------------------------


class FakeSseSession:
    """In-memory SSE session: endpoint from a fixed announcement, POSTed replies."""

    def __init__(self, endpoint: str, responses: list[tuple[int, dict, str]]):
        self.endpoint = endpoint
        self.responses = list(responses)
        self.posts: list[dict] = []
        self.closed = False

    def open_endpoint(self, url, headers, timeout) -> str:
        return self.endpoint

    def post(self, endpoint, payload, headers, timeout, maximum):
        self.posts.append(payload)
        return self.responses.pop(0)

    def close(self) -> None:
        self.closed = True


def _jsonrpc(request_id: int, result: dict) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result})


class LegacySseTransportTests(unittest.TestCase):
    def test_endpoint_event_is_parsed_from_the_sse_stream(self):
        body = "event: endpoint\ndata: /messages?session=abc\n\n"
        endpoint = _extract_endpoint(iter_sse_events(body.splitlines()))
        self.assertEqual(endpoint, "/messages?session=abc")

    def test_missing_endpoint_event_raises(self):
        body = "event: message\ndata: {\"jsonrpc\":\"2.0\"}\n\n"
        with self.assertRaisesRegex(MCPSseError, "endpoint"):
            _extract_endpoint(iter_sse_events(body.splitlines()))

    def test_initialize_list_and_call(self):
        responses = [
            (200, {}, _jsonrpc(1, {
                "protocolVersion": "2024-11-05",
                "serverInfo": {"name": "fake-sse"},
            })),
            (202, {}, ""),
            (200, {}, _jsonrpc(2, {"tools": [{"name": "echo"}]})),
            (200, {}, _jsonrpc(3, {
                "content": [{"type": "text", "text": "ok"}],
            })),
        ]
        session = FakeSseSession("https://mcp.example/messages?session=abc", responses)
        client = MCPSseClient("https://mcp.example/sse", token="t", transport=session)
        try:
            info = client.initialize()
            tools = client.list_tools()
            result = client.call_tool("echo", {"value": 1})
        finally:
            client.close()
        self.assertEqual(info["serverInfo"]["name"], "fake-sse")
        self.assertEqual(tools, [{"name": "echo"}])
        self.assertEqual(MCPHttpClient.tool_text(result), "ok")
        self.assertTrue(session.closed)

    def test_url_must_be_http(self):
        with self.assertRaises(ValueError):
            MCPSseClient("wss://mcp.example/ws")

    def test_missing_endpoint_announcement_raises(self):
        session = FakeSseSession("", [])
        client = MCPSseClient("https://mcp.example/sse", transport=session)
        with self.assertRaisesRegex(MCPSseError, "endpoint"):
            client.initialize()

    def test_oversized_response_fails_the_call(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 1,
                           "result": {"text": "界" * 600}}, ensure_ascii=False)
        session = FakeSseSession("https://x/m", [(200, {}, body)])
        client = MCPSseClient("https://x/sse", maximum=1024, transport=session)
        with self.assertRaisesRegex(MCPSseError, "size limit"):
            client.call_tool("echo")

    def test_404_invalidates_the_session_without_replay(self):
        session = FakeSseSession("https://x/m", [(404, {}, "session not found")])
        client = MCPSseClient("https://x/sse", transport=session)
        with self.assertRaises(MCPSessionError):
            client.call_tool("echo")
        with self.assertRaisesRegex(MCPSessionError, "refusing to replay"):
            client.call_tool("echo")
        self.assertEqual(len(session.posts), 1)


# ---------------------------------------------------------------------------
# In-process SDK client
# ---------------------------------------------------------------------------


class _AuthError(Exception):
    def __init__(self) -> None:
        super().__init__("unauthorized")
        self.status = 401


class InProcessSdkTests(unittest.TestCase):
    def _handler(self, call=None) -> dict:
        return {
            "initialize": lambda p: {"serverInfo": {"name": "sdk"}},
            "tools/list": lambda p: {"tools": [{"name": "ping"}]},
            "tools/call": call or (lambda p: {
                "content": [{"type": "text", "text": "pong"}],
            }),
        }

    def test_initialize_list_and_call(self):
        client = MCPInProcessClient(self._handler())
        info = client.initialize()
        tools = client.list_tools()
        result = client.call_tool("ping", {"a": 1})
        self.assertEqual(info["serverInfo"]["name"], "sdk")
        self.assertEqual(tools, [{"name": "ping"}])
        self.assertEqual(MCPHttpClient.tool_text(result), "pong")

    def test_auth_error_is_classified_and_not_replayed(self):
        calls = {"n": 0}

        def failing(params):
            calls["n"] += 1
            raise _AuthError()

        client = MCPInProcessClient(self._handler(call=failing))
        with self.assertRaises(_AuthError):
            client.call_tool("x")
        self.assertEqual(client.connection_state, ConnectionState.NEEDS_AUTH)
        self.assertEqual(calls["n"], 1)

    def test_missing_handler_method_is_rejected(self):
        with self.assertRaises(ValueError):
            MCPInProcessClient({"initialize": lambda p: {}})
        with self.assertRaises(ValueError):
            MCPInProcessClient(None)

    def test_non_dict_result_becomes_an_empty_object(self):
        client = MCPInProcessClient(self._handler(call=lambda p: ["not", "dict"]))
        self.assertEqual(client.call_tool("ping"), {})


# ---------------------------------------------------------------------------
# open_mcp_client selection
# ---------------------------------------------------------------------------


class OpenMcpClientSelectionTests(unittest.TestCase):
    def test_selects_stdio(self):
        client = open_mcp_client({"command": [sys.executable, "-c", "pass"]})
        self.assertIsInstance(client, MCPClient)

    def test_selects_streamable_http(self):
        client = open_mcp_client({"url": "https://mcp.example/rpc", "token": "t"})
        self.assertIsInstance(client, MCPHttpClient)

    def test_selects_websocket_from_url_scheme(self):
        client = open_mcp_client({"url": "wss://mcp.example/ws"})
        self.assertIsInstance(client, MCPWebSocketClient)

    def test_selects_sse_from_transport(self):
        client = open_mcp_client({"transport": "sse", "url": "https://mcp.example/sse"})
        self.assertIsInstance(client, MCPSseClient)

    def test_selects_sse_from_sse_url(self):
        client = open_mcp_client({"sse_url": "https://mcp.example/sse"})
        self.assertIsInstance(client, MCPSseClient)

    def test_selects_sdk_from_transport_and_handler(self):
        handler = self._sdk_handler()
        self.assertIsInstance(
            open_mcp_client({"transport": "sdk", "handler": handler}),
            MCPInProcessClient,
        )
        self.assertIsInstance(
            open_mcp_client({"handler": handler}),
            MCPInProcessClient,
        )

    def test_conflicts_and_invalid_configs_raise_value_error(self):
        cases = [
            {"url": "https://x", "command": ["x"]},
            {"sse_url": "https://x", "handler": self._sdk_handler()},
            {"url": "https://x", "handler": self._sdk_handler()},
            {"command": ["x"], "handler": self._sdk_handler()},
            {"transport": "bogus"},
            {"transport": "ws"},
            {"transport": "sse"},
            {"transport": "sdk"},
            {"transport": "stdio"},
            {"transport": "http", "url": "wss://x"},
            {"transport": "sse", "handler": self._sdk_handler()},
            {"transport": "ws", "command": ["x"]},
            {"command": ["x"], "sse_url": "https://x"},
            {"transport": "stdio", "url": "https://x"},
            {"transport": "sdk", "url": "https://x"},
            {"url": "ftp://x"},
            {},
        ]
        for case in cases:
            with self.subTest(case=case), self.assertRaises(ValueError):
                open_mcp_client(case)

    def test_non_mapping_config_rejected(self):
        with self.assertRaises(TypeError):
            open_mcp_client(["x"])
        with self.assertRaises(TypeError):
            open_mcp_client("https://x")

    @staticmethod
    def _sdk_handler() -> dict:
        return {
            "initialize": lambda p: {},
            "tools/list": lambda p: {"tools": []},
            "tools/call": lambda p: {},
        }


if __name__ == "__main__":
    unittest.main()
