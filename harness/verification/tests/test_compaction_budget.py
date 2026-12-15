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

from oi_core.budget import record_provider_tokens, reset_token_ratio, token_ratio
from oi_core.context import LlmAutoCompactor, SUMMARY_PREFIX
from oi_core.contracts import ModelResponse, RunStatus, ToolCall
from oi_core.engine.loop import _RunTotals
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

    def test_cancelling_during_the_summary_stops_without_a_followup_request(self):
        class BlockingModel(_CompactingModel):
            def complete_with_context(self, messages, request_context):
                if self._is_summary(messages):
                    self.summary_calls += 1
                    reserve = request_context.reserve_attempt
                    if not reserve():
                        raise ModelRequestError(
                            "attempt budget exhausted",
                            kind=ModelErrorKind.BUDGET_EXCEEDED,
                            request_attempts=0)
                    self.provider_started = True
                    request_context.cancel_event.wait(timeout=2.0)
                    raise ModelRequestError(
                        "cancelled during summary", kind=ModelErrorKind.UNKNOWN,
                        request_attempts=1)
                return super().complete_with_context(messages, request_context)

        model = BlockingModel()
        cancel_event = threading.Event()
        runtime = _runtime(model, cancel_event=cancel_event)
        cancel_timer = threading.Timer(0.05, cancel_event.set)
        cancel_timer.start()
        self.addCleanup(cancel_timer.cancel)

        result = runtime.run()

        self.assertEqual(model.summary_calls, 1)
        self.assertTrue(model.provider_started)
        self.assertEqual(model.turn_calls, 0)
        self.assertEqual(result.status, RunStatus.CANCELLED)
        self.assertEqual(result.request_attempts, 1)
        self.assertFalse(result.usage_complete)

    def test_cancellation_before_the_first_attempt_keeps_usage_complete(self):
        class PreAttemptCancelModel(_CompactingModel):
            def complete_with_context(self, messages, request_context):
                if self._is_summary(messages):
                    self.summary_calls += 1
                    request_context.cancel_event.set()
                    raise ModelRequestError(
                        "cancelled before dispatch", kind=ModelErrorKind.UNKNOWN,
                        request_attempts=0)
                return super().complete_with_context(messages, request_context)

        model = PreAttemptCancelModel()
        cancel_event = threading.Event()
        runtime = _runtime(model, cancel_event=cancel_event)

        result = runtime.run()

        self.assertEqual(result.status, RunStatus.CANCELLED)
        self.assertEqual(result.request_attempts, 0)
        self.assertEqual(model.turn_calls, 0)
        self.assertTrue(result.usage_complete)
        self.assertEqual(result.input_tokens, 0)
        self.assertEqual(result.output_tokens, 0)

    def test_late_attempt_reservation_is_denied_after_cancel_or_deadline(self):
        class LateReserveModel(_CompactingModel):
            def __init__(self, stop_kind):
                super().__init__()
                self.stop_kind = stop_kind
                self.provider_dispatches = 0

            def complete_with_context(self, messages, request_context):
                if self._is_summary(messages):
                    self.summary_calls += 1
                    if self.stop_kind == "cancel":
                        request_context.cancel_event.set()
                    admitted = request_context.reserve_attempt()
                    self.reserve_results.append(admitted)
                    if admitted:
                        self.provider_dispatches += 1
                        return ModelResponse(text="LLM SUMMARY", input_tokens=3,
                                             output_tokens=1)
                    raise ModelRequestError(
                        "stop gate denied a late attempt",
                        kind=ModelErrorKind.BUDGET_EXCEEDED,
                        retryable=False, request_attempts=0)
                return super().complete_with_context(messages, request_context)

        for stop_kind in ("cancel", "deadline"):
            with self.subTest(stop_kind=stop_kind):
                model = LateReserveModel(stop_kind)
                options = ({"deadline": time.monotonic() + 60}
                           if stop_kind == "deadline" else {})
                runtime = _runtime(
                    model, max_request_attempts=3, max_model_tokens=50_000,
                    **options)
                if stop_kind == "deadline":
                    # Deterministically model a deadline arriving after the
                    # initial check and before the adapter requests admission.
                    stop_statuses = iter((None, RunStatus.DEADLINE_EXCEEDED,
                                          RunStatus.DEADLINE_EXCEEDED))
                    runtime._stop_status = lambda: next(stop_statuses)
                totals = _RunTotals()
                runtime._active_run_totals = totals

                with self.assertRaises(ModelRequestError):
                    runtime._complete_compaction_model(
                        [{"role": "user", "content": SUMMARY_MARKER}],
                        summary_chars=15)

                self.assertEqual(model.reserve_results, [False])
                self.assertEqual(model.provider_dispatches, 0)
                self.assertEqual(runtime.request_budget.attempts_used, 0)
                self.assertEqual(runtime.request_budget.tokens_used, 0)
                self.assertEqual(runtime.request_budget.tokens_reserved, 0)
                self.assertEqual(totals.request_attempts, 0)
                self.assertTrue(totals.input_usage_complete)
                self.assertTrue(totals.output_usage_complete)

    def test_deadline_during_a_successful_summary_stops_before_the_turn_request(self):
        class DeadlineModel(_CompactingModel):
            def complete_with_context(self, messages, request_context):
                if self._is_summary(messages):
                    self.summary_calls += 1
                    admitted = request_context.reserve_attempt()
                    self.reserve_results.append(admitted)
                    if not admitted:
                        raise ModelRequestError(
                            "attempt budget exhausted",
                            kind=ModelErrorKind.BUDGET_EXCEEDED,
                            request_attempts=0)
                    self.assert_deadline = request_context.deadline
                    while (self.assert_deadline is not None
                           and time.monotonic() < self.assert_deadline + 0.01):
                        time.sleep(0.002)
                    # The provider admitted the request before the deadline and
                    # reports its usage after the deadline has expired.
                    return ModelResponse(text="LLM SUMMARY", input_tokens=300,
                                         output_tokens=50)
                return super().complete_with_context(messages, request_context)

        model = DeadlineModel()
        deadline = time.monotonic() + 0.05
        runtime = _runtime(model, deadline=deadline)

        result = runtime.run()

        self.assertEqual(model.summary_calls, 1)
        self.assertEqual(model.reserve_results, [True])
        self.assertEqual(model.turn_calls, 0)
        self.assertEqual(result.status, RunStatus.DEADLINE_EXCEEDED)
        self.assertEqual(result.request_attempts, 1)
        self.assertTrue(result.usage_complete)
        self.assertEqual(result.input_tokens, 300)
        self.assertEqual(result.output_tokens, 50)

    def test_single_failure_usage_is_preserved_when_error_reports_it(self):
        class FailureWithUsageModel(_CompactingModel):
            def complete_with_context(self, messages, request_context):
                if self._is_summary(messages):
                    self.summary_calls += 1
                    if not request_context.reserve_attempt():
                        raise ModelRequestError(
                            "attempt budget exhausted",
                            kind=ModelErrorKind.BUDGET_EXCEEDED,
                            request_attempts=0)
                    raise ModelRequestError(
                        "provider failed after reporting usage",
                        kind=ModelErrorKind.SERVER, retryable=False,
                        request_attempts=1, input_tokens=4, output_tokens=1)
                return super().complete_with_context(messages, request_context)

        model = FailureWithUsageModel()
        runtime = _runtime(model, max_request_attempts=2,
                           max_model_tokens=50_000)
        totals = _RunTotals()
        runtime._active_run_totals = totals

        with self.assertRaises(ModelRequestError):
            runtime._complete_compaction_model(
                [{"role": "user", "content": SUMMARY_MARKER}], summary_chars=15)

        self.assertEqual(runtime.request_budget.attempts_used, 1)
        self.assertEqual(runtime.request_budget.tokens_used, 5)
        self.assertEqual(runtime.request_budget.tokens_reserved, 0)
        self.assertEqual(totals.request_attempts, 1)
        self.assertEqual(totals.input_tokens, 4)
        self.assertEqual(totals.output_tokens, 1)
        self.assertTrue(totals.input_usage_complete)
        self.assertTrue(totals.output_usage_complete)

    def test_compaction_budget_cancel_matrix_survives_128_iterations(self):
        modes = (
            "success", "empty", "tool_call", "failure", "retry",
            "retry_failure", "cancel_before", "cancel_after", "success_repeat",
        )
        token_limits = (0, 11, 12, 24)
        observed = set()

        class BoundaryModel:
            output_token_limit = 5

            def __init__(self, mode):
                self.mode = mode
                self.provider_dispatches = 0

            @staticmethod
            def estimate_request_tokens(_messages, max_output_tokens=0):
                return 7 + max_output_tokens

            def complete(self, _messages):
                return ModelResponse(text="done", input_tokens=2, output_tokens=1)

            def complete_with_context(self, _messages, request_context):
                if self.mode == "cancel_before":
                    request_context.cancel_event.set()
                    raise ModelRequestError(
                        "cancelled before attempt", kind=ModelErrorKind.UNKNOWN,
                        request_attempts=0)
                reserve = request_context.reserve_attempt
                if not reserve():
                    raise ModelRequestError(
                        "attempt or token budget exhausted",
                        kind=ModelErrorKind.BUDGET_EXCEEDED,
                        request_attempts=0)
                if self.mode == "cancel_after":
                    request_context.cancel_event.set()
                    raise ModelRequestError(
                        "cancelled after reservation", kind=ModelErrorKind.UNKNOWN,
                        request_attempts=0)
                self.provider_dispatches += 1
                if self.mode == "failure":
                    raise ModelRequestError(
                        "provider failed without usage", kind=ModelErrorKind.SERVER,
                        retryable=True, request_attempts=1)
                if self.mode in {"retry", "retry_failure"}:
                    if not reserve():
                        raise ModelRequestError(
                            "retry attempt budget exhausted",
                            kind=ModelErrorKind.BUDGET_EXCEEDED,
                            request_attempts=1)
                    self.provider_dispatches += 1
                    if self.mode == "retry_failure":
                        raise ModelRequestError(
                            "retry failed with only final-attempt usage",
                            kind=ModelErrorKind.SERVER, retryable=True,
                            request_attempts=1, input_tokens=2, output_tokens=1)
                calls = ((ToolCall("summary-call", "bash", {}),)
                         if self.mode == "tool_call" else ())
                text = "" if self.mode in {"empty", "tool_call"} else "summary"
                return ModelResponse(text=text, tool_calls=calls,
                                     input_tokens=2, output_tokens=1)

            @staticmethod
            def format_tool_results(_results):
                return ()

        for iteration in range(128):
            mode = modes[iteration % len(modes)]
            attempt_limit = (iteration // len(modes)) % 3
            token_limit = token_limits[
                (iteration // (len(modes) * 3)) % len(token_limits)]
            observed.add((mode, attempt_limit, token_limit))
            with self.subTest(iteration=iteration, mode=mode,
                              attempts=attempt_limit, tokens=token_limit):
                model = BoundaryModel(mode)
                cancel_event = threading.Event()
                runtime = _runtime(
                    model, cancel_event=cancel_event,
                    max_request_attempts=attempt_limit,
                    max_model_tokens=token_limit)
                totals = _RunTotals()
                runtime._active_run_totals = totals
                budget = runtime.request_budget
                settle_calls = []
                settle = budget.settle_request

                def counted_settle(input_tokens, output_tokens):
                    settle_calls.append((input_tokens, output_tokens))
                    return settle(input_tokens, output_tokens)

                budget.settle_request = counted_settle
                try:
                    runtime._complete_compaction_model(
                        [{"role": "user", "content": "summary"}],
                        summary_chars=15)
                except ModelRequestError:
                    pass

                self.assertLessEqual(budget.attempts_used, attempt_limit)
                self.assertLessEqual(budget.tokens_used, token_limit)
                self.assertEqual(budget.tokens_reserved, 0)
                self.assertEqual(len(settle_calls), 1)
                self.assertEqual(totals.request_attempts, budget.attempts_used)
                self.assertLessEqual(model.provider_dispatches,
                                     budget.attempts_used)
                if mode == "retry" and budget.attempts_used == 2:
                    self.assertEqual(budget.tokens_used, 24)
                    self.assertFalse(totals.input_usage_complete)
                    self.assertFalse(totals.output_usage_complete)
                if mode == "failure" and budget.attempts_used == 1:
                    self.assertEqual(budget.tokens_used, 12)
                    self.assertFalse(totals.input_usage_complete)
                    self.assertFalse(totals.output_usage_complete)
                if mode == "retry_failure" and budget.attempts_used == 2:
                    self.assertEqual(budget.tokens_used, 24)
                    self.assertFalse(totals.input_usage_complete)
                    self.assertFalse(totals.output_usage_complete)
                if mode == "cancel_after" and budget.attempts_used == 1:
                    self.assertEqual(budget.tokens_used, 12)
                    self.assertFalse(totals.input_usage_complete)
                    self.assertFalse(totals.output_usage_complete)
                if mode == "cancel_before" and budget.attempts_used == 0:
                    self.assertTrue(totals.input_usage_complete)
                    self.assertTrue(totals.output_usage_complete)

        self.assertEqual(len(observed), 108)

    def test_compaction_does_not_change_the_shared_token_calibration(self):
        model = _CompactingModel()
        runtime = _runtime(model, max_model_tokens=50_000)
        runtime._active_run_totals = _RunTotals()
        self.assertTrue(record_provider_tokens(100, 50))
        before = token_ratio()

        runtime._complete_compaction_model(
            [{"role": "user", "content": "summary"}], summary_chars=15)

        self.assertEqual(token_ratio(), before)

    def test_tool_call_and_empty_summary_responses_use_the_deterministic_fold(self):
        responses = (
            ModelResponse(text="", tool_calls=(ToolCall("call-1", "bash", {}),),
                          input_tokens=4, output_tokens=0),
            ModelResponse(text="", input_tokens=4, output_tokens=0),
        )
        for response in responses:
            with self.subTest(tool_calls=bool(response.tool_calls)):
                class NoSummaryTextModel(_CompactingModel):
                    def complete_with_context(self, messages, request_context):
                        if self._is_summary(messages):
                            self.summary_calls += 1
                            if not request_context.reserve_attempt():
                                raise ModelRequestError(
                                    "attempt budget exhausted",
                                    kind=ModelErrorKind.BUDGET_EXCEEDED,
                                    request_attempts=0)
                            return response
                        return super().complete_with_context(messages, request_context)

                model = NoSummaryTextModel()
                result = _runtime(
                    model, max_request_attempts=5,
                    max_model_tokens=50_000).run()

                summaries = [str(message.get("content") or "")
                             for message in result.messages
                             if str(message.get("content") or "").startswith(
                                 SUMMARY_PREFIX)]
                self.assertEqual(result.status, RunStatus.COMPLETED)
                self.assertEqual(result.request_attempts, 2)
                self.assertTrue(result.usage_complete)
                self.assertEqual(model.summary_calls, 1)
                self.assertTrue(summaries)
                self.assertNotIn("LLM SUMMARY", summaries[0])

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
