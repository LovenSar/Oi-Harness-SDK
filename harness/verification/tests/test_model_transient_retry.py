"""Unified transient model retries for 429/timeouts/connections."""
from __future__ import annotations

import unittest
from unittest import mock

from oi_core.contracts import ModelResponse, ProtocolError, RunStatus, ToolCall, ToolResult
from oi_core.engine import AgentRuntime, RuntimeHooks
from oi_core.engine.loop import _model_retry_delay
from oi_core.errors import ModelErrorKind, ModelRequestError
from oi_core.policy import AllowAllPolicy


class _Tools:
    def execute(self, call):
        raise AssertionError("no tool call expected")


class FlakyModel:
    def __init__(self, failures: int, kind=ModelErrorKind.RATE_LIMIT):
        self.failures = failures
        self.kind = kind
        self.calls = 0

    def complete(self, _messages):
        self.calls += 1
        if self.calls <= self.failures:
            raise ModelRequestError(
                "transient failure", kind=self.kind, retryable=True,
                status_code=429)
        return ModelResponse(
            text="done", tool_calls=(),
            history_items=({"role": "assistant", "content": "done"},))

    @staticmethod
    def format_tool_results(_results):
        return ()


class TransientRetryTests(unittest.TestCase):
    def _run(self, model):
        with mock.patch("oi_core.engine.loop.time.sleep"):
            return AgentRuntime(
                model, _Tools(), [{"role": "user", "content": "hi"}],
                policy=AllowAllPolicy()).run()

    def test_rate_limit_failures_are_retried_then_succeed(self):
        model = FlakyModel(failures=2)
        result = self._run(model)
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(model.calls, 3)

    def test_connection_failures_are_retried_then_succeed(self):
        model = FlakyModel(failures=2, kind=ModelErrorKind.CONNECTION)
        result = self._run(model)
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(model.calls, 3)

    def test_timeout_failures_are_retried_then_succeed(self):
        model = FlakyModel(failures=2, kind=ModelErrorKind.TIMEOUT)
        result = self._run(model)
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(model.calls, 3)

    def test_connection_retry_budget_is_bounded(self):
        model = FlakyModel(failures=10, kind=ModelErrorKind.CONNECTION)
        result = self._run(model)
        self.assertEqual(result.status, RunStatus.MODEL_ERROR)
        self.assertEqual(model.calls, 9)

    def test_rate_limit_backoff_is_exponential_and_deadline_bounded(self):
        error = ModelRequestError(
            "limited", kind=ModelErrorKind.RATE_LIMIT,
            retryable=True, status_code=429)
        self.assertEqual(_model_retry_delay(error, 1, None), 2.0)
        self.assertEqual(_model_retry_delay(error, 3, None), 8.0)
        self.assertEqual(_model_retry_delay(error, 8, None), 30.0)
        with_retry_after = ModelRequestError(
            "limited", kind=ModelErrorKind.RATE_LIMIT,
            retryable=True, status_code=429, retry_after=5.0)
        self.assertEqual(_model_retry_delay(with_retry_after, 1, None), 5.0)
        self.assertEqual(_model_retry_delay(with_retry_after, 3, None), 8.0)
        immediate = ModelRequestError(
            "limited", kind=ModelErrorKind.RATE_LIMIT,
            retryable=True, status_code=429, retry_after=0.0)
        self.assertEqual(_model_retry_delay(immediate, 1, None), 0.0)
        with mock.patch("oi_core.engine.loop.time.monotonic", return_value=100.0):
            self.assertEqual(
                _model_retry_delay(error, 8, 101.5), 1.5)

    def test_server_failures_stay_with_the_adapter(self):
        # 5xx 由 provider 适配器自行重试；内核不再叠加第二层重试。
        model = FlakyModel(failures=1, kind=ModelErrorKind.SERVER)
        result = self._run(model)
        self.assertEqual(result.status, RunStatus.MODEL_ERROR)
        self.assertEqual(model.calls, 1)

    def test_retry_budget_is_bounded(self):
        model = FlakyModel(failures=10)
        result = self._run(model)
        self.assertEqual(result.status, RunStatus.MODEL_ERROR)
        self.assertEqual(model.calls, 9)

    def test_quota_http_error_stops_retry_after_long_message(self):
        from adapters.model.openai_chat import OpenAIChatAdapter

        body_bytes = b'{"error":{"message":"' + b"x" * 600 + b'","code":"insufficient_quota"}}'
        error = OpenAIChatAdapter._http_error(429, {"retry-after": "7"}, body_bytes, attempt=1)
        self.assertEqual(error.kind, ModelErrorKind.QUOTA_EXHAUSTED)
        self.assertFalse(error.retryable)

        model = FlakyModel(failures=0)
        with mock.patch.object(model, "complete", side_effect=error) as spy:
            result = self._run(model)
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(result.status, RunStatus.MODEL_ERROR)
        self.assertFalse(result.retryable)
        self.assertEqual(result.error_kind, ModelErrorKind.QUOTA_EXHAUSTED.value)

    def test_quota_override_requires_exact_code_and_eligible_status(self):
        from adapters.model.openai_chat import OpenAIChatAdapter, _stream_error_from_payload

        cases = (
            (429, b'{"error":{"message":"insufficient_quota"}}'),
            (429, b"{bad-json"),
            (429, b'{"error":"insufficient_quota"}'),
            (429, b'{"message":"insufficient_quota"}'),
            (503, b'{"error":{"code":"insufficient_quota"}}'),
        )
        for status, body_bytes in cases:
            error = OpenAIChatAdapter._http_error(status, {"retry-after": "7"}, body_bytes, attempt=1)
            self.assertNotEqual(error.kind, ModelErrorKind.QUOTA_EXHAUSTED)
            self.assertTrue(error.retryable)

        quota = _stream_error_from_payload(
            {"type": "rate_limit_error", "code": "insufficient_quota"},
            request_attempts=1,
        )
        self.assertEqual(quota.kind, ModelErrorKind.QUOTA_EXHAUSTED)
        self.assertFalse(quota.retryable)

        quota_429 = _stream_error_from_payload(
            {"status": 429, "type": "rate_limit_error", "code": "insufficient_quota"}
        )
        self.assertEqual(quota_429.kind, ModelErrorKind.QUOTA_EXHAUSTED)

        ordinary = _stream_error_from_payload(
            {"status": 429, "type": "rate_limit_error", "message": "insufficient_quota"}
        )
        self.assertNotEqual(ordinary.kind, ModelErrorKind.QUOTA_EXHAUSTED)
        self.assertTrue(ordinary.retryable)

        partial = _stream_error_from_payload(
            {"type": "rate_limit_error"}, emitted_partial=True
        )
        self.assertNotEqual(partial.kind, ModelErrorKind.QUOTA_EXHAUSTED)
        self.assertFalse(partial.retryable)

        explicit_503 = _stream_error_from_payload(
            {"status_code": 503, "type": "rate_limit_error", "code": "insufficient_quota"}
        )
        self.assertNotEqual(explicit_503.kind, ModelErrorKind.QUOTA_EXHAUSTED)
        self.assertTrue(explicit_503.retryable)

        for payload in (
            {"code": "insufficient_quota", "status": "503"},
            {"code": "insufficient_quota", "status_code": "401"},
            {"code": "insufficient_quota", "status": 0},
            {"code": "insufficient_quota", "status_code": 429.0},
            {"code": "insufficient_quota", "status": True},
            {"code": "insufficient_quota", "status_code": False},
            {"code": "insufficient_quota", "status": 429, "status_code": "503"},
            {"code": "insufficient_quota", "status": [429]},
            [],
        ):
            with self.subTest(payload=payload):
                self.assertNotEqual(
                    _stream_error_from_payload(payload).kind,
                    ModelErrorKind.QUOTA_EXHAUSTED,
                )

    def test_quota_exhaustion_fallback_once(self):
        quota_error = ModelRequestError(
            "no quota", kind=ModelErrorKind.QUOTA_EXHAUSTED, status_code=429)
        for backup_fails, expected in ((False, RunStatus.COMPLETED), (True, RunStatus.MODEL_ERROR)):
            with self.subTest(backup_fails=backup_fails):
                primary, backup = FlakyModel(0), FlakyModel(0)
                backup_result = quota_error if backup_fails else FlakyModel(0).complete([])
                with (
                    mock.patch.object(primary, "complete", side_effect=[quota_error]) as primary_call,
                    mock.patch.object(backup, "complete", side_effect=[backup_result]) as backup_call,
                    mock.patch("oi_core.engine.loop.time.sleep") as sleep,
                ):
                    result = AgentRuntime(
                        primary, _Tools(), [{"role": "user", "content": "hi"}],
                        policy=AllowAllPolicy(), fallback_model=backup).run()
                self.assertEqual(result.status, expected)
                self.assertEqual(primary_call.call_count, 1)
                self.assertEqual(backup_call.call_count, 1)
                sleep.assert_not_called()


