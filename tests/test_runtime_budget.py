from __future__ import annotations

import threading
import tempfile
import unittest
from pathlib import Path

from agent_runtime.budget import RequestAttemptBudget
from agent_runtime.contracts import ModelResponse, RunStatus
from agent_runtime.engine import AgentRuntime
from agent_runtime.errors import ModelErrorKind, ModelRequestError
from agent_runtime.legacy import LegacyModelAdapter
from agent_runtime.storage import SQLiteRuntimeStore


class EmptyTools:
    def execute(self, _call):
        raise AssertionError("no tool call is expected")


class ModelTokenBudgetTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
