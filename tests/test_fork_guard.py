"""Fork origin mark, tag scan, and five-part prefix contract."""
from __future__ import annotations

import unittest
from pathlib import Path

from agent_runtime.budget import RequestAttemptBudget
from agent_runtime.tasks.kernel import (
    FORK_TOOL_PLACEHOLDER,
    MAX_NESTING_DEPTH,
    ForkOrigin,
    ForkPrefix,
    SubtaskKernel,
    SubtaskLimitError,
    fork_origin_scope,
)


class ForkGuardTests(unittest.TestCase):
    def _kernel(self):
        return SubtaskKernel(RequestAttemptBudget(8, 800))

    def test_origin_mark_refuses_the_second_fork(self):
        kernel = self._kernel()
        budget = kernel.derive_budget()
        first = kernel.create_child("once", budget, depth=1)
        self.assertEqual(first.child_id, "once")
        with fork_origin_scope():
            with self.assertRaises(SubtaskLimitError):
                kernel.create_child("again", kernel.derive_budget(), depth=1)
        with self.assertRaises(SubtaskLimitError):
            kernel.create_child(
                "marked", kernel.derive_budget(), depth=1, origin=ForkOrigin())

    def test_tag_scan_is_the_second_line(self):
        kernel = self._kernel()
        tagged = [{"role": "user", "content": "go <fork-worker>"}]
        with self.assertRaises(SubtaskLimitError):
            kernel.create_child(
                "tagged", kernel.derive_budget(), depth=1, messages=tagged)
        cleared = [{"role": "user", "content": "go"}]
        spec = kernel.create_child(
            "cleared", kernel.derive_budget(), depth=1, messages=cleared)
        self.assertEqual(spec.child_id, "cleared")
        self.assertEqual(cleared[0]["content"], "go")

    def test_prefix_bytes_must_all_match(self):
        fields = {
            "system_prompt": b"sys",
            "user_context": b"user",
            "system_context": b"ctx",
            "tool_use_context": b"tools",
            "fork_context_messages": b"msgs",
        }
        left = ForkPrefix(**fields)
        right = ForkPrefix(**fields)
        self.assertTrue(left.shares_cache_with(right))
        changed = dict(fields)
        changed["user_context"] = b"user-2"
        self.assertFalse(left.shares_cache_with(ForkPrefix(**changed)))
        self.assertTrue(FORK_TOOL_PLACEHOLDER)

    def test_origin_lives_outside_the_message_list(self):
        source = Path("oi_core/tasks/kernel.py").read_text(encoding="utf-8")
        self.assertIn("ContextVar", source)
        self.assertIn("oi_fork_origin", source)
        self.assertNotIn("messages.append", source)
        messages = [{"role": "user", "content": "plain"}]
        kernel = self._kernel()
        kernel.create_child(
            "plain", kernel.derive_budget(), depth=1, messages=messages)
        self.assertEqual(messages, [{"role": "user", "content": "plain"}])
        self.assertNotIn("<fork-worker>", source.split("FORK_WORKER_TAG")[0])

    def test_depth_cap_still_applies(self):
        kernel = self._kernel()
        self.assertEqual(kernel._max_depth, MAX_NESTING_DEPTH)
        with self.assertRaises(SubtaskLimitError):
            kernel.create_child("deep", kernel.derive_budget(), depth=3)
        kernel.create_child("ok", kernel.derive_budget(), depth=2)
        self.assertIn("ok", kernel.child_ids)


if __name__ == "__main__":
    unittest.main()
