"""Web adapters retry retryable HTTP statuses before surfacing the failure."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest import mock

from harness.tools.web_chat.anthropic_adapter import AnthropicMessagesAdapter
from harness.tools.web_chat.model import OpenAIChatAdapter
from oi_core.errors import ModelErrorKind, ModelRequestError


def _ok_reply(body: dict, headers: dict | None = None) -> tuple[int, dict, bytes]:
    return 200, (headers or {"content-type": "application/json"}), json.dumps(body).encode("utf-8")


def _http_error(status: int, retry_after: str | None = None) -> tuple[int, dict, bytes]:
    headers = {"content-type": "application/json"}
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return status, headers, b"upstream busy"


class WebRetryTests(unittest.TestCase):
    def _adapter(self, retries: int = 3) -> OpenAIChatAdapter:
        adapter = OpenAIChatAdapter(base_url="http://example/v1", model="m",
                                    api_key="k", timeout=1, stream=False)
        adapter.retries = retries
        return adapter

    def test_503_is_retried_then_succeeds(self):
        with mock.patch("harness.tools.web_chat.model._sleep_with_cancel"), \
                mock.patch("harness.tools.web_chat.model.request_bytes") as req:
            req.side_effect = [_http_error(503), _ok_reply({"ok": True})]
            body = self._adapter()._post({"model": "m"})
        self.assertEqual(body, {"ok": True})
        self.assertEqual(req.call_count, 2)

    def test_retry_usage_is_unknown_for_single_returned_reply(self):
        from oi_core.contracts import ModelRequestContext
        from oi_core.context import provider_input_tokens

        adapter = OpenAIChatAdapter(base_url="http://unused/v1", model="m", stream=False, max_attempts=2)
        body = {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 1, "prompt_tokens_details": {"cached_tokens": 2}},
        }
        with mock.patch("harness.tools.web_chat.model._sleep_with_cancel"), mock.patch(
            "harness.tools.web_chat.model.request_bytes"
        ) as requests:
            for direct in (False, True):
                with self.subTest(direct=direct):
                    requests.reset_mock()
                    requests.side_effect = [_http_error(503), _ok_reply(body)]
                    messages = [{"role": "user", "content": "hi"}]
                    if direct:
                        response = adapter.complete(messages)
                    else:
                        response = adapter.complete_with_context(
                            messages, ModelRequestContext(None, lambda: True)
                        )
                    self.assertEqual(requests.call_count, 2)
                    self.assertEqual(response.text, "ok")
                    self.assertEqual(response.request_attempts, 2)
                    self.assertIsNone(response.input_tokens)
                    self.assertIsNone(response.output_tokens)
                    self.assertNotIn("cache_read_tokens", response.metrics)
                    self.assertNotIn("usage_covered_attempts", response.metrics)
                    self.assertEqual(provider_input_tokens(response), 5)

    def test_retried_tool_batch_limit_has_unknown_usage(self):
        from oi_core.contracts import MAX_CALLS_PER_RESPONSE, ModelRequestContext, ToolBatchLimitError

        adapter = OpenAIChatAdapter(base_url="http://unused/v1", model="m", stream=False, max_attempts=2)
        body = {
            "choices": [{
                "message": {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": f"call-{index}",
                            "type": "function",
                            "function": {"name": "read_file", "arguments": "{}"},
                        }
                        for index in range(MAX_CALLS_PER_RESPONSE + 1)
                    ],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {"prompt_tokens": 5, "completion_tokens": 1},
        }
        with mock.patch("harness.tools.web_chat.model._sleep_with_cancel"), mock.patch(
            "harness.tools.web_chat.model.request_bytes"
        ) as requests:
            for direct in (False, True):
                for attempts, expected in [(1, (5, 1)), (2, (None, None))]:
                    with self.subTest(direct=direct, attempts=attempts):
                        requests.reset_mock()
                        requests.side_effect = [_http_error(503)] * (attempts - 1) + [_ok_reply(body)]
                        messages = [{"role": "user", "content": "hi"}]
                        with self.assertRaises(ToolBatchLimitError) as caught:
                            if direct:
                                adapter.complete(messages)
                            else:
                                adapter.complete_with_context(
                                    messages, ModelRequestContext(None, lambda: True)
                                )
                        exc = caught.exception
                        self.assertEqual(requests.call_count, attempts)
                        self.assertEqual(exc.count, MAX_CALLS_PER_RESPONSE + 1)
                        self.assertEqual(exc.request_attempts, attempts)
                        self.assertEqual((exc.input_tokens, exc.output_tokens), expected)

    def test_direct_single_success_and_empty_response_do_not_retry(self):
        adapter = OpenAIChatAdapter(base_url="http://unused/v1", model="m", stream=False, max_attempts=2)
        for content, usage in (
            ("ok", {"prompt_tokens": 5, "completion_tokens": 1, "prompt_tokens_details": {"cached_tokens": 2}}),
            ("", {}),
        ):
            body = {"choices": [{"message": {"content": content}, "finish_reason": "stop"}], "usage": usage}
            with self.subTest(content=content), mock.patch(
                "harness.tools.web_chat.model.request_bytes"
            ) as requests:
                requests.return_value = _ok_reply(body)
                response = adapter.complete([{"role": "user", "content": "hi"}])
                self.assertEqual(requests.call_count, 1)
                self.assertEqual(response.request_attempts, 1)
                self.assertEqual(response.text, content)
                if content:
                    self.assertEqual((response.input_tokens, response.output_tokens), (5, 1))
                    self.assertEqual(response.metrics["cache_read_tokens"], 2)

    def test_429_is_returned_to_the_core_with_retry_after(self):
        with mock.patch("harness.tools.web_chat.model.request_bytes") as req:
            req.side_effect = [_http_error(429, "2")]
            with self.assertRaises(ModelRequestError) as raised:
                self._adapter()._post({"model": "m"})
        self.assertEqual(req.call_count, 1)
        self.assertEqual(raised.exception.kind, ModelErrorKind.RATE_LIMIT)
        self.assertEqual(raised.exception.retry_after, 2.0)

    def test_a_non_retryable_status_raises_at_once(self):
        with mock.patch("harness.tools.web_chat.model.request_bytes") as req:
            req.side_effect = [_http_error(400)]
            with self.assertRaises(ModelRequestError) as raised:
                self._adapter()._post({"model": "m"})
        self.assertEqual(req.call_count, 1)
        self.assertEqual(raised.exception.status_code, 400)

    def test_exhausted_retries_surface_the_last_error(self):
        with mock.patch("harness.tools.web_chat.model._sleep_with_cancel"), \
                mock.patch("harness.tools.web_chat.model.request_bytes") as req:
            req.side_effect = [_http_error(503), _http_error(503)]
            with self.assertRaises(ModelRequestError) as raised:
                self._adapter(retries=2)._post({"model": "m"})
        self.assertEqual(req.call_count, 2)
        self.assertEqual(raised.exception.kind, ModelErrorKind.SERVER)

    def test_http_date_retry_after_is_parsed(self):
        retry_after = format_datetime(
            datetime.now(timezone.utc) + timedelta(seconds=4), usegmt=True)
        with mock.patch("harness.tools.web_chat.model._sleep_with_cancel") as sleep, \
                mock.patch("harness.tools.web_chat.model.request_bytes") as req:
            req.side_effect = [_http_error(503, retry_after), _ok_reply({"ok": True})]
            self._adapter()._post({"model": "m"})
        self.assertGreaterEqual(sleep.call_args[0][0], 2.0)

    def test_each_internal_retry_reserves_a_request_attempt(self):
        class Context:
            max_output_tokens = 32
            reasoning_effort = None
            cancel_event = None

            def __init__(self, max_attempts):
                self.max_attempts = max_attempts
                self.reserved = 0

            def reserve_attempt(self):
                self.reserved += 1
                return self.reserved <= self.max_attempts

        success = {"choices": [{"message": {"content": "ok"},
                                 "finish_reason": "stop"}],
                   "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
        context = Context(max_attempts=3)
        with mock.patch("harness.tools.web_chat.model._sleep_with_cancel"), \
                mock.patch("harness.tools.web_chat.model.request_bytes") as req:
            req.side_effect = [_http_error(503), _ok_reply(success)]
            self._adapter().complete_with_context(
                [{"role": "user", "content": "hi"}], context)
        self.assertEqual(context.reserved, 2)
        self.assertEqual(req.call_count, 2)

    def test_attempt_budget_stops_before_an_unbudgeted_retry(self):
        class Context:
            max_output_tokens = 32
            reasoning_effort = None
            cancel_event = None
            reserved = 0

            def reserve_attempt(self):
                self.reserved += 1
                return self.reserved <= 1

        context = Context()
        with mock.patch("harness.tools.web_chat.model._sleep_with_cancel"), \
                mock.patch("harness.tools.web_chat.model.request_bytes") as req:
            req.side_effect = [_http_error(503)]
            with self.assertRaises(ModelRequestError) as raised:
                self._adapter().complete_with_context(
                    [{"role": "user", "content": "hi"}], context)
        self.assertEqual(raised.exception.kind, ModelErrorKind.BUDGET_EXCEEDED)
        self.assertEqual(context.reserved, 2)
        self.assertEqual(req.call_count, 1)

    def test_batch_post_is_not_retried(self):
        with mock.patch("harness.tools.web_chat.model.request_bytes") as req:
            req.side_effect = [_http_error(503)]
            with self.assertRaises(ModelRequestError):
                self._adapter()._post({"requests": []}, path="/messages/batches")
        self.assertEqual(req.call_count, 1)

    def test_anthropic_model_retries_reserve_each_request(self):
        class Context:
            max_output_tokens = 32
            reasoning_effort = None
            cancel_event = None

            def __init__(self):
                self.reserved = 0

            def reserve_attempt(self):
                self.reserved += 1
                return True

        success = {"content": [{"type": "text", "text": "ok"}],
                   "stop_reason": "end_turn", "usage": {
                       "input_tokens": 1, "output_tokens": 1}}
        context = Context()
        adapter = AnthropicMessagesAdapter(
            base_url="http://example/v1", model="m", api_key="k",
            timeout=1, stream=False)
        with mock.patch("harness.tools.web_chat.model._sleep_with_cancel"), \
                mock.patch("harness.tools.web_chat.model.request_bytes") as req:
            req.side_effect = [_http_error(503), _ok_reply(success)]
            adapter.complete_with_context(
                [{"role": "user", "content": "hi"}], context)
        self.assertEqual(context.reserved, 2)
        self.assertEqual(req.call_count, 2)

    def test_cancellation_during_retry_wait_stops_before_second_request(self):
        import threading
        from harness.tools.web_chat.model import _sleep_with_cancel

        class Context:
            max_output_tokens = 32
            reasoning_effort = None

            def __init__(self):
                self.cancel_event = threading.Event()
                self.reserved = 0

            def reserve_attempt(self):
                self.reserved += 1
                return True

        context = Context()

        def cancel_wait(seconds, event):
            event.set()
            return _sleep_with_cancel(seconds, event)

        with mock.patch("harness.tools.web_chat.model._sleep_with_cancel",
                        side_effect=cancel_wait), \
                mock.patch("harness.tools.web_chat.model.request_bytes") as req:
            req.side_effect = [_http_error(503)]
            with self.assertRaises(ModelRequestError) as raised:
                self._adapter().complete_with_context(
                    [{"role": "user", "content": "hi"}], context)
        self.assertEqual(raised.exception.kind, ModelErrorKind.UNKNOWN)
        self.assertEqual(req.call_count, 1)
        self.assertEqual(context.reserved, 1)

    def test_anthropic_file_upload_is_not_retried_after_5xx(self):
        adapter = AnthropicMessagesAdapter(
            base_url="http://example/v1", model="m", api_key="k", timeout=1)
        adapter.retries = 3
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "upload.txt"
            path.write_text("payload", encoding="utf-8")
            with mock.patch("harness.tools.web_chat.model.request_bytes") as req:
                req.side_effect = [_http_error(503)]
                with self.assertRaises(ModelRequestError):
                    adapter.upload_file(str(path))
        self.assertEqual(req.call_count, 1)


if __name__ == "__main__":
    unittest.main()