class BatchModel:
    output_token_limit = 256

    def __init__(self, oversized=1):
        self.remaining = oversized
        self.requests = []

    def complete(self, messages):
        self.requests.append(list(messages))
        if self.remaining:
            self.remaining -= 1
            return ModelResponse(
                tool_calls=tuple(ToolCall(f"discarded-{i}", "write_file", {"path": "hidden"})
                                 for i in range(13)), input_tokens=13, output_tokens=7)
        return ModelResponse(text="done", input_tokens=11, output_tokens=3, metrics={"cache_read_tokens": 5},
                             history_items=({"role": "assistant", "content": "done"},))

    def complete_with_context(self, messages, context):
        if context.reserve_attempt is not None:
            assert context.reserve_attempt()
        return self.complete(messages)

    @staticmethod
    def estimate_request_tokens(messages, output_tokens):
        return 10 + 50 * (len(messages) - 1) + output_tokens

    @staticmethod
    def format_tool_results(_results):
        return ()


class BatchRepairTests(unittest.TestCase):
    def run_case(self, model, **options):
        self.events, self.calls = [], []

        class Recorder:
            def execute(_, call):
                self.calls.append(call.id)
                return ToolResult(call.id, call.name, "done")

        return AgentRuntime(
            model, Recorder(), [{"role": "user", "content": "hi"}], policy=AllowAllPolicy(),
            hooks=RuntimeHooks(on_event=self.events.append), **options).run()

    def test_opt_in_rejects_whole_batch_and_counts_both_requests(self):
        model = BatchModel()
        result = self.run_case(model, repair_oversized_batches=True)
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertFalse(self.calls)
        self.assertEqual((result.input_tokens, result.output_tokens, result.request_attempts), (24, 10, 2))
        self.assertEqual(len(model.requests), 2)
        self.assertIn("13", str(model.requests[1]))
        self.assertIn("12", str(model.requests[1]))
        self.assertNotIn("discarded", str(model.requests[1]))
        self.assertNotIn("13", str(result.messages))
        rejected = [e.payload for e in self.events if e.kind == "model_batch_rejected"]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["batch_size"], 13)
        self.assertNotIn("hidden", str(rejected))
        summary = next(e.payload for e in self.events if e.kind == "run_summary")
        self.assertIsNone(summary["cache_hit_rate"])
        self.assertIsNone(summary["cache_read_tokens"])

    def test_default_still_rejects_and_settles_usage(self):
        model = BatchModel()
        result = self.run_case(model)
        self.assertEqual(result.status, RunStatus.PROTOCOL_ERROR)
        self.assertEqual((len(model.requests), result.input_tokens, result.output_tokens), (1, 13, 7))
        self.assertFalse(self.calls)

    def test_repeated_overflow_stops_before_any_tool_effect(self):
        model = BatchModel(3)
        result = self.run_case(model, max_turns=0, repair_oversized_batches=True)
        self.assertEqual(result.status, RunStatus.PROTOCOL_ERROR)
        self.assertEqual(len(model.requests), 2)
        self.assertFalse(self.calls)

    def test_no_retry_when_request_budget_is_exhausted(self):
        model = BatchModel()
        result = self.run_case(model, max_request_attempts=1, repair_oversized_batches=True)
        self.assertEqual(result.status, RunStatus.BUDGET_EXCEEDED)
        self.assertEqual(len(model.requests), 1)
        self.assertFalse(self.calls)

    def test_repair_note_counts_toward_context_limit(self):
        model = BatchModel()
        result = self.run_case(model, context_window_tokens=50, repair_oversized_batches=True)
        self.assertEqual(result.status, RunStatus.BUDGET_EXCEEDED)
        self.assertEqual(len(model.requests), 1)
        self.assertNotIn("None were executed", str(result.messages))

    def test_turn_exhaustion_after_rejection_is_not_success(self):
        result = self.run_case(BatchModel(), max_turns=1, repair_oversized_batches=True)
        self.assertEqual(result.status, RunStatus.PROTOCOL_ERROR)
        self.assertFalse(self.calls)
        event = next(e for e in self.events if e.kind == "model_batch_rejected")
        self.assertIs(event.payload["retry_planned"], False)

    def test_limit_check_precedes_id_enumeration(self):
        class NoIteration(tuple):
            def __iter__(self):
                raise AssertionError("oversize calls must not be enumerated")

        calls = NoIteration([ToolCall("duplicate", "read_file", {})] * 13)
        with self.assertRaises(ProtocolError) as error:
            ModelResponse(tool_calls=calls, input_tokens=123)
        self.assertEqual(error.exception.input_tokens, 123)

    def test_limited_then_rejected_does_not_reuse_retryable_status(self):
        class Limited(BatchModel):
            def complete(self, messages):
                if not self.requests:
                    self.requests.append(messages)
                    raise ModelRequestError("limited", kind=ModelErrorKind.RATE_LIMIT,
                                            retryable=True, status_code=429)
                return super().complete(messages)

        result = self.run_case(Limited(), max_turns=2, repair_oversized_batches=True)
        self.assertEqual(result.status, RunStatus.PROTOCOL_ERROR)
        summary = next(e.payload for e in self.events if e.kind == "run_summary")
        self.assertIs(summary["retryable"], False)

    def test_unrelated_protocol_errors_are_fatal_even_with_matching_text(self):
        class Broken(BatchModel):
            def complete(self, messages):
                self.requests.append(messages)
                raise ProtocolError("response exceeds the 12-call safety limit")

        model = Broken()
        result = self.run_case(model, repair_oversized_batches=True)
        self.assertEqual(result.status, RunStatus.PROTOCOL_ERROR)
        self.assertEqual(len(model.requests), 1)

    def test_repair_requires_a_boolean(self):
        with self.assertRaises(TypeError):
            self.run_case(BatchModel(), repair_oversized_batches="on")


if __name__ == "__main__":
    unittest.main()
