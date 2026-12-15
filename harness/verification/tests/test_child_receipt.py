"""Structured child completion receipts and usage recovery."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent_runtime.budget import RequestAttemptBudget
from agent_runtime.orchestration.mailbox import (
    MAX_PAYLOAD_CHARS,
    MailboxStore,
    post_completion,
)
from agent_runtime.tasks.kernel import (
    SubtaskKernel,
    SubtaskLimitError,
    completion_payload,
    partition_completions,
)


class CompletionReceiptTests(unittest.TestCase):
    def _kernel(self):
        parent = RequestAttemptBudget(10, 1000, initial_attempts=4, initial_tokens_used=400)
        kernel = SubtaskKernel(parent, parent_id="parent")
        budget = kernel.derive_budget(requested_attempts=3, requested_tokens=100)
        kernel.create_child("child", budget, depth=1)
        return kernel, budget

    def test_success_records_usage_and_rejects_a_repeat(self):
        kernel, budget = self._kernel()
        record = kernel.record_success(
            "child", summary="done",
            usage={"tool_uses": 2, "duration_ms": 15})
        self.assertEqual(record.status, "completed")
        self.assertEqual(record.kind, "completed")
        for key in ("attempts", "tokens", "tool_uses", "duration_ms"):
            self.assertIn(key, record.usage)
        self.assertEqual(record.usage["attempts"], budget.attempts_used)
        self.assertEqual(record.usage["tokens"], budget.tokens_used)
        self.assertEqual(record.usage["tool_uses"], 2)
        self.assertEqual(record.usage["duration_ms"], 15)
        with self.assertRaises(SubtaskLimitError):
            kernel.record_success("child")

    def test_terminal_status_matches_kind(self):
        kernel, budget = self._kernel()
        kernel.record_failure("child", "boom")
        kinds = {record.child_id: (record.kind, record.status) for record in kernel.records}
        self.assertEqual(kinds["child"], ("failed", "failed"))
        other = SubtaskKernel(RequestAttemptBudget(4, 100))
        other.create_child("late", other.derive_budget(), depth=1)
        other.create_child("stop", other.derive_budget(), depth=1)
        self.assertEqual(other.record_timeout("late").status, "timed_out")
        self.assertEqual(other.record_parent_cancel("stop").status, "parent_cancelled")

    def test_usage_stays_within_parent_and_omits_unreported_fields(self):
        kernel, budget = self._kernel()
        record = kernel.record_success("child", summary="done")
        self.assertLessEqual(record.usage["tokens"], budget.max_tokens)
        self.assertIsNone(record.usage["tool_uses"])
        self.assertIsNone(record.usage["duration_ms"])
        kernel2 = SubtaskKernel(RequestAttemptBudget(4, 50))
        child = kernel2.derive_budget(requested_tokens=50)
        kernel2.create_child("over", child, depth=1)
        record = kernel2.record_success("over", usage={"attempts": 0, "tokens": 51})
        self.assertEqual(record.status, "failed")
        self.assertEqual(record.usage, None)
        self.assertEqual(kernel2._parent.tokens_used, 51)
        self.assertEqual(kernel2._parent.tokens_remaining, 0)

    def test_result_ref_keeps_the_body_out_of_the_receipt(self):
        kernel, _budget = self._kernel()
        record = kernel.record_success(
            "child", summary="S" * 4000, result_ref="artifact-1")
        payload = completion_payload(record)
        payload["body"] = "Z" * 9000
        self.assertNotIn("Z", payload["summary"])
        self.assertLessEqual(len(payload["summary"]), 180)
        with tempfile.TemporaryDirectory() as temporary:
            store = MailboxStore(Path(temporary) / "mail.sqlite")
            posted = post_completion(
                store, mailbox="parent", sender="child", receipt=payload, kind="answer")
            store.close()
        encoded = json.dumps(posted["payload"])
        self.assertNotIn("Z" * 20, encoded)
        self.assertIn("artifact-1", posted["payload"]["text"])
        self.assertLessEqual(len(encoded), MAX_PAYLOAD_CHARS)
        self.assertNotIn("INSERT", Path(
            "harness/src/oi_core/orchestration/mailbox.py").read_text(encoding="utf-8").split("def post_completion")[1])

    def test_partition_keeps_killed_out_of_retry(self):
        parent = RequestAttemptBudget(None, None)
        kernel = SubtaskKernel(parent, max_children=4)
        for name in ("ok", "bad", "late", "dead"):
            kernel.create_child(name, kernel.derive_budget(), depth=1)
        kernel.record_success("ok", summary="ok")
        kernel.record_failure("bad")
        kernel.record_timeout("late")
        kernel.record_killed("dead")
        done, retry = partition_completions(kernel.records)
        self.assertEqual([item.child_id for item in done], ["ok"])
        self.assertEqual([item.child_id for item in retry], ["bad", "late"])


if __name__ == "__main__":
    unittest.main()
