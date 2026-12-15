from __future__ import annotations

import unittest

from agent_runtime.context import (
    CompactionError,
    OverflowRecovery,
)
from agent_runtime.contracts import RunStatus
from agent_runtime.engine import AgentRuntime


class OverflowRecoveryTests(unittest.TestCase):
    def test_starts_able_to_attempt(self):
        recovery = OverflowRecovery()
        self.assertTrue(recovery.can_attempt())
        self.assertFalse(recovery.circuit_open)

    def test_three_failures_open_circuit(self):
        recovery = OverflowRecovery()
        for _ in range(2):
            recovery.record_failure()
            self.assertFalse(recovery.circuit_open)
        recovery.record_failure()
        self.assertTrue(recovery.circuit_open)
        self.assertFalse(recovery.can_attempt())

    def test_success_resets_failure_count(self):
        recovery = OverflowRecovery()
        recovery.record_failure()
        recovery.record_success()
        self.assertEqual(recovery.consecutive_failures, 0)
        self.assertFalse(recovery.circuit_open)

    def test_only_one_targeted_recovery_allowed(self):
        recovery = OverflowRecovery()
        recovery.begin_targeted_recovery()
        with self.assertRaises(CompactionError):
            recovery.begin_targeted_recovery()

    def test_engine_retries_once_then_opens_the_breaker_on_a_shared_counter(self):
        class FailingEstimator:
            output_token_limit = 16

            def estimate_request_tokens(self, _messages, _max_output_tokens=0):
                raise RuntimeError("estimator down")

            def complete(self, _messages):
                raise AssertionError("model must not be called")

            def complete_with_context(self, _messages, _context):
                raise AssertionError("model must not be called")

        recovery = OverflowRecovery()
        messages = [{"role": "user", "content": "hello"}]
        first = AgentRuntime(
            FailingEstimator(), object(), messages, context_window_tokens=100,
            overflow_recovery=recovery,
        ).run()
        second = AgentRuntime(
            FailingEstimator(), object(), messages, context_window_tokens=100,
            overflow_recovery=recovery,
        ).run()

        self.assertEqual(first.status, RunStatus.MODEL_ERROR)
        self.assertTrue(first.retryable)
        self.assertEqual(recovery.targeted_recoveries, 1)
        self.assertEqual(second.status, RunStatus.BUDGET_EXCEEDED)
        self.assertFalse(second.retryable)
        self.assertTrue(recovery.circuit_open)

    def test_failure_count_persists_across_attempts(self):
        recovery = OverflowRecovery()
        recovery.record_failure()
        recovery.record_failure()
        self.assertEqual(recovery.consecutive_failures, 2)

    def test_cancel_during_compaction_does_not_call_the_model(self):
        import threading

        cancel = threading.Event()

        class CancellingEstimator:
            output_token_limit = 8

            def estimate_request_tokens(self, _messages, _max_output_tokens=0):
                cancel.set()
                return 10_000

            def complete(self, _messages):
                raise AssertionError("model must not be called")

            def complete_with_context(self, _messages, _context):
                raise AssertionError("model must not be called")

        result = AgentRuntime(
            CancellingEstimator(), object(),
            [{"role": "user", "content": "hello " * 40}],
            context_window_tokens=100, cancel_event=cancel,
        ).run()

        self.assertEqual(result.status, RunStatus.CANCELLED)
        self.assertIn("cancelled", result.error)


if __name__ == "__main__":
    unittest.main()
