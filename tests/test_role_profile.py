"""Role profiles and hard tool filtering for child agents."""
from __future__ import annotations

import ast
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

from agent_runtime.budget import RequestAttemptBudget
from agent_runtime.tasks.kernel import (
    GLOBAL_CHILD_TOOL_DENY,
    ChildSpec,
    RoleProfile,
    child_spec_from_json,
    child_spec_to_json,
    effective_max_turns,
    filter_tools_for_profile,
)


class RoleProfileTests(unittest.TestCase):
    def test_allow_list_drops_global_deny(self):
        denied = next(iter(GLOBAL_CHILD_TOOL_DENY))
        profile = RoleProfile(
            "reader",
            allowed_tools=frozenset({"read_file", "read_files", denied}))
        names = ["read_file", "read_files", "bash", denied, "write_file"]
        self.assertEqual(
            filter_tools_for_profile(names, profile),
            ["read_file", "read_files"])

    def test_disallow_filters_the_full_set(self):
        denied = sorted(GLOBAL_CHILD_TOOL_DENY)
        profile = RoleProfile("worker", disallowed_tools=frozenset({"bash"}))
        names = ["bash", "read_file", *denied, "write_file"]
        self.assertIsNone(profile.allowed_tools)
        self.assertEqual(
            filter_tools_for_profile(names, profile),
            ["read_file", "write_file"])
        self.assertEqual(filter_tools_for_profile(names, None), names)

    def test_overlap_and_frozen(self):
        with self.assertRaises(ValueError):
            RoleProfile(
                "bad",
                allowed_tools=frozenset({"bash", "read_file"}),
                disallowed_tools=frozenset({"bash"}))
        profile = RoleProfile("reader", allowed_tools=frozenset({"read_file"}))
        with self.assertRaises(FrozenInstanceError):
            profile.role = "other"

    def test_max_turns_and_roundtrip(self):
        parent_turns = 12
        inherit = RoleProfile("reader", max_turns=0)
        capped = RoleProfile("reader", max_turns=4, model="small", background=True)
        self.assertEqual(effective_max_turns(inherit, parent_turns), parent_turns)
        self.assertEqual(effective_max_turns(capped, parent_turns), 4)
        spec = ChildSpec(
            "child-1", "parent-1",
            RequestAttemptBudget(3, 100), 1, profile=capped)
        restored = child_spec_from_json(child_spec_to_json(spec))
        self.assertEqual(restored.child_id, spec.child_id)
        self.assertEqual(restored.parent_id, spec.parent_id)
        self.assertEqual(restored.depth, spec.depth)
        self.assertEqual(restored.budget.max_attempts, 3)
        self.assertEqual(restored.budget.max_tokens, 100)
        self.assertEqual(restored.profile.role, "reader")
        self.assertEqual(restored.profile.max_turns, 4)
        self.assertEqual(restored.profile.model, "small")
        self.assertTrue(restored.profile.background)
        self.assertEqual(restored.profile.allowed_tools, capped.allowed_tools)

    def test_module_has_no_mutable_global_or_platform_api(self):
        source = Path("oi_core/tasks/kernel.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in tree.body:
            if isinstance(node, ast.Assign):
                continue
            if isinstance(node, ast.AnnAssign) and isinstance(node.value, ast.Call):
                func = node.value.func
                name = func.id if isinstance(func, ast.Name) else ""
                self.assertNotIn(name, {"dict", "list", "set"})
        lowered = source.lower()
        self.assertNotIn("ctypes", lowered)
        self.assertNotIn("win32", lowered)
        self.assertNotIn("shell=true", lowered)


if __name__ == "__main__":
    unittest.main()
