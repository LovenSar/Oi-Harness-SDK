"""Qualified MCP names and Connected-only routing."""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from agent_runtime.extensions.mcp_lifecycle import ConnectionState
from agent_runtime.extensions.mcp_naming import (
    dispatch_tool,
    parse_qualified,
    project_tool_list,
    qualify_tool,
    routes_for_server,
    sanitize_tool_name,
)
from agent_runtime.domains.ctf_tools.browser import mcp_invoke
from agent_runtime.domains.ctf_tools.registry import mcp_route_table


class _Client:
    def __init__(self, label: str, state: ConnectionState | None = ConnectionState.CONNECTED):
        self.server_name = label
        self.connection_state = state
        self.calls: list[tuple[str, dict]] = []
        self.qualified_tools = routes_for_server(
            label, state, ["create_issue"])

    def call_tool(self, name, arguments=None):
        self.calls.append((name, arguments or {}))
        return {"content": [{"type": "text", "text": self.server_name + ":" + name}]}

    def list_tools(self):
        return [{"name": "create_issue"}, {"name": "bad\x00name"}]


class NamingTests(unittest.TestCase):
    def test_two_servers_qualify_and_parse(self):
        left = qualify_tool("a", "create_issue")
        right = qualify_tool("b", "create_issue")
        self.assertEqual(left, "mcp__a__create_issue")
        self.assertEqual(right, "mcp__b__create_issue")
        self.assertEqual(parse_qualified(left), ("a", "create_issue"))
        self.assertEqual(parse_qualified(right), ("b", "create_issue"))
        self.assertIsNone(parse_qualified("create_issue"))

    def test_qualified_call_routes_and_unknown_is_bounded(self):
        left = _Client("a")
        right = _Client("b")
        servers = {"a": left, "b": right}
        routed = dispatch_tool("mcp__b__create_issue", {"title": "x"}, servers=servers)
        self.assertEqual(right.calls, [("create_issue", {"title": "x"})])
        self.assertEqual(left.calls, [])
        self.assertIn("b:create_issue", routed["content"][0]["text"])
        missing = dispatch_tool("mcp__nope__create_issue", {}, servers=servers)
        self.assertIsInstance(missing, str)
        self.assertIn("unknown MCP server", missing)
        unknown = dispatch_tool("mcp__a__missing", {}, servers=servers)
        self.assertIsInstance(unknown, str)
        self.assertIn("unknown MCP tool", unknown)

    def test_raw_name_still_calls_the_single_server(self):
        class Raw:
            def __init__(self):
                self.calls = []

            def call_tool(self, name, arguments=None):
                self.calls.append(name)
                return {"content": [{"type": "text", "text": "hello " + name}]}

            def list_tools(self):
                return [{"name": "get_me", "description": "me"}]

            @staticmethod
            def tool_text(result):
                return result["content"][0]["text"]

        raw = Raw()
        text, client = mcp_invoke(
            "get_me", {}, task={"platform_url": "https://example.invalid"},
            environ={"CTFY_TOKEN": "t", "CTFY_PLATFORM_URL": "https://example.invalid"},
            client=raw)
        self.assertEqual(text, "hello get_me")
        self.assertIs(client, raw)
        listed, _ = mcp_invoke(
            "", None, task={"platform_url": "https://example.invalid"},
            environ={"CTFY_TOKEN": "t", "CTFY_PLATFORM_URL": "https://example.invalid"},
            client=raw, action="list")
        self.assertEqual(json.loads(listed)[0]["name"], "get_me")

    def test_disconnected_servers_are_omitted(self):
        tools = ["create_issue"]
        for state in (ConnectionState.DISABLED, ConnectionState.FAILED,
                      ConnectionState.PENDING, ConnectionState.NEEDS_AUTH):
            self.assertEqual(mcp_route_table("a", state, tools), {})
            self.assertEqual(project_tool_list(
                [{"name": "create_issue"}], server="a", state=state), [])
        connected = mcp_route_table("a", ConnectionState.CONNECTED, ["create\x00issue"])
        self.assertEqual(connected, {"mcp__a__createissue": ("a", "createissue")})
        self.assertEqual(sanitize_tool_name("create\x00issue"), "createissue")

    def test_sources_pair_qualify_and_parse(self):
        text = Path("oi_core/extensions/mcp_naming.py").read_text(encoding="utf-8")
        self.assertIn("def qualify_tool", text)
        self.assertIn("def parse_qualified", text)
        self.assertIn("sanitize_tool_name", text)
        lowered = text.lower()
        self.assertNotIn("ctypes", lowered)
        self.assertNotIn("win32", lowered)
        self.assertNotIn("shell=true", lowered)


if __name__ == "__main__":
    unittest.main()
