"""Specification tests for MCP qualified naming.

Covers: grammar validation per illegal input, valid names not being
rejected, length caps and bounded errors, NFKC normalization, collision
tracking, ambiguous ``__`` servers, input/output idempotence, and the
legacy route-table shape.
"""
from __future__ import annotations

import random
import unittest
from pathlib import Path

from oi_core.extensions.mcp_lifecycle import ConnectionState
from oi_core.extensions.mcp_naming import (
    MAX_QUALIFIED_NAME_LENGTH,
    MAX_SERVER_NAME_LENGTH,
    MAX_TOOL_NAME_LENGTH,
    QualifiedToolIndex,
    dispatch_tool,
    is_valid_qualified_name,
    normalize_qualified_name,
    parse_qualified,
    qualify_tool,
    routes_for_server,
    sanitize_tool_name,
    validate_server_name,
    validate_tool_name,
)


class _Client:
    def __init__(self, label: str, state: ConnectionState = ConnectionState.CONNECTED):
        self.server_name = label
        self.connection_state = state
        self.calls: list[tuple[str, dict]] = []
        self.qualified_tools = routes_for_server(label, state, ["create_issue"])

    def call_tool(self, name, arguments=None):
        self.calls.append((name, arguments or {}))
        return {"content": [{"type": "text", "text": self.server_name + ":" + name}]}


class ServerNameValidationTests(unittest.TestCase):
    def test_valid_server_names_pass(self):
        for name in ("a", "A1", "server-01", "Tool_Name.v2", "x.y-z_w", "012_abc"):
            with self.subTest(name=name):
                self.assertIsNone(validate_server_name(name))

    def test_empty_server_name_rejected(self):
        self.assertIsNotNone(validate_server_name(""))
        self.assertIsNotNone(validate_server_name(None))

    def test_control_characters_rejected(self):
        reason = validate_server_name("bad\x00name")
        self.assertIsNotNone(reason)
        self.assertIn("control", reason)

    def test_double_underscore_rejected(self):
        reason = validate_server_name("a__b")
        self.assertIsNotNone(reason)
        self.assertIn("__", reason)

    def test_invalid_characters_rejected(self):
        for name in ("a!b", "a b", "a#b", "à_b"):
            with self.subTest(name=name):
                self.assertIsNotNone(validate_server_name(name))

    def test_length_boundary(self):
        self.assertIsNone(validate_server_name("a" * MAX_SERVER_NAME_LENGTH))
        reason = validate_server_name("a" * (MAX_SERVER_NAME_LENGTH + 1))
        self.assertIsNotNone(reason)
        self.assertIn("length", reason)


class ToolNameValidationTests(unittest.TestCase):
    def test_valid_tool_names_pass(self):
        for name in ("create_issue", "a.b-c_d", "Tool123"):
            with self.subTest(name=name):
                self.assertIsNone(validate_tool_name(name))

    def test_empty_after_sanitize_rejected(self):
        for name in ("", "\x00", "!!!", "   "):
            with self.subTest(name=name):
                self.assertIsNotNone(validate_tool_name(name))

    def test_length_boundary(self):
        self.assertIsNone(validate_tool_name("a" * MAX_TOOL_NAME_LENGTH))
        reason = validate_tool_name("a" * (MAX_TOOL_NAME_LENGTH + 1))
        self.assertIsNotNone(reason)
        self.assertIn("length", reason)


