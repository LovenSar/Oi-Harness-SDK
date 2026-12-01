"""LLM compaction must run under the run's budget, cancellation and accounting.

The compactor is the one place where the runtime issues an *extra* provider
request outside the normal turn loop. These tests lock the contract that the
extra request is admitted by the same budget, honours the same cancel event,
and shows up in the run's usage totals.
"""
from __future__ import annotations

import threading
import time
import unittest

from oi_core.budget import reset_token_ratio
from oi_core.context import LlmAutoCompactor
from oi_core.contracts import ModelResponse, RunStatus
from oi_core.engine.runtime import AgentRuntime
from oi_core.errors import ModelErrorKind, ModelRequestError

SUMMARY_MARKER = "You are compacting the history"


def _history(count: int = 40, chars: int = 400) -> list[dict]:
    return [{"role": "user", "content": "task"}] + [
        {"role": "assistant", "content": "x" * chars} for _ in range(count)]


class _CompactingModel:
    """Model that tells summary calls and turn calls apart.

    The token estimate is deliberately local instead of calling the shared
    ``estimate_request_tokens``: that helper reads a process-wide calibration
    pool, so a neighbouring test could move the compaction trigger and make
    these cases order-dependent.
    """

    output_token_limit = 200

    def __init__(self) -> None:
        self.summary_calls = 0
        self.turn_calls = 0
        self.reserve_results: list[bool] = []

    @staticmethod
    def estimate_request_tokens(messages, max_output_tokens=0):
        chars = sum(len(str(message.get("content") or "")) for message in messages)
        return max(1, chars // 4) + int(max_output_tokens or 0)

    def _is_summary(self, messages) -> bool:
        return SUMMARY_MARKER in str(messages[0].get("content") or "")

    def complete_with_context(self, messages, request_context):
        if self._is_summary(messages):
            self.summary_calls += 1
        else:
            self.turn_calls += 1
        reserve = getattr(request_context, "reserve_attempt", None)
        if callable(reserve):
            admitted = reserve()
            self.reserve_results.append(admitted)
            if not admitted:
                raise ModelRequestError(
                    "model request attempt budget exhausted",
                    kind=ModelErrorKind.BUDGET_EXCEEDED, retryable=False,
                    request_attempts=0)
        return ModelResponse(text="LLM SUMMARY" if self._is_summary(messages) else "done",
                             input_tokens=300, output_tokens=50)

    @staticmethod
    def format_tool_results(results):
        return ()


class _Tools:
    def execute(self, call):
        raise AssertionError("no tool call is expected")


def _runtime(model, **kwargs) -> AgentRuntime:
    runtime = AgentRuntime(
        model, _Tools(), [], context_window_tokens=4000,
        compact_budget_tokens=4000,
        auto_compact=LlmAutoCompactor(model.complete_with_context),
        **kwargs)
    runtime.messages = _history()
    return runtime


class CompactionBudgetTests(unittest.TestCase):
    def setUp(self):
        # The bytes→token calibration pool is process-wide; reset it so the
        # compaction trigger does not depend on which test ran before.
        reset_token_ratio()
        self.addCleanup(reset_token_ratio)

    def test_the_summary_request_is_admitted_by_the_run_budget(self):
        model = _CompactingModel()
        runtime = _runtime(model, max_request_attempts=5, max_model_tokens=50_000)

        result = runtime.run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(model.summary_calls, 1)
        # Summary plus the assistant turn are both provider requests.
        self.assertEqual(model.reserve_results, [True, True])
        self.assertEqual(result.request_attempts, 2)

    def test_summary_usage_is_counted_in_the_run_totals(self):
        model = _CompactingModel()
        runtime = _runtime(model, max_request_attempts=5, max_model_tokens=50_000)

        result = runtime.run()

        self.assertEqual(result.input_tokens, 600)
        self.assertEqual(result.output_tokens, 100)
        self.assertEqual(result.accounted_model_tokens, 700)
        self.assertTrue(result.usage_complete)

    def test_an_exhausted_attempt_budget_stops_the_summary_request(self):
        model = _CompactingModel()
        runtime = _runtime(model, max_request_attempts=0)

        result = runtime.run()

        self.assertEqual(model.summary_calls, 0)
        self.assertEqual(model.turn_calls, 0)
        self.assertEqual(result.status, RunStatus.BUDGET_EXCEEDED)

    def test_a_denied_reservation_does_not_invalidate_run_usage(self):
        class DenyingModel(_CompactingModel):
            def complete_with_context(self, messages, request_context):
                if self._is_summary(messages):
                    self.summary_calls += 1
                    raise ModelRequestError(
                        "model request attempt budget exhausted",
                        kind=ModelErrorKind.BUDGET_EXCEEDED, retryable=False,
                        request_attempts=0)
                return super().complete_with_context(messages, request_context)

        model = DenyingModel()
        runtime = _runtime(model, max_request_attempts=5, max_model_tokens=50_000)

        result = runtime.run()

        # The summary failed before any provider request, so the turn's own
        # usage must still count as complete.
        self.assertEqual(model.summary_calls, 1)
        self.assertTrue(result.usage_complete)
        self.assertEqual(result.input_tokens, 300)
        self.assertEqual(result.output_tokens, 50)

    def test_cancelling_during_the_summary_stops_the_run(self):
        class BlockingModel(_CompactingModel):
            def complete_with_context(self, messages, request_context):
                if self._is_summary(messages):
                    self.summary_calls += 1
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        if request_context.cancel_event.is_set():
                            raise RuntimeError("cancelled during summary")
                        time.sleep(0.01)
                return super().complete_with_context(messages, request_context)

        model = BlockingModel()
        cancel_event = threading.Event()
        runtime = _runtime(model, cancel_event=cancel_event)
        threading.Timer(0.2, cancel_event.set).start()

        result = runtime.run()

        self.assertEqual(model.summary_calls, 1)
        self.assertEqual(result.status, RunStatus.CANCELLED)

    def test_a_compaction_that_falls_back_keeps_the_run_alive(self):
        class FailingModel(_CompactingModel):
            def complete_with_context(self, messages, request_context):
                if self._is_summary(messages):
                    self.summary_calls += 1
                    raise RuntimeError("provider down")
                return super().complete_with_context(messages, request_context)

        model = FailingModel()
        runtime = _runtime(model, max_request_attempts=5, max_model_tokens=50_000)

        result = runtime.run()

        # The deterministic summary stays in place; the run still completes.
        self.assertEqual(model.summary_calls, 1)
        self.assertEqual(result.status, RunStatus.COMPLETED)


if __name__ == "__main__":
    unittest.main()
