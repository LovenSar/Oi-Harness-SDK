"""Behavior locks for validate_tool_call after its rule-table refactor.

Each rule has at least one accepting and one rejecting case.  The order tests
pin the short-circuit sequence, because swapping two rules changes which error
a malformed call reports and, for the list normalizers, whether later rules
see a normalized argument.
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from adapters.model.openai_chat import tool_schemas
from oi_core.tools import TOOL_SPECS, validate_tool_call


class DispatchRuleTests(unittest.TestCase):
    def test_non_object_calls_are_rejected_first(self):
        for call in (None, 5, "bash", [], (), frozenset()):
            with self.subTest(call=call):
                self.assertEqual(
                    validate_tool_call(call),
                    "Error: tool call must be an object")

    def test_tool_must_be_text(self):
        for call in ({}, {"tool": None}, {"tool": 5}, {"tool": ["bash"]},
                     {"tool": {"name": "bash"}}):
            with self.subTest(call=call):
                self.assertEqual(validate_tool_call(call),
                                 "Error: tool must be text")

    def test_unknown_tool(self):
        self.assertEqual(validate_tool_call({"tool": "nope"}),
                         "Error: unknown tool 'nope'")
        self.assertEqual(validate_tool_call({"tool": ""}),
                         "Error: unknown tool ''")
        self.assertIsNone(validate_tool_call({"tool": "oob"}))

    def test_unexpected_arguments_are_sorted_and_reported(self):
        self.assertEqual(
            validate_tool_call({"tool": "read_file", "path": "a",
                                "command": "id"}),
            "Error: unexpected argument(s) for read_file: command")
        self.assertEqual(
            validate_tool_call({"tool": "bash", "command": "id",
                                "zzz": 1, "aaa": 2}),
            "Error: unexpected argument(s) for bash: aaa, zzz")
        self.assertIsNone(
            validate_tool_call({"tool": "bash", "command": "id",
                                "label": "recon"}))


class RequiredFieldRuleTests(unittest.TestCase):
    def test_missing_or_non_text_required_field(self):
        self.assertEqual(validate_tool_call({"tool": "bash"}),
                         "Error: command must be text")
        self.assertEqual(validate_tool_call({"tool": "bash", "command": 5}),
                         "Error: command must be text")
        self.assertEqual(validate_tool_call({"tool": "send_message"}),
                         "Error: to must be text")
        self.assertEqual(
            validate_tool_call({"tool": "send_message", "to": "router"}),
            "Error: text must be text")
        self.assertIsNone(
            validate_tool_call({"tool": "send_message", "to": "router",
                                "text": "hi"}))

    def test_missing_expected_sha256_has_a_dedicated_message(self):
        self.assertEqual(
            validate_tool_call({"tool": "write_file", "path": "a",
                                "content": "new"}),
            "Error: expected_sha256 is required; use 'missing' for a new "
            "file or the SHA-256 from the read_file version marker")
        self.assertEqual(
            validate_tool_call({"tool": "write_file", "path": "a",
                                "content": "new", "expected_sha256": None}),
            "Error: expected_sha256 is required; use 'missing' for a new "
            "file or the SHA-256 from the read_file version marker")
        self.assertIsNone(
            validate_tool_call({"tool": "write_file", "path": "a",
                                "content": "new",
                                "expected_sha256": "missing"}))

    def test_bash_batch_commands_are_normalized_or_rejected(self):
        self.assertEqual(
            validate_tool_call({"tool": "bash_batch", "commands": []}),
            "Error: bash_batch needs a non-empty commands list")
        self.assertEqual(
            validate_tool_call({"tool": "bash_batch", "commands": ""}),
            "Error: bash_batch needs a non-empty commands list")
        self.assertEqual(
            validate_tool_call({"tool": "bash_batch", "commands": "   "}),
            "Error: bash_batch needs a non-empty commands list")
        self.assertEqual(
            validate_tool_call({"tool": "bash_batch", "commands": 5}),
            "Error: bash_batch needs a non-empty commands list")
        call = {"tool": "bash_batch",
                "commands": json.dumps([{"command": "id", "label": "one"}])}
        self.assertIsNone(validate_tool_call(call))
        self.assertEqual(call["commands"], [{"command": "id", "label": "one"}])

    def test_read_files_paths_are_normalized_or_rejected(self):
        self.assertEqual(
            validate_tool_call({"tool": "read_files", "paths": []}),
            "Error: read_files needs a non-empty paths list")
        self.assertEqual(
            validate_tool_call({"tool": "read_files", "paths": 5}),
            "Error: read_files needs a non-empty paths list")
        self.assertEqual(
            validate_tool_call({"tool": "read_files", "paths": {"path": "a"}}),
            "Error: read_files needs a non-empty paths list")
        call = {"tool": "read_files", "paths": json.dumps(["a.txt"])}
        self.assertIsNone(validate_tool_call(call))
        self.assertEqual(call["paths"], ["a.txt"])


class WriteFileShaRuleTests(unittest.TestCase):
    def test_accepted_sha_values(self):
        for sha in ("missing", "0" * 64, "0123456789abcdef" * 4):
            with self.subTest(sha=sha):
                self.assertIsNone(validate_tool_call({
                    "tool": "write_file", "path": "a", "content": "b",
                    "expected_sha256": sha}))

    def test_rejected_sha_values(self):
        message = ("Error: expected_sha256 must be 'missing' "
                   "or a lowercase SHA-256")
        for sha in ("MISSING", "", "0" * 63, "0" * 65, "A" * 64,
                    "g" * 64, "not-a-version"):
            with self.subTest(sha=sha):
                self.assertEqual(validate_tool_call({
                    "tool": "write_file", "path": "a", "content": "b",
                    "expected_sha256": sha}), message)

    def test_non_text_sha_is_rejected_by_the_required_rule(self):
        self.assertEqual(validate_tool_call({
            "tool": "write_file", "path": "a", "content": "b",
            "expected_sha256": 5}), "Error: expected_sha256 must be text")


class BashTimeoutRuleTests(unittest.TestCase):
    def test_accepted_timeouts(self):
        for timeout in (1, 60, 300, 600, 1.5):
            with self.subTest(timeout=timeout):
                self.assertIsNone(validate_tool_call({
                    "tool": "bash", "command": "id", "timeout": timeout}))
        self.assertIsNone(validate_tool_call({"tool": "bash", "command": "id"}))

    def test_rejected_timeouts(self):
        message = "Error: timeout must be a finite number from 1 to 600"
        for timeout in (0, 601, -1, True, None, "60", float("nan"),
                        float("inf")):
            with self.subTest(timeout=timeout):
                self.assertEqual(validate_tool_call({
                    "tool": "bash", "command": "id", "timeout": timeout}),
                    message)


class BashBatchRuleTests(unittest.TestCase):
    def test_accepted_batches(self):
        self.assertIsNone(validate_tool_call({
            "tool": "bash_batch", "commands": ["id"] * 8}))
        self.assertIsNone(validate_tool_call({
            "tool": "bash_batch",
            "commands": [{"command": "id", "timeout": 1, "label": "x"}],
            "max_parallel": 1}))
        self.assertIsNone(validate_tool_call({
            "tool": "bash_batch", "commands": [{"command": "id"}],
            "max_parallel": 8}))

    def test_command_count_limit(self):
        self.assertEqual(
            validate_tool_call({"tool": "bash_batch",
                                "commands": ["id"] * 9}),
            "Error: bash_batch accepts at most 8 commands")

    def test_command_items(self):
        self.assertEqual(
            validate_tool_call({"tool": "bash_batch", "commands": [""]}),
            "Error: commands[0] must not be empty")
        self.assertEqual(
            validate_tool_call({"tool": "bash_batch", "commands": ["   "]}),
            "Error: commands[0] must not be empty")
        self.assertEqual(
            validate_tool_call({"tool": "bash_batch", "commands": [5]}),
            "Error: commands[0] must be text or an object")
        self.assertEqual(
            validate_tool_call({"tool": "bash_batch", "commands": [None]}),
            "Error: commands[0] must be text or an object")
        self.assertEqual(
            validate_tool_call({"tool": "bash_batch", "commands": [{}]}),
            "Error: commands[0].command must be text")
        self.assertEqual(
            validate_tool_call({"tool": "bash_batch",
                                "commands": [{"command": ""}]}),
            "Error: commands[0].command must be text")
        self.assertEqual(
            validate_tool_call({"tool": "bash_batch",
                                "commands": [{"command": 5}]}),
            "Error: commands[0].command must be text")
        self.assertEqual(
            validate_tool_call({"tool": "bash_batch",
                                "commands": ["id", {"command": ""}]}),
            "Error: commands[1].command must be text")

    def test_item_timeouts(self):
        message = "Error: commands[0].timeout must be 1-600 seconds"
        for timeout in (0, 601, True, "5"):
            with self.subTest(timeout=timeout):
                self.assertEqual(validate_tool_call({
                    "tool": "bash_batch",
                    "commands": [{"command": "id", "timeout": timeout}]}),
                    message)
        self.assertEqual(validate_tool_call({
            "tool": "bash_batch", "commands": [{"command": "id"}],
            "timeout": 0}), message)

    def test_max_parallel(self):
        message = "Error: max_parallel must be an integer from 1 to 8"
        for parallel in (0, 9, True, "4"):
            with self.subTest(parallel=parallel):
                self.assertEqual(validate_tool_call({
                    "tool": "bash_batch", "commands": ["id"],
                    "max_parallel": parallel}), message)

    def test_batch_schema_carries_no_limits_while_runtime_keeps_them(self):
        schemas = {item["function"]["name"]: item["function"]["parameters"]
                   for item in tool_schemas({
                       "bash_batch": TOOL_SPECS["bash_batch"],
                       "read_files": TOOL_SPECS["read_files"],
                   })}
        from oi_core.tools import model_schema_limit_keys

        batch = schemas["bash_batch"]
        assert model_schema_limit_keys(batch) == set()
        assert model_schema_limit_keys(schemas["read_files"]) == set()
        assert batch["properties"]["max_parallel"]["type"] == "integer"
        assert batch["properties"]["commands"]["type"] == "array"
        item_shapes = batch["properties"]["commands"]["items"]["anyOf"]
        assert {item.get("type") for item in item_shapes} == {"string", None}
        text_shape = next(item for item in item_shapes if item.get("type") == "string")
        assert text_shape["type"] == "string"
        command_object = batch["$defs"]["_BatchCommand"]
        assert command_object["required"] == ["command"]
        assert command_object["properties"]["command"]["type"] == "string"
        timeout_shapes = command_object["properties"]["timeout"]["anyOf"]
        assert {item["type"] for item in timeout_shapes} == {"integer", "number"}

        paths = schemas["read_files"]["properties"]["paths"]
        assert paths["type"] == "array"
        path_shapes = paths["items"]["anyOf"]
        assert {item.get("type") for item in path_shapes} == {"string", None}
        assert next(item for item in path_shapes
                   if item.get("type") == "string")["type"] == "string"
        self.assertIsNotNone(validate_tool_call({
            "tool": "bash_batch", "commands": ["   "], "max_parallel": 4}))
        self.assertIsNotNone(validate_tool_call({"tool": "read_files", "paths": ["\t"]}))
        self.assertIsNotNone(validate_tool_call({
            "tool": "bash_batch", "commands": ["id"], "timeout": 601}))
        self.assertIsNotNone(validate_tool_call({
            "tool": "read_files", "paths": ["a.py"], "max_chars": 100001}))

    def test_batch_compatibility_forms_are_normalized_before_validation(self):
        commands = (
            ("id", ["id"]),
            (json.dumps([{"command": "id", "timeout": 1.5}]),
             [{"command": "id", "timeout": 1.5}]),
            ({"command": "id", "label": "legacy"},
             [{"command": "id", "label": "legacy"}]),
            (["id", {"command": "pwd", "timeout": 2}],
             ["id", {"command": "pwd", "timeout": 2}]),
        )
        for raw, expected in commands:
            with self.subTest(raw=raw):
                call = {"tool": "bash_batch", "commands": raw, "max_parallel": 4}
                self.assertIsNone(validate_tool_call(call))
                self.assertEqual(call["commands"], expected)

        paths = (
            ("src/a.py", ["src/a.py"]),
            (json.dumps(["src/a.py", {"path": "src/b.py"}]),
             ["src/a.py", {"path": "src/b.py"}]),
            ([{"path": "src/a.py"}], [{"path": "src/a.py"}]),
        )
        for raw, expected in paths:
            with self.subTest(raw=raw):
                call = {"tool": "read_files", "paths": raw}
                self.assertIsNone(validate_tool_call(call))
                self.assertEqual(call["paths"], expected)

    def test_normalized_commands_survive_a_later_failure(self):
        call = {"tool": "bash_batch", "commands": ["id"], "max_parallel": 0}
        self.assertEqual(validate_tool_call(call),
                         "Error: max_parallel must be an integer from 1 to 8")
        self.assertEqual(call["commands"], ["id"])


class ReadFilesRuleTests(unittest.TestCase):
    def test_accepted_batches(self):
        self.assertIsNone(validate_tool_call({
            "tool": "read_files", "paths": ["a"] * 20}))
        self.assertIsNone(validate_tool_call({
            "tool": "read_files", "paths": [{"path": "a"}],
            "max_chars": 1}))
        self.assertIsNone(validate_tool_call({
            "tool": "read_files", "paths": ["a"], "max_chars": 100000}))
        self.assertIsNone(validate_tool_call({
            "tool": "read_files", "paths": ["a"]}))

    def test_path_count_limit(self):
        self.assertEqual(
            validate_tool_call({"tool": "read_files",
                                "paths": ["a"] * 21}),
            "Error: read_files accepts at most 20 paths")

    def test_path_items(self):
        message = "Error: paths[0] must be text"
        for item in ("", " ", 5, None, {}, {"path": 5}, {"path": ""},
                     {"path": " "}, {"other": "a"}):
            with self.subTest(item=item):
                self.assertEqual(validate_tool_call({
                    "tool": "read_files", "paths": [item]}), message)
        self.assertEqual(
            validate_tool_call({"tool": "read_files",
                                "paths": ["a", 5]}),
            "Error: paths[1] must be text")

    def test_max_chars(self):
        message = "Error: max_chars must be an integer from 1 to 100000"
        for max_chars in (0, 100001, True, "5"):
            with self.subTest(max_chars=max_chars):
                self.assertEqual(validate_tool_call({
                    "tool": "read_files", "paths": ["a"],
                    "max_chars": max_chars}), message)

    def test_normalized_paths_survive_a_later_failure(self):
        call = {"tool": "read_files", "paths": ["a"], "max_chars": 0}
        self.assertEqual(validate_tool_call(call),
                         "Error: max_chars must be an integer from 1 to 100000")
        self.assertEqual(call["paths"], ["a"])


class BrowserRuleTests(unittest.TestCase):
    def test_accepted_actions_and_fields(self):
        self.assertIsNone(validate_tool_call({
            "tool": "browser", "action": "text"}))
        self.assertIsNone(validate_tool_call({
            "tool": "browser", "action": "navigate", "url": "http://x"}))
        self.assertIsNone(validate_tool_call({
            "tool": "browser", "action": "click", "selector": ".a"}))
        self.assertIsNone(validate_tool_call({
            "tool": "browser", "action": "fill", "selector": ".a",
            "value": "v"}))
        self.assertIsNone(validate_tool_call({
            "tool": "browser", "action": "eval", "script": "1"}))
        self.assertIsNone(validate_tool_call({
            "tool": "browser", "url": "http://x"}))

    def test_unknown_or_non_text_action(self):
        for action in ("wat", "", 5, None):
            with self.subTest(action=action):
                self.assertEqual(validate_tool_call({
                    "tool": "browser", "action": action, "url": 5}),
                    "Error: unknown browser action")

    def test_action_fields(self):
        self.assertEqual(validate_tool_call({"tool": "browser"}),
                         "Error: url must be text")
        self.assertEqual(validate_tool_call({
            "tool": "browser", "action": "click"}),
            "Error: selector must be text")
        self.assertEqual(validate_tool_call({
            "tool": "browser", "action": "fill", "selector": ".a"}),
            "Error: value must be text")
        self.assertEqual(validate_tool_call({
            "tool": "browser", "action": "eval"}),
            "Error: script must be text")

    def test_schema_describes_action_enum_while_runtime_requires_fields(self):
        from jsonschema import Draft202012Validator
        from oi_core.tools import tool_input_json_schema

        validator = Draft202012Validator(
            tool_input_json_schema(TOOL_SPECS["browser"]))
        accepted = (
            {"url": "http://x"},
            {"action": "navigate", "url": "http://x"},
            {"action": "text"},
            {"action": "click", "selector": ".a"},
            {"action": "fill", "selector": ".a", "value": "v"},
            {"action": "eval", "script": "1"},
            {"action": "text", "url": 5},
        )
        runtime_rejected = (
            {},
            {"action": "click"},
            {"action": "fill", "selector": ".a"},
            {"action": "eval"},
        )
        for arguments in accepted:
            with self.subTest(arguments=arguments):
                self.assertTrue(validator.is_valid(arguments))
                self.assertIsNone(validate_tool_call({"tool": "browser", **arguments}))
        for arguments in runtime_rejected:
            with self.subTest(arguments=arguments):
                # 模型侧 schema 不再写条件必填；缺字段由运行时契约拦下。
                self.assertTrue(validator.is_valid(arguments))
                self.assertIsNotNone(validate_tool_call({"tool": "browser", **arguments}))
        # 取值集合仍写进 schema，运行时同样拒绝未知动作。
        self.assertFalse(validator.is_valid({"action": "unknown"}))
        self.assertIsNotNone(validate_tool_call({"tool": "browser", "action": "unknown"}))


class ReadFileMaxCharsCompatibilityTests(unittest.TestCase):
    def test_none_and_zero_remain_runtime_compatible(self):
        from jsonschema import Draft202012Validator
        from oi_core.tools import tool_input_json_schema

        read_file_schema = Draft202012Validator(
            tool_input_json_schema(TOOL_SPECS["read_file"]))
        for max_chars in (None, 0):
            with self.subTest(max_chars=max_chars):
                call = {"tool": "read_file", "path": "sample.txt",
                        "max_chars": max_chars}
                self.assertIsNone(validate_tool_call(call))
                # schema 只剩类型约束：None 不是整数，0 是合法整数。
                self.assertEqual(
                    read_file_schema.is_valid({
                        "path": "sample.txt", "max_chars": max_chars}),
                    max_chars == 0)
                self.assertIsNotNone(validate_tool_call({
                    "tool": "read_files", "paths": ["sample.txt"],
                    "max_chars": max_chars}))
        self.assertTrue(read_file_schema.is_valid({
            "path": "sample.txt", "max_chars": 1}))

    def test_real_web_tool_executor_uses_default_for_none_and_zero(self):
        from harness.tools.web_chat.tools import WebToolExecutor
        from oi_core.contracts import ToolCall

        content = "x" * 20_010
        limit = TOOL_SPECS["read_file"].max_output_chars
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / "sample.txt").write_text(content, encoding="utf-8")
            executor = WebToolExecutor(workspace)
            for max_chars in (None, 0):
                with self.subTest(max_chars=max_chars):
                    call = ToolCall(
                        f"read-{max_chars}", "read_file",
                        {"path": "sample.txt", "max_chars": max_chars})
                    self.assertIsNone(validate_tool_call({
                        "tool": "read_file", **dict(call.arguments)}))
                    result = executor.execute(call)
                    self.assertEqual(result.status, "completed")
                    self.assertEqual(len(result.output), limit)
                    self.assertTrue(result.output.startswith(content[:limit - 500]))
                    self.assertIn("output truncated", result.output)
                    self.assertIs(call.arguments["max_chars"], max_chars)


class McpRuleTests(unittest.TestCase):
    def test_arguments_shape(self):
        self.assertEqual(validate_tool_call({
            "tool": "mcp", "name": "n", "arguments": 5}),
            "Error: mcp arguments must be an object")
        self.assertEqual(validate_tool_call({
            "tool": "mcp", "name": "n", "arguments": None}),
            "Error: mcp arguments must be an object")
        self.assertEqual(validate_tool_call({
            "tool": "mcp", "name": "n", "arguments": []}),
            "Error: mcp arguments must be an object")
        self.assertIsNone(validate_tool_call({
            "tool": "mcp", "name": "n", "arguments": {}}))
        self.assertIsNone(validate_tool_call({
            "tool": "mcp", "name": "n", "arguments": "{}"}))
        self.assertIsNone(validate_tool_call({
            "tool": "mcp", "name": "n"}))


class RuleOrderTests(unittest.TestCase):
    def test_dispatch_order(self):
        self.assertEqual(validate_tool_call(["bash", 1]),
                         "Error: tool call must be an object")
        self.assertEqual(validate_tool_call({"tool": ["bash"], "junk": 1}),
                         "Error: tool must be text")
        self.assertEqual(validate_tool_call({"tool": "nope", "junk": 1}),
                         "Error: unknown tool 'nope'")
        self.assertEqual(validate_tool_call({"tool": "bash", "junk": 1}),
                         "Error: unexpected argument(s) for bash: junk")
        self.assertEqual(
            validate_tool_call({"tool": "bash", "command": 5, "timeout": 0}),
            "Error: command must be text")

    def test_required_fields_run_left_to_right(self):
        self.assertEqual(
            validate_tool_call({"tool": "write_file", "content": "b",
                                "expected_sha256": "missing"}),
            "Error: path must be text")
        self.assertEqual(
            validate_tool_call({"tool": "write_file", "path": "a",
                                "content": "b", "expected_sha256": 5}),
            "Error: expected_sha256 must be text")

    def test_normalization_precedes_list_rules(self):
        self.assertEqual(
            validate_tool_call({"tool": "bash_batch", "commands": "",
                                "max_parallel": 0}),
            "Error: bash_batch needs a non-empty commands list")
        self.assertEqual(
            validate_tool_call({"tool": "read_files", "paths": [],
                                "max_chars": 0}),
            "Error: read_files needs a non-empty paths list")

    def test_batch_item_errors_precede_max_parallel(self):
        self.assertEqual(
            validate_tool_call({"tool": "bash_batch",
                                "commands": [{"command": ""}],
                                "max_parallel": 0}),
            "Error: commands[0].command must be text")
        self.assertEqual(
            validate_tool_call({"tool": "read_files", "paths": [5],
                                "max_chars": 0}),
            "Error: paths[0] must be text")

    def test_unexpected_arguments_precede_tool_rules(self):
        self.assertEqual(
            validate_tool_call({"tool": "bash_batch", "commands": [],
                                "junk": 1}),
            "Error: unexpected argument(s) for bash_batch: junk")
        self.assertEqual(
            validate_tool_call({"tool": "read_files", "paths": ["a"],
                                "max_chars": 0, "junk": 1}),
            "Error: unexpected argument(s) for read_files: junk")
        self.assertEqual(
            validate_tool_call({"tool": "mcp", "name": "n",
                                "arguments": 5, "junk": 1}),
            "Error: unexpected argument(s) for mcp: junk")

    def test_sha_shape_runs_after_required_types(self):
        self.assertEqual(
            validate_tool_call({"tool": "write_file", "path": "a",
                                "content": "b", "expected_sha256": None}),
            "Error: expected_sha256 is required; use 'missing' for a new "
            "file or the SHA-256 from the read_file version marker")
        self.assertEqual(
            validate_tool_call({"tool": "write_file", "path": "a",
                                "content": "b", "expected_sha256": "BAD"}),
            "Error: expected_sha256 must be 'missing' or a lowercase SHA-256")


class ToolScopedRuleTests(unittest.TestCase):
    """Rules only fire for their own tool; optional fields stay unchecked."""

    def test_bash_timeout_rule_does_not_apply_to_bash_batch_items_of_text(self):
        self.assertIsNone(validate_tool_call({
            "tool": "bash_batch", "commands": ["id"], "timeout": 0}))
        self.assertIsNotNone(validate_tool_call({
            "tool": "bash_batch", "commands": ["id"], "timeout": "bad"}))
        self.assertEqual(validate_tool_call({
            "tool": "bash_batch", "commands": ["id"], "timeout": 601}),
            "Error: timeout must be a finite number from 1 to 600")
        self.assertIsNone(validate_tool_call({
            "tool": "bash_batch", "commands": [{"command": "id"}],
            "timeout": 60}))

    def test_max_chars_rule_only_applies_to_read_files(self):
        call = {"tool": "read_file", "path": "a", "max_chars": "anything"}
        self.assertIsNone(validate_tool_call(call))
        self.assertEqual(call["max_chars"], "anything")
        self.assertEqual(
            validate_tool_call({"tool": "read_files", "paths": ["a"],
                                "max_chars": "anything"}),
            "Error: max_chars must be an integer from 1 to 100000")

    def test_browser_fields_not_required_for_other_actions(self):
        self.assertIsNone(validate_tool_call({
            "tool": "browser", "action": "text", "url": 5}))
        self.assertIsNone(validate_tool_call({
            "tool": "browser", "action": "click", "selector": ".a",
            "value": 5}))

    def test_sha_rule_only_applies_to_write_file(self):
        self.assertIsNone(validate_tool_call({
            "tool": "oob", "action": "poll"}))


class AcceptedMinimalCallsTests(unittest.TestCase):
    def test_minimal_call_for_every_registered_tool(self):
        calls = [
            {"tool": "bash", "command": "id"},
            {"tool": "bash_batch", "commands": ["id"]},
            {"tool": "read_file", "path": "a"},
            {"tool": "read_files", "paths": ["a"]},
            {"tool": "write_file", "path": "a", "content": "b",
             "expected_sha256": "missing"},
            {"tool": "browser", "action": "text"},
            {"tool": "oob"},
            {"tool": "mcp", "name": "n"},
            {"tool": "send_message", "to": "router", "text": "hi"},
        ]
        for call in calls:
            with self.subTest(call=call):
                self.assertIsNone(validate_tool_call(call))


class ModelSchemaProjectionTests(unittest.TestCase):
    """模型侧参数说明只描述形状与语义，人为上限留给运行时契约。"""

    def test_no_registered_tool_publishes_artificial_limits(self):
        from oi_core.tools import (TOOL_SPECS, model_schema_limit_keys,
                                   tool_input_json_schema)

        for name, spec in TOOL_SPECS.items():
            with self.subTest(tool=name):
                schema = tool_input_json_schema(spec)
                self.assertIsNotNone(schema)
                self.assertEqual(model_schema_limit_keys(schema), set())

    def test_projection_keeps_shape_types_and_descriptions(self):
        from oi_core.tools import TOOL_SPECS, tool_input_json_schema

        schema = tool_input_json_schema(TOOL_SPECS["read_file"])
        self.assertEqual(schema["type"], "object")
        self.assertEqual(set(schema["required"]), {"path"})
        self.assertIn("max_chars", schema["properties"])
        self.assertEqual(schema["properties"]["max_chars"]["type"], "integer")
        self.assertTrue(schema["properties"]["path"]["description"])

    def test_runtime_still_enforces_the_boundaries_the_schema_no_longer_shows(self):
        from oi_core.tools import TOOL_SPECS, validate_tool_call

        self.assertIsNone(validate_tool_call({
            "tool": "bash", "command": "id", "timeout": 600}))
        self.assertIsNotNone(validate_tool_call({
            "tool": "bash", "command": "id", "timeout": 601}))
        self.assertIsNotNone(validate_tool_call({
            "tool": "bash_batch", "commands": ["id"] * 9}))
        self.assertIsNotNone(validate_tool_call({
            "tool": "read_files", "paths": ["a.py"] * 21}))


if __name__ == "__main__":
    unittest.main()
