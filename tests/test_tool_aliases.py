"""A5：工具别名回退到主规格，主名优先。"""
from __future__ import annotations

import unittest

from agent_runtime.contracts import ModelResponse, RunStatus, ToolCall
from agent_runtime.engine import AgentRuntime
from agent_runtime.policy import AllowAllPolicy
from agent_runtime.tools import TOOL_SPECS, ToolEffect, ToolSpec, format_catalog
from agent_runtime.tools._core import resolve_tool_spec


def _response(*calls, text="done"):
    return ModelResponse(
        text=text,
        tool_calls=tuple(calls),
        history_items=({"role": "assistant", "content": text},),
    )


class _Model:
    def __init__(self, *responses):
        self.responses = list(responses)

    def complete(self, _messages):
        return self.responses.pop(0)

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": "ok"},)


class _Tools:
    def __init__(self):
        self.calls = []

    def execute(self, call):
        self.calls.append(call.name)
        return "ok"


class ToolAliasTests(unittest.TestCase):
    def test_alias_resolves_to_canonical_name(self):
        specs = {
            "read_file": ToolSpec(
                "read_file", ("path",), aliases=("cat",),
                read_only=True, parallel_safe=True, effect=ToolEffect.READ),
        }
        tools = _Tools()
        result = AgentRuntime(
            _Model(_response(ToolCall("c1", "cat", {"path": "a.txt"})), _response()),
            tools, [{"role": "user", "content": "task"}],
            policy=AllowAllPolicy(), tool_specs=specs,
        ).run()
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(result.tool_results[0].name, "read_file")
        self.assertEqual(result.tool_results[0].status, "completed")
        self.assertEqual(tools.calls, ["read_file"])

    def test_unknown_tool_error_is_unchanged(self):
        result = AgentRuntime(
            _Model(_response(ToolCall("c1", "nope", {})), _response()),
            _Tools(), [], policy=AllowAllPolicy(),
        ).run()
        self.assertEqual(result.tool_results[0].error, "Error: unknown tool 'nope'")

    def test_catalog_ignores_empty_aliases(self):
        self.assertTrue(all(spec.aliases == () for spec in TOOL_SPECS.values()))
        catalog = format_catalog()
        self.assertNotIn("alias", catalog)
        self.assertEqual(catalog.count("\n") + 1, len(TOOL_SPECS))

    def test_duplicate_alias_uses_first_registration(self):
        specs = {
            "alpha": ToolSpec("alpha", aliases=("old",)),
            "beta": ToolSpec("beta", aliases=("old",)),
            "old": ToolSpec("old"),
        }
        spec, canonical = resolve_tool_spec(specs, "old")
        self.assertEqual(canonical, "old")
        self.assertIs(spec, specs["old"])
        shadowed = {
            "alpha": ToolSpec("alpha", aliases=("old",)),
            "beta": ToolSpec("beta", aliases=("old",)),
        }
        spec, canonical = resolve_tool_spec(shadowed, "old")
        self.assertEqual(canonical, "alpha")
        self.assertIs(spec, shadowed["alpha"])
        again, _ = resolve_tool_spec(shadowed, "old")
        self.assertIs(again, spec)


if __name__ == "__main__":
    unittest.main()
