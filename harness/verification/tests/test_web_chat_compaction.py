"""Web chat must fold history with the model, not with a fixed template.

The web chat speaks a native tool protocol, so a compaction request that still
advertises the tool schema can come back as a tool call instead of a summary.
These tests lock both halves of the contract: the summary goes through the
model, and the summary request carries no tool schema.
"""
from __future__ import annotations

import json
import threading
import unittest
from unittest import mock

from oi_core.context import CompactionError, SUMMARY_PREFIX, LlmAutoCompactor
from oi_core.contracts import ModelRequestContext, ModelResponse
from oi_core.engine.loop import _RunTotals
from oi_core.engine.runtime import AgentRuntime
from harness.tools.web_chat.anthropic_adapter import AnthropicMessagesAdapter
from harness.tools.web_chat.model import OpenAIChatAdapter


class _RecordingAdapter(OpenAIChatAdapter):
    """Captures the payloads the adapter would send."""

    def __init__(self) -> None:
        super().__init__(stream=False, base_url="http://unused", model="fake")
        self.payloads: list[dict] = []

    def _post(self, payload, cancel_event=None, attempt_guard=None):
        self.payloads.append(payload)
        return {
            "choices": [{"message": {"content": "MODEL SUMMARY"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 5},
        }


class CompactionToolSchemaTests(unittest.TestCase):
    def test_a_summary_request_carries_no_tool_schema(self):
        adapter = _RecordingAdapter()
        adapter.tool_schemas = [{
            "type": "function",
            "function": {"name": "bash", "description": "run a command",
                         "parameters": {"type": "object", "properties": {}}},
        }]

        compactor = LlmAutoCompactor(
            adapter.complete,
            complete_with_context=adapter.complete_with_context)
        compactor(
            [{"role": "user", "content": "x" * 400} for _ in range(30)],
            estimate_input_tokens=lambda _rows: 900,
            context_window_tokens=1_000,
            compact_ratio=0.5,
            summary_chars=400,
            keep_recent=4,
        )

        self.assertEqual(len(adapter.payloads), 1)
        payload = adapter.payloads[0]
        self.assertNotIn("tools", payload)
        self.assertNotIn("tool_choice", payload)

    def test_a_normal_request_still_carries_the_tool_schema(self):
        adapter = _RecordingAdapter()
        adapter.tool_schemas = [{
            "type": "function",
            "function": {"name": "bash", "description": "run a command",
                         "parameters": {"type": "object", "properties": {}}},
        }]

        adapter.complete_with_context(
            [{"role": "user", "content": "run it"}],
            _context(allow_tool_calls=True))

        self.assertEqual(len(adapter.payloads), 1)
        self.assertIn("tools", adapter.payloads[0])
        self.assertEqual(adapter.payloads[0]["tool_choice"], "auto")

    def test_the_summary_request_is_answered_with_text(self):
        adapter = _RecordingAdapter()
        adapter.tool_schemas = [{
            "type": "function",
            "function": {"name": "bash", "description": "run a command",
                         "parameters": {"type": "object", "properties": {}}},
        }]

        compactor = LlmAutoCompactor(
            adapter.complete,
            complete_with_context=adapter.complete_with_context)
        compacted, did, provenance = compactor(
            [{"role": "user", "content": "x" * 400} for _ in range(30)],
            estimate_input_tokens=lambda _rows: 900,
            context_window_tokens=1_000,
            compact_ratio=0.5,
            summary_chars=400,
            keep_recent=4,
        )

        self.assertTrue(did)
        self.assertEqual(provenance["summary_source"], "llm")
        summaries = [str(message.get("content") or "") for message in compacted
                     if str(message.get("content") or "").startswith(
                         SUMMARY_PREFIX)]
        self.assertTrue(summaries)
        self.assertIn("MODEL SUMMARY", summaries[0])


def _context(*, allow_tool_calls: bool):
    from oi_core.contracts import ModelRequestContext

    class _Event:
        def is_set(self):
            return False

    return ModelRequestContext(_Event(), None, None, 512,
                               allow_tool_calls=allow_tool_calls)


class ModelRequestContextToolTests(unittest.TestCase):
    def test_the_tool_gate_defaults_to_allowed(self):
        self.assertTrue(_context(allow_tool_calls=True).allow_tool_calls)

    def test_a_non_boolean_tool_gate_is_rejected(self):
        from oi_core.contracts import ModelRequestContext, ProtocolError

        class _Event:
            def is_set(self):
                return False

        with self.assertRaises(ProtocolError):
            ModelRequestContext(_Event(), None, None, 512,
                                allow_tool_calls="no")


class ContextualCompactionCancellationTests(unittest.TestCase):
    def test_provider_failure_after_cancel_is_not_swallowed_as_fallback(self):
        cancelled = False

        def fail_after_cancel(_messages, _context):
            nonlocal cancelled
            cancelled = True
            raise RuntimeError("provider stopped")

        compactor = LlmAutoCompactor(
            lambda _messages: "unused",
            complete_with_context=fail_after_cancel)
        with self.assertRaises(CompactionError):
            compactor(
                [{"role": "user", "content": "x" * 400} for _ in range(30)],
                estimate_input_tokens=lambda _rows: 900,
                context_window_tokens=1_000,
                compact_ratio=0.5,
                summary_chars=400,
                keep_recent=4,
                should_cancel=lambda: cancelled,
            )


class AnthropicCompactionToolSchemaTests(unittest.TestCase):
    def test_anthropic_summary_omits_tools_and_normal_requests_keep_them(self):
        class RecordingAnthropicAdapter(AnthropicMessagesAdapter):
            def __init__(self):
                super().__init__(stream=False, base_url="http://unused/v1",
                                 model="fake")
                self.payloads = []

            def _post(self, payload, cancel_event=None, attempt_guard=None):
                self.payloads.append(dict(payload))
                return {
                    "content": [{"type": "text", "text": "MODEL SUMMARY"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 20, "output_tokens": 5},
                }

        adapter = RecordingAnthropicAdapter()
        adapter.tool_schemas = [{
            "type": "function",
            "function": {"name": "bash", "description": "run",
                          "parameters": {"type": "object", "properties": {}}},
        }]
        compactor = LlmAutoCompactor(
            adapter.complete,
            complete_with_context=adapter.complete_with_context)
        compactor(
            [{"role": "user", "content": "x" * 400} for _ in range(30)],
            estimate_input_tokens=lambda _rows: 900,
            context_window_tokens=1_000,
            compact_ratio=0.5,
            summary_chars=400,
            keep_recent=4,
        )

        self.assertEqual(len(adapter.payloads), 1)
        self.assertNotIn("tools", adapter.payloads[0])

        adapter.complete_with_context(
            [{"role": "user", "content": "run it"}],
            _context(allow_tool_calls=True))
        self.assertIn("tools", adapter.payloads[1])


class CompactionRetryBudgetTests(unittest.TestCase):
    def test_each_openai_retry_is_budgeted_and_unknown_earlier_usage_stays_unknown(self):
        adapter = OpenAIChatAdapter(
            stream=False, base_url="http://unused/v1", model="fake",
            max_output_tokens=5)
        adapter.max_attempts = 2
        adapter.estimate_request_tokens = (
            lambda _messages, max_output_tokens=0: 7 + max_output_tokens)
        calls = 0
        success_body = {
            "choices": [{"message": {"content": "MODEL SUMMARY"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        }

        def fake_request_bytes(_method, _url, **_kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return 503, {}, b"temporary failure"
            return 200, {}, json.dumps(success_body).encode("utf-8")

        class NoTools:
            @staticmethod
            def execute(_call):
                raise AssertionError("no tool calls are expected")

        runtime = AgentRuntime(
            adapter, NoTools(), [], context_window_tokens=4_000,
            compact_budget_tokens=4_000,
            max_request_attempts=2, max_model_tokens=24,
            auto_compact=LlmAutoCompactor(
                adapter.complete,
                complete_with_context=adapter.complete_with_context))
        runtime._active_run_totals = _RunTotals()

        with mock.patch("harness.tools.web_chat.model.request_bytes",
                        side_effect=fake_request_bytes), \
                mock.patch("harness.tools.web_chat.model._sleep_with_cancel"):
            response = runtime._complete_compaction_model(
                [{"role": "user", "content": "summary"}], summary_chars=15)

        self.assertEqual(response.text, "MODEL SUMMARY")
        self.assertEqual(calls, 2)
        self.assertEqual(runtime.request_budget.attempts_used, 2)
        self.assertEqual(runtime.request_budget.tokens_used, 24)
        self.assertEqual(runtime.request_budget.tokens_reserved, 0)
        self.assertEqual(runtime._active_run_totals.request_attempts, 2)
        self.assertFalse(runtime._active_run_totals.input_usage_complete)
        self.assertFalse(runtime._active_run_totals.output_usage_complete)

    def _empty_reply_runtime(self):
        adapter = OpenAIChatAdapter(
            stream=False, base_url="http://unused/v1", model="fake",
            max_output_tokens=5)
        adapter.max_attempts = 2
        adapter.estimate_request_tokens = (
            lambda _messages, max_output_tokens=0: 7 + max_output_tokens)
        runtime = AgentRuntime(
            adapter, mock.Mock(), [], context_window_tokens=4_000,
            compact_budget_tokens=4_000, max_request_attempts=2,
            max_model_tokens=24,
            auto_compact=LlmAutoCompactor(
                adapter.complete,
                complete_with_context=adapter.complete_with_context))
        runtime._active_run_totals = _RunTotals()
        return runtime

    def test_empty_reply_retry_settles_only_known_usage(self):
        for scale in (1, 0):
            with self.subTest(scale=scale):
                def answer(text, n, cached):
                    body = {
                        "choices": [{"message": {"content": text},
                                     "finish_reason": "stop"}],
                        "usage": {
                            "prompt_tokens": n * scale,
                            "completion_tokens": scale,
                            "prompt_tokens_details": {
                                "cached_tokens": cached * scale},
                        },
                    }
                    return 200, {}, json.dumps(body).encode("utf-8")

                runtime = self._empty_reply_runtime()
                with mock.patch(
                    "harness.tools.web_chat.model.request_bytes",
                    side_effect=[
                        answer("", 3, 1), answer("MODEL SUMMARY", 4, 2)],
                ) as request, mock.patch(
                    "harness.tools.web_chat.model._sleep_with_cancel"
                ):
                    response = runtime._complete_compaction_model(
                        [{"role": "user", "content": "summary"}],
                        summary_chars=15)

                self.assertEqual(response.text, "MODEL SUMMARY")
                self.assertEqual(request.call_count, 2)
                self.assertEqual(response.request_attempts, 2)
                self.assertEqual(response.metrics["usage_covered_attempts"], 2)
                self.assertEqual(response.input_tokens, 7 * scale)
                self.assertEqual(response.output_tokens, 2 * scale)
                self.assertEqual(response.metrics["cache_read_tokens"], 3 * scale)
                self.assertEqual(
                    response.metrics["last_request_input_tokens"], 4 * scale)
                self.assertEqual(runtime.request_budget.attempts_used, 2)
                self.assertEqual(runtime.request_budget.tokens_used, 9 * scale)
                self.assertEqual(runtime.request_budget.tokens_reserved, 0)
                self.assertEqual(runtime._active_run_totals.input_tokens, 7 * scale)
                self.assertEqual(runtime._active_run_totals.output_tokens, 2 * scale)
                self.assertTrue(runtime._active_run_totals.input_usage_complete)
                self.assertTrue(runtime._active_run_totals.output_usage_complete)

    def test_empty_reply_float_coverage_is_unknown(self):
        def mock_complete(messages, context):
            self.assertTrue(context.reserve_attempt())
            self.assertTrue(context.reserve_attempt())
            return ModelResponse(
                text="MODEL SUMMARY", request_attempts=2, input_tokens=7,
                output_tokens=2, metrics={"usage_covered_attempts": 2.0})

        runtime = self._empty_reply_runtime()
        with mock.patch.object(
            runtime.model, "complete_with_context", side_effect=mock_complete
        ):
            response = runtime._complete_compaction_model(
                [{"role": "user", "content": "summary"}], summary_chars=15)

        self.assertEqual(response.text, "MODEL SUMMARY")
        self.assertEqual(response.request_attempts, 2)
        self.assertEqual(runtime.request_budget.attempts_used, 2)
        self.assertEqual(runtime.request_budget.tokens_used, 24)
        self.assertEqual(runtime.request_budget.tokens_reserved, 0)
        self.assertEqual(runtime._active_run_totals.request_attempts, 2)
        self.assertFalse(runtime._active_run_totals.input_usage_complete)
        self.assertFalse(runtime._active_run_totals.output_usage_complete)

if __name__ == "__main__":
    unittest.main()