class QualifiedNameTests(unittest.TestCase):
    def test_valid_qualified_name_recognized(self):
        self.assertTrue(is_valid_qualified_name("mcp__a__create_issue"))
        self.assertTrue(is_valid_qualified_name("mcp__server-01__Tool_Name.v2"))

    def test_bare_name_and_invalid_names_rejected(self):
        self.assertFalse(is_valid_qualified_name("create_issue"))
        self.assertFalse(is_valid_qualified_name("mcp__a!b__tool"))
        self.assertFalse(is_valid_qualified_name("mcp__a__bad\x00tool"))

    def test_ambiguous_double_separator_is_rejected(self):
        self.assertIsNone(parse_qualified("mcp__a__b__c"))
        self.assertFalse(is_valid_qualified_name("mcp__a__b__c"))
        self.assertIsNone(normalize_qualified_name("mcp__a__b__c"))

    def test_qualified_length_limit(self):
        over = qualify_tool("s" * MAX_SERVER_NAME_LENGTH, "t" * MAX_TOOL_NAME_LENGTH)
        self.assertGreater(len(over), MAX_QUALIFIED_NAME_LENGTH)
        self.assertIsNone(normalize_qualified_name(over))
        self.assertFalse(is_valid_qualified_name(over))


class NormalizationTests(unittest.TestCase):
    def test_nfkc_full_width_folds_to_half_width(self):
        self.assertEqual(sanitize_tool_name("ｃｒｅａｔｅ＿ｉｓｓｕｅ"), "create_issue")
        self.assertEqual(sanitize_tool_name("１２３"), "123")

    def test_normalize_folds_full_width_qualified_name(self):
        self.assertEqual(
            normalize_qualified_name("ｍｃｐ__ａ__ｔｏｏｌ＿ｎａｍｅ"),
            "mcp__a__tool_name")

    def test_sanitize_keeps_dots_dashes_underscores_and_alnum(self):
        self.assertEqual(sanitize_tool_name("a.b-c_d"), "a.b-c_d")

    def test_sanitize_strips_surrounding_dots_dashes_underscores(self):
        self.assertEqual(sanitize_tool_name(".foo-"), "foo")
        self.assertEqual(sanitize_tool_name("-bar_"), "bar")

    def test_normalize_bare_name_round_trips(self):
        self.assertEqual(normalize_qualified_name("get_me"), "get_me")
        self.assertIsNone(normalize_qualified_name(""))
        self.assertIsNone(normalize_qualified_name(None))

    def test_normalize_rejects_control_characters(self):
        self.assertIsNone(normalize_qualified_name("mcp__a__bad\x00tool"))


class CollisionTrackingTests(unittest.TestCase):
    def test_collision_keeps_first_and_records_second(self):
        index = QualifiedToolIndex()
        index.replace_server("svc", ConnectionState.CONNECTED,
                            ["create issue", "createissue", "ok_tool"])
        self.assertEqual(
            index.routes["mcp__svc__createissue"], ("svc", "createissue"))
        self.assertIn("mcp__svc__ok_tool", index.routes)
        self.assertEqual(index.collisions,
                         [("svc", "create issue", "createissue")])

    def test_second_collision_pair_is_recorded(self):
        index = QualifiedToolIndex()
        index.replace_server("svc", ConnectionState.CONNECTED, ["x y", "xy"])
        self.assertEqual(index.routes["mcp__svc__xy"], ("svc", "xy"))
        self.assertEqual(index.collisions, [("svc", "x y", "xy")])

    def test_non_connected_and_empty_server_add_no_routes(self):
        for state in (ConnectionState.DISABLED, ConnectionState.FAILED,
                      ConnectionState.PENDING, ConnectionState.NEEDS_AUTH):
            index = QualifiedToolIndex()
            index.replace_server("svc", state, ["create issue", "createissue"])
            self.assertEqual(index.routes, {})
            self.assertEqual(index.collisions, [])
        index = QualifiedToolIndex()
        index.replace_server("", ConnectionState.CONNECTED, ["create issue", "createissue"])
        self.assertEqual(index.routes, {})

    def test_legacy_route_table_shape_kept(self):
        self.assertEqual(
            routes_for_server("a", ConnectionState.CONNECTED, ["create_issue"]),
            {"mcp__a__create_issue": ("a", "create_issue")})


