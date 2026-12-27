"""MCP protocol-layer tests for negotiated declarations and server messages.

These tests deliberately cover the pre-task protocol surface only.  OAuth,
tasks, and UI integration remain outside this minimal client layer.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from oi_core.extensions.mcp_client import MCPClient
from oi_core.extensions.mcp_http import MCPHttpClient
from oi_core.extensions.mcp_sdk import MCPInProcessClient
from oi_core.extensions.mcp_sse import MCPSseClient
from oi_core.extensions.mcp_ws import MCPWebSocketClient


def _reply(request_id: int, result: dict) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result})


class RecordingHttp:
    def __init__(self, *, include_server_messages: bool = False):
        self.calls: list[dict] = []
        self.include_server_messages = include_server_messages

    def __call__(self, url, payload, headers, timeout, maximum):
        self.calls.append({"payload": payload, "headers": dict(headers)})
        method = payload.get("method")
        request_id = payload.get("id")
        if method == "initialize":
            return 200, {"Mcp-Session-Id": "session-1"}, _reply(
                request_id,
                {"protocolVersion": "2025-11-25", "serverInfo": {"name": "http"}},
            )
        if method == "notifications/initialized":
            return 202, {}, ""
        if method == "tools/list":
            return 200, {}, _reply(request_id, {"tools": [{"name": "echo"}]})
        if method == "ping":
            body = _reply(request_id, {"pong": True})
            if self.include_server_messages:
                body = (
                    "event: message\ndata: "
                    '{"jsonrpc":"2.0","method":"notifications/tools/list_changed"}\n\n'
                    "event: message\ndata: "
                    '{"jsonrpc":"2.0","id":99,"method":"server/prompt",'
                    '"params":{"value":1}}\n\n'
                    f"event: message\ndata: {body}\n\n"
                )
            return 200, {}, body
        return 202, {}, ""


class RecordingSse:
    def __init__(self):
        self.posts: list[dict] = []
        self.closed = False

    def open_endpoint(self, url, headers, timeout):
        return "https://mcp.example/messages"

    def post(self, endpoint, payload, headers, timeout, maximum):
        self.posts.append({"payload": payload, "headers": dict(headers)})
        method = payload.get("method")
        request_id = payload.get("id")
        if method == "initialize":
            return 200, {}, _reply(request_id, {"protocolVersion": "2025-11-25"})
        if method == "notifications/initialized":
            return 202, {}, ""
        if method == "ping":
            return 200, {}, _reply(request_id, {"pong": True})
        return 202, {}, ""

    def close(self):
        self.closed = True


class RecordingWs:
    def __init__(self):
        self.sent: list[dict] = []
        self.inbox: list[str] = []

    def send_text(self, payload: str):
        message = json.loads(payload)
        self.sent.append(message)
        if message.get("method") == "initialize":
            self.inbox.append(_reply(message["id"], {"protocolVersion": "2025-11-25"}))
        elif message.get("method") == "ping":
            self.inbox.append(_reply(message["id"], {"pong": True}))

    def recv(self):
        return self.inbox.pop(0)

    def close(self):
        pass


class MCPProtocolMethodTests(unittest.TestCase):
    def _sdk(self, calls: list[tuple[str, dict]]):
        def route(name, result=None):
            def handler(params):
                calls.append((name, params))
                return result if result is not None else {"ok": True}
            return handler

        return MCPInProcessClient(
            {
                "initialize": route("initialize", {"protocolVersion": "2025-11-25"}),
                "tools/list": route("tools/list", {"tools": [{"name": "echo"}]}),
                "tools/call": route("tools/call"),
                "resources/list": route("resources/list", {"resources": [{"uri": "file:a"}]}),
                "resources/read": route("resources/read", {"contents": []}),
                "resources/subscribe": route("resources/subscribe"),
                "resources/unsubscribe": route("resources/unsubscribe"),
                "prompts/list": route("prompts/list", {"prompts": [{"name": "p"}]}),
                "prompts/get": route("prompts/get", {"messages": []}),
                "completion/complete": route("completion/complete", {"completion": {"values": []}}),
                "ping": route("ping", {"pong": True}),
                "notifications/cancelled": route("notifications/cancelled"),
            },
            client_capabilities={"roots": {"listChanged": True}},
            client_info={"name": "test-client", "version": "9"},
            protocol_version="2025-11-25",
        )

    def test_initialize_declarations_and_unified_methods(self):
        calls: list[tuple[str, dict]] = []
        client = self._sdk(calls)
        client.initialize()
        self.assertEqual(calls[0], ("initialize", {
            "protocolVersion": "2025-11-25",
            "capabilities": {"roots": {"listChanged": True}},
            "clientInfo": {"name": "test-client", "version": "9"},
        }))
        self.assertEqual(client.list_resources(), [{"uri": "file:a"}])
        self.assertEqual(client.read_resource("file:a"), {"contents": []})
        self.assertEqual(client.subscribe_resource("file:a"), {"ok": True})
        self.assertEqual(client.unsubscribe_resource("file:a"), {"ok": True})
        self.assertEqual(client.list_prompts(), [{"name": "p"}])
        self.assertEqual(client.get_prompt("p", {"x": "y"}), {"messages": []})
        self.assertEqual(client.complete({"type": "ref/prompt", "name": "p"},
                                         {"name": "x", "value": "y"}),
                         {"completion": {"values": []}})
        self.assertEqual(client.ping(), {"pong": True})
        client.cancel(41, "stop")
        client.call_tool("echo", {"x": 1})
        self.assertEqual(sum(name == "tools/call" for name, _ in calls), 1)
        self.assertIn(("notifications/cancelled", {"requestId": 41, "reason": "stop"}), calls)

    def test_list_changed_notifications_are_forwarded_and_server_request_is_not_dropped(self):
        events: list[tuple[str, dict]] = []
        requests: list[tuple[str, dict]] = []
        transport = RecordingHttp(include_server_messages=True)

        def request_handler(method, params):
            requests.append((method, params))
            return {"handled": True}

        client = MCPHttpClient(
            "https://mcp.example/rpc", transport=transport,
            notification_handler=lambda method, params: events.append((method, params)),
            request_handler=request_handler,
        )
        client.initialize()
        self.assertEqual(client.ping(), {"pong": True})
        self.assertEqual(events, [("notifications/tools/list_changed", {})])
        self.assertEqual(requests, [("server/prompt", {"value": 1})])
        response = [call["payload"] for call in transport.calls
                    if call["payload"].get("id") == 99]
        self.assertEqual(response[0]["result"], {"handled": True})


class MCPTransportProtocolTests(unittest.TestCase):
    def test_http_202_notification_and_negotiated_protocol_header(self):
        transport = RecordingHttp()
        client = MCPHttpClient("https://mcp.example/rpc", transport=transport)
        client.initialize()
        client.notify("notifications/progress", {"progress": 1})
        self.assertEqual(transport.calls[-1]["headers"]["MCP-Protocol-Version"],
                         "2025-11-25")

    def test_sse_and_websocket_retain_protocol_version(self):
        sse_session = RecordingSse()
        sse = MCPSseClient("https://mcp.example/sse", transport=sse_session)
        sse.initialize()
        sse.ping()
        self.assertEqual(sse_session.posts[-1]["headers"]["MCP-Protocol-Version"],
                         "2025-11-25")

        ws_session = RecordingWs()
        ws = MCPWebSocketClient("wss://mcp.example/ws", transport=ws_session)
        ws.initialize()
        self.assertEqual(ws._request_headers()["MCP-Protocol-Version"], "2025-11-25")

    def test_all_constructors_accept_protocol_hooks(self):
        callback = lambda *args: None
        kwargs = {
            "client_capabilities": {"sampling": {}},
            "client_info": {"name": "x", "version": "1"},
            "protocol_version": "2025-11-25",
            "notification_handler": callback,
            "request_handler": callback,
        }
        clients = [
            MCPClient([sys.executable, "-c", "pass"], **kwargs),
            MCPInProcessClient({
                "initialize": lambda p: {}, "tools/list": lambda p: {},
                "tools/call": lambda p: {},
            }, **kwargs),
            MCPHttpClient("https://mcp.example/rpc", **kwargs),
            MCPSseClient("https://mcp.example/sse", **kwargs),
            MCPWebSocketClient("wss://mcp.example/ws", **kwargs),
        ]
        self.assertEqual([client.protocol_version for client in clients],
                         ["2025-11-25"] * 5)


if __name__ == "__main__":
    unittest.main()
