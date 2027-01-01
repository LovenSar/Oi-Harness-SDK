from __future__ import annotations

import threading
import tempfile
import time
import unittest
from pathlib import Path

from oi_core.budget import RequestAttemptBudget
from oi_core.contracts import ModelResponse, RunStatus
from oi_core.engine import AgentRuntime
from oi_core.errors import ModelErrorKind, ModelRequestError
from oi_core.legacy import LegacyModelAdapter
from oi_core.storage import SQLiteRuntimeStore


class EmptyTools:
    def execute(self, _call):
        raise AssertionError("no tool call is expected")


class ModelTokenBudgetTests(unittest.TestCase):
    def test_bounded_revoke_keeps_the_reservation_closed_when_a_hook_stalls(self):
        hook_entered = threading.Event()
        release_hook = threading.Event()

        def settle(_tokens):
            hook_entered.set()
            release_hook.wait(5)

        budget = RequestAttemptBudget(2, 10, on_settle=settle)
        budget.begin_request()
        self.assertTrue(budget.reserve_attempt(10))
        started = time.monotonic()

        try:
            charged, settled = budget.revoke_bounded("cancelled", timeout=0.05)
            self.assertFalse(settled)
            self.assertEqual(charged, 10)
            self.assertTrue(hook_entered.wait(1))
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertEqual(budget.tokens_used, 10)
            self.assertFalse(budget.reserve_attempt())
        finally:
            release_hook.set()
        self.assertTrue(budget._revoke_hooks_done.wait(1))

    def test_bounded_revoke_closes_admission_when_budget_lock_is_busy(self):
        budget = RequestAttemptBudget(2, 20)
        budget.begin_request()
        self.assertTrue(budget.reserve_attempt(10))
        budget._lock.acquire()
        try:
            charged, settled = budget.revoke_bounded("cancelled", timeout=0.05)
            self.assertFalse(settled)
            self.assertEqual(charged, 0)
        finally:
            budget._lock.release()
        self.assertFalse(budget.reserve_attempt())
        self.assertEqual(budget.tokens_reserved, 10)

    def test_budget_restores_cumulative_usage_and_persists_each_new_reservation(self):
        admissions = []
        budget = RequestAttemptBudget(
            5, 100, initial_attempts=2, initial_tokens_used=40,
            on_reserve=lambda attempts, used, reserved:
            admissions.append((attempts, used, reserved)) or True)

        budget.begin_request()
        self.assertTrue(budget.reserve_attempt(30))

        self.assertEqual(budget.attempts_used, 3)
        self.assertEqual(budget.tokens_remaining, 30)
        self.assertEqual(admissions, [(3, 40, 30)])
        self.assertEqual(budget.settle_request(8, 4), 12)
        self.assertEqual(budget.tokens_used, 52)

    def test_budget_denies_provider_call_when_reservation_cannot_be_persisted(self):
        budget = RequestAttemptBudget(5, on_reserve=lambda *_: False)

        self.assertFalse(budget.reserve_attempt())
        self.assertTrue(budget.exhausted)
        self.assertEqual(budget.exhausted_reason, "persistence")

    def test_request_attempt_reservations_are_atomic(self):
        budget = RequestAttemptBudget(4)
        results = []
        workers = [threading.Thread(target=lambda: results.append(budget.reserve_attempt()))
                   for _ in range(20)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=1)

        self.assertTrue(all(not worker.is_alive() for worker in workers))
        self.assertEqual(sum(results), 4)
        self.assertEqual(budget.attempts_used, 4)
        self.assertTrue(budget.exhausted)

    def test_token_reservations_settle_to_provider_usage(self):
        budget = RequestAttemptBudget(max_tokens=40)
        budget.begin_request()
        self.assertTrue(budget.reserve_attempt(30))
        self.assertFalse(budget.reserve_attempt(30))
        self.assertEqual(budget.tokens_reserved, 30)
        self.assertEqual(budget.settle_request(8, 4), 12)
        self.assertEqual(budget.tokens_used, 12)
        self.assertEqual(budget.tokens_reserved, 0)

    def test_each_retry_requires_a_token_reservation_and_settles_actual_usage(self):
        class RetryingModel:
            def __init__(self):
                self.provider_calls = 0

            @staticmethod
            def estimate_request_tokens(_messages, max_output_tokens):
                return 20 + max_output_tokens

            output_token_limit = 100

            def complete_with_context(self, _messages, request_context):
                if request_context.reserve_attempt():
                    self.provider_calls += 1
                if request_context.reserve_attempt():
                    self.provider_calls += 1
                raise ModelRequestError(
                    "model token reservation exhausted", kind=ModelErrorKind.BUDGET_EXCEEDED,
                    request_attempts=1, input_tokens=10, output_tokens=5,
                )

            @staticmethod
            def format_tool_results(_results):
                return ()

        model = RetryingModel()
        result = AgentRuntime(model, EmptyTools(), [], max_model_tokens=100).run()

        self.assertEqual(result.status, RunStatus.BUDGET_EXCEEDED)
        self.assertEqual(model.provider_calls, 1)
        self.assertEqual(result.request_attempts, 1)
        self.assertEqual(result.max_model_tokens, 100)
        self.assertEqual(result.accounted_model_tokens, 15)

    def test_unknown_provider_usage_charges_reserved_tokens_and_is_persisted(self):
        class UnreportedModel:
            @staticmethod
            def estimate_request_tokens(_messages, max_output_tokens):
                return 15 + max_output_tokens

            output_token_limit = 30

            @staticmethod
            def complete_with_context(_messages, request_context):
                if not request_context.reserve_attempt():
                    raise ModelRequestError("budget exhausted", kind=ModelErrorKind.BUDGET_EXCEEDED,
                                            request_attempts=0)
                return ModelResponse(text="done")

            @staticmethod
            def format_tool_results(_results):
                return ()

        with tempfile.TemporaryDirectory() as root:
            journal = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                journal.create_session("token-session", {})
                result = AgentRuntime(
                    UnreportedModel(), EmptyTools(), [], max_model_tokens=50,
                    session_id="token-session", journal=journal,
                ).run()
                outcome = journal.list_runs("token-session")[0]["outcome"]
            finally:
                journal.close()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(result.accounted_model_tokens, 45)
        self.assertEqual(result.max_model_tokens, 50)
        self.assertIsNone(result.input_tokens)
        self.assertFalse(result.usage_complete)
        self.assertEqual(outcome["accounted_model_tokens"], 45)
        self.assertEqual(outcome["max_model_tokens"], 50)

    def test_provider_over_limit_usage_cannot_finish_as_completed(self):
        class OverLimitModel:
            output_token_limit = 128

            @staticmethod
            def estimate_request_tokens(_messages, max_output_tokens):
                return 1 + max_output_tokens

            @staticmethod
            def complete_with_context(_messages, request_context):
                # deliberately ignore the requested output limit
                assert request_context.reserve_attempt()
                return ModelResponse(text="done", input_tokens=1, output_tokens=10)

            @staticmethod
            def format_tool_results(_results):
                return ()

        result = AgentRuntime(
            OverLimitModel(), EmptyTools(), [], max_model_tokens=10,
        ).run()

        self.assertEqual(result.status, RunStatus.BUDGET_EXCEEDED)
        self.assertEqual(result.error_kind, "budget")
        self.assertEqual(result.accounted_model_tokens, 11)
        self.assertEqual(result.max_model_tokens, 10)

    def test_input_budget_exhaustion_is_classified_as_budget(self):
        class InputTooLargeModel:
            output_token_limit = 128

            @staticmethod
            def estimate_request_tokens(_messages, max_output_tokens):
                return 100 + max_output_tokens

            @staticmethod
            def complete_with_context(_messages, _request_context):
                raise AssertionError("model must not run when input consumes the budget")

            @staticmethod
            def format_tool_results(_results):
                return ()

        result = AgentRuntime(
            InputTooLargeModel(), EmptyTools(), [], max_model_tokens=100,
        ).run()

        self.assertEqual(result.status, RunStatus.BUDGET_EXCEEDED)
        self.assertEqual(result.error_kind, "budget")
        self.assertIn("cannot cover the request input", result.error)

    def test_provider_usage_exactly_at_limit_can_finish_as_completed(self):
        class ExactLimitModel:
            output_token_limit = 128

            @staticmethod
            def estimate_request_tokens(_messages, max_output_tokens):
                return 1 + max_output_tokens

            @staticmethod
            def complete_with_context(_messages, request_context):
                assert request_context.reserve_attempt()
                return ModelResponse(text="done", input_tokens=1, output_tokens=9)

            @staticmethod
            def format_tool_results(_results):
                return ()

        result = AgentRuntime(
            ExactLimitModel(), EmptyTools(), [], max_model_tokens=10,
        ).run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(result.accounted_model_tokens, 10)

    def test_legacy_adapter_reduces_provider_output_limit_to_fit_run_budget(self):
        class Agent:
            LLM_MAX_TOKENS = 128_000
            last_reasoning = ""

            def __init__(self):
                self.received_max_tokens = None

            def llm(self, _messages, *, max_tokens=None, attempt_guard=None):
                self.received_max_tokens = max_tokens
                assert attempt_guard is None or attempt_guard()
                return "done", None

        agent = Agent()
        model = LegacyModelAdapter(agent)
        messages = [{"role": "user", "content": "hi"}]
        input_estimate = model.estimate_request_tokens(messages, 0)

        result = AgentRuntime(model, EmptyTools(), messages, max_model_tokens=512).run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(agent.received_max_tokens, 512 - input_estimate)
        self.assertLess(agent.received_max_tokens, agent.LLM_MAX_TOKENS)

    def test_input_proxy_that_cannot_fit_stops_before_provider_request(self):
        class NoRequestModel:
            output_token_limit = 128_000

            @staticmethod
            def estimate_request_tokens(_messages, max_output_tokens):
                return 40 + max_output_tokens

            def complete_with_context(self, _messages, _request_context):
                raise AssertionError("provider must not be called")

        result = AgentRuntime(
            NoRequestModel(), EmptyTools(), [{"role": "user", "content": "x"}],
            max_model_tokens=40,
        ).run()

        self.assertEqual(result.status, RunStatus.BUDGET_EXCEEDED)
        self.assertEqual(result.request_attempts, 0)
        self.assertEqual(result.accounted_model_tokens, 0)

    def test_revoked_parent_budget_refuses_a_new_nested_reservation(self):
        """A revoked parent must not hand a fresh child any budget."""
        budget = RequestAttemptBudget(4, 40)
        budget.revoke("cancelled")

        with self.assertRaises(RuntimeError):
            budget.reserve_nested_budget(
                "child-1", requested_attempts=2, requested_tokens=20)

    def test_pending_revocation_closes_nested_reservation_before_the_lock_frees(self):
        """Revocation fences admission even while the budget lock is busy.

        ``revoke_bounded`` requests revocation before it takes the budget
        lock, so a child could otherwise claim a fresh reservation inside that
        window.
        """
        budget = RequestAttemptBudget(4, 40)
        lock_held = threading.Event()
        release_lock = threading.Event()

        def hold_lock():
            with budget._lock:
                lock_held.set()
                release_lock.wait(5)

        holder = threading.Thread(target=hold_lock, daemon=True)
        holder.start()
        self.assertTrue(lock_held.wait(2))
        try:
            charged, settled = budget.revoke_bounded("cancelled", timeout=0.05)
            self.assertFalse(settled)
            self.assertEqual(charged, 0)
            with self.assertRaises(RuntimeError):
                budget.reserve_nested_budget(
                    "child-1", requested_attempts=2, requested_tokens=20)
        finally:
            release_lock.set()
            holder.join(5)

    def test_pending_revocation_closes_nested_attempt_admission(self):
        """A child holding a reservation loses it while revocation pends."""
        budget = RequestAttemptBudget(4, 40)
        budget.reserve_nested_budget(
            "child-1", requested_attempts=2, requested_tokens=20)
        self.assertTrue(budget.admit_nested_attempt("child-1"))

        lock_held = threading.Event()
        release_lock = threading.Event()

        def hold_lock():
            with budget._lock:
                lock_held.set()
                release_lock.wait(5)

        holder = threading.Thread(target=hold_lock, daemon=True)
        holder.start()
        self.assertTrue(lock_held.wait(2))
        try:
            charged, settled = budget.revoke_bounded("cancelled", timeout=0.05)
            self.assertFalse(settled)
            self.assertEqual(charged, 0)
            self.assertFalse(budget.admit_nested_attempt("child-1"))
        finally:
            release_lock.set()
            holder.join(5)

    def test_revoked_parent_budget_refuses_a_nested_attempt_admission(self):
        """A child that already holds a reservation loses it on revoke."""
        budget = RequestAttemptBudget(4, 40)
        attempts_limit, tokens_limit = budget.reserve_nested_budget(
            "child-1", requested_attempts=2, requested_tokens=20)
        self.assertEqual(attempts_limit, 2)
        self.assertEqual(tokens_limit, 20)
        self.assertTrue(budget.admit_nested_attempt("child-1"))

        budget.revoke("cancelled")

        self.assertFalse(budget.admit_nested_attempt("child-1"))
        self.assertEqual(budget._last_exhausted_reason, "cancelled")

    def test_bounded_revoke_closes_nested_admission_before_the_hooks_settle(self):
        """Revocation fences admission even when settlement stalls."""
        hook_entered = threading.Event()
        release_hook = threading.Event()

        def settle(_tokens):
            hook_entered.set()
            release_hook.wait(5)

        budget = RequestAttemptBudget(4, 40, on_settle=settle)
        budget.reserve_nested_budget(
            "child-1", requested_attempts=2, requested_tokens=20)
        # An open request gives the revoke something to charge and settle.
        budget.begin_request()
        self.assertTrue(budget.reserve_attempt(20))

        try:
            charged, settled = budget.revoke_bounded("cancelled", timeout=0.05)
            self.assertFalse(settled)
            self.assertEqual(charged, 20)
            self.assertTrue(hook_entered.wait(1))
            self.assertFalse(budget.admit_nested_attempt("child-1"))
            with self.assertRaises(RuntimeError):
                budget.reserve_nested_budget(
                    "child-2", requested_attempts=1, requested_tokens=10)
        finally:
            release_hook.set()
        self.assertTrue(budget._revoke_hooks_done.wait(1))


if __name__ == "__main__":
    unittest.main()
