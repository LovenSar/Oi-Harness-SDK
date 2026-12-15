from __future__ import annotations

import unittest

from agent_runtime.budget import RequestAttemptBudget
from agent_runtime.subtask import (
    SubtaskKernel,
    SubtaskLimitError,
)


class SubtaskKernelTests(unittest.TestCase):
    def _parent(self, max_attempts=10, max_tokens=1000, used_attempts=4,
                used_tokens=400):
        parent = RequestAttemptBudget(
            max_attempts, max_tokens,
            initial_attempts=used_attempts, initial_tokens_used=used_tokens)
        return parent

    def test_child_budget_cannot_exceed_parent_remaining(self):
        parent = self._parent()
        kernel = SubtaskKernel(parent)
        child = kernel.derive_budget(
            requested_attempts=100, requested_tokens=10000)
        self.assertEqual(child.max_attempts, 6)
        self.assertEqual(child.max_tokens, 600)

    def test_child_budget_uses_smaller_request(self):
        parent = self._parent()
        kernel = SubtaskKernel(parent)
        child = kernel.derive_budget(
            requested_attempts=2, requested_tokens=100)
        self.assertEqual(child.max_attempts, 2)
        self.assertEqual(child.max_tokens, 100)

    def test_parent_child_relation_recorded(self):
        parent = self._parent()
        kernel = SubtaskKernel(parent, parent_id="parent-1")
        child_budget = kernel.derive_budget()
        spec = kernel.create_child(
            "child-1", child_budget, depth=1)
        self.assertEqual(spec.parent_id, "parent-1")
        self.assertEqual(spec.child_id, "child-1")
        self.assertIn("child-1", kernel.child_ids)

    def test_nesting_depth_capped_at_two(self):
        parent = self._parent()
        kernel = SubtaskKernel(parent)
        with self.assertRaises(SubtaskLimitError):
            kernel.create_child(
                "deep", kernel.derive_budget(), depth=3)

    def test_child_ids_are_unique_for_the_kernel_lifetime(self):
        kernel = SubtaskKernel(self._parent())
        kernel.create_child("same", kernel.derive_budget(), depth=1)
        kernel.record_success("same", summary="finished")
        with self.assertRaisesRegex(SubtaskLimitError, "already been used"):
            kernel.create_child("same", kernel.derive_budget(), depth=1)

    def test_concurrent_children_capped_at_two(self):
        parent = self._parent()
        kernel = SubtaskKernel(parent)
        first = kernel.derive_budget()
        second = kernel.derive_budget()
        kernel.create_child("c1", first, depth=1)
        kernel.create_child("c2", second, depth=1)
        with self.assertRaises(SubtaskLimitError):
            kernel.create_child("c3", kernel.derive_budget(), depth=1)

    def test_unlimited_parent_passes_none_budget(self):
        parent = RequestAttemptBudget(None, None)
        kernel = SubtaskKernel(parent)
        child = kernel.derive_budget()
        self.assertIsNone(child.max_attempts)
        self.assertIsNone(child.max_tokens)

    def test_failure_timeout_and_parent_cancel_are_recorded(self):
        kernel = SubtaskKernel(self._parent(), parent_id="parent-1")
        kernel.create_child("failed-child", kernel.derive_budget(), depth=1)
        kernel.create_child("late-child", kernel.derive_budget(), depth=1)
        kernel.record_failure("failed-child", "tool returned an error")
        kernel.record_timeout("late-child", "child exceeded its deadline")
        kinds = {record.child_id: record.kind for record in kernel.records}
        self.assertEqual(kinds["failed-child"], "failed")
        self.assertEqual(kinds["late-child"], "timed_out")

        cancelled = SubtaskKernel(self._parent())
        cancelled.create_child("stopped", cancelled.derive_budget(), depth=1)
        cancelled.record_parent_cancel("stopped", "parent run was cancelled")
        self.assertEqual(cancelled.records[0].kind, "parent_cancelled")
        with self.assertRaises(SubtaskLimitError):
            cancelled.record_failure("missing")


if __name__ == "__main__":
    unittest.main()