class DispatchValidationTests(unittest.TestCase):
    def test_unknown_server_error_is_bounded(self):
        servers = {"a": _Client("a"), "b": _Client("b")}
        result = dispatch_tool("mcp__nope__create_issue", {}, servers=servers)
        self.assertIsInstance(result, str)
        self.assertIn("unknown MCP server", result)
        self.assertLessEqual(len(result), 300)

    def test_unknown_tool_error_is_bounded(self):
        servers = {"a": _Client("a")}
        result = dispatch_tool("mcp__a__missing", {}, servers=servers)
        self.assertIsInstance(result, str)
        self.assertIn("unknown MCP tool", result)
        self.assertLessEqual(len(result), 300)

    def test_disconnected_server_error_is_bounded(self):
        servers = {"a": _Client("a", ConnectionState.DISABLED)}
        result = dispatch_tool("mcp__a__create_issue", {}, servers=servers)
        self.assertIsInstance(result, str)
        self.assertIn("is not connected", result)
        self.assertLessEqual(len(result), 300)

    def test_invalid_qualified_name_returns_bounded_error(self):
        servers = {"a": _Client("a")}
        for name in ("mcp__a!b__tool", "mcp__a__b__c", "mcp__a__bad\x00tool"):
            with self.subTest(name=name):
                result = dispatch_tool(name, {}, servers=servers)
                self.assertIsInstance(result, str)
                self.assertLessEqual(len(result), 300)

    def test_oversized_raw_name_error_is_bounded(self):
        servers = {"a": _Client("a"), "b": _Client("b")}
        result = dispatch_tool("x" * 1000, {}, servers=servers)
        self.assertIsInstance(result, str)
        self.assertIn("unknown MCP tool", result)
        self.assertLessEqual(len(result), 300)

    def test_unknown_path_never_raises_uncontrolled_exception(self):
        servers = {"a": _Client("a")}
        for name in ("mcp__", "mcp__a__", "mcp____tool",
                      "mcp__a__" + "z" * 5000):
            with self.subTest(name=name):
                result = dispatch_tool(name, {}, servers=servers)
                self.assertIsInstance(result, str)
                self.assertLessEqual(len(result), 300)

    def test_single_server_raw_name_path_kept(self):
        client = _Client("a")
        result = dispatch_tool("create_issue", {"title": "x"}, client=client)
        self.assertEqual(client.calls, [("create_issue", {"title": "x"})])
        self.assertIn("a:create_issue", result["content"][0]["text"])


class IdempotenceTests(unittest.TestCase):
    _ALPHABET = ("abcXYZ09._- 　\x00\x01!@#$%^&*()[]{};:'\",<>/\\àáâãä")

    def test_sanitize_is_idempotent(self):
        rng = random.Random(20261222)
        for _ in range(200):
            sample = "".join(rng.choice(self._ALPHABET) for _ in range(20))
            once = sanitize_tool_name(sample)
            self.assertEqual(sanitize_tool_name(once), once)

    def test_sanitize_output_is_clean(self):
        rng = random.Random(20261222)
        for _ in range(200):
            sample = "".join(rng.choice(self._ALPHABET) for _ in range(20))
            clean = sanitize_tool_name(sample)
            self.assertTrue(
                all(char.isalnum() or char in "._-" for char in clean))
            self.assertEqual(clean, clean.strip("._-"))

    def test_normalize_is_idempotent_when_valid(self):
        rng = random.Random(20261222)
        for _ in range(200):
            sample = "".join(rng.choice(self._ALPHABET) for _ in range(20))
            once = normalize_qualified_name(sample)
            if once is not None:
                self.assertEqual(normalize_qualified_name(once), once)


class SourceGuardTests(unittest.TestCase):
    def test_no_platform_specific_or_shell_specific_calls(self):
        text = Path("harness/src/oi_core/extensions/mcp_naming.py").read_text(encoding="utf-8")
        lowered = text.lower()
        self.assertNotIn("ctypes", lowered)
        self.assertNotIn("win32", lowered)
        self.assertNotIn("shell=true", lowered)


if __name__ == "__main__":
    unittest.main()
