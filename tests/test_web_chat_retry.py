"""Web adapters retry retryable HTTP statuses before surfacing the failure."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from email.message import Message
from email.utils import format_datetime
from pathlib import Path
from unittest import mock

from tools.web_chat.anthropic_adapter import AnthropicMessagesAdapter
from tools.web_chat.model import OpenAIChatAdapter
from oi_core.errors import ModelErrorKind, ModelRequestError


class FakeResponse:
    def __init__(self, body: dict, headers: dict | None = None):
        self._body = json.dumps(body).encode("utf-8")
        self.headers = headers or {}
        self.closed = False

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.closed = True

    def close(self):
        self.closed = True


def _http_error(status: int, retry_after: str | None = None) -> urllib.error.HTTPError:
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError(
        "http://example/v1/chat/completions", status, "boom", headers,
        io.BytesIO(b"upstream busy"))


class WebRetryTests(unittest.TestCase):
    def _adapter(self, retries: int = 3) -> OpenAIChatAdapter:
        adapter = OpenAIChatAdapter(base_url="http://example/v1", model="m",
                                    api_key="k", timeout=1, stream=False)
        adapter.retries = retries
        return adapter

    def test_503_is_retried_then_succeeds(self):
        with mock.patch("tools.web_chat.model._sleep_with_cancel"), \
                mock.patch("tools.web_chat.model.urllib.request.urlopen") as open_:
            open_.side_effect = [_http_error(503),
                                 FakeResponse({"ok": True})]
            body = self._adapter()._post({"model": "m"})
        self.assertEqual(body, {"ok": True})
        self.assertEqual(open_.call_count, 2)

    def test_429_is_returned_to_the_core_with_retry_after(self):
        with mock.patch("tools.web_chat.model.urllib.request.urlopen") as open_:
            open_.side_effect = [_http_error(429, "2")]
            with self.assertRaises(ModelRequestError) as raised:
                self._adapter()._post({"model": "m"})
        self.assertEqual(open_.call_count, 1)
        self.assertEqual(raised.exception.kind, ModelErrorKind.RATE_LIMIT)
        self.assertEqual(raised.exception.retry_after, 2.0)

    def test_a_non_retryable_status_raises_at_once(self):
        with mock.patch("tools.web_chat.model.urllib.request.urlopen") as open_:
            open_.side_effect = [_http_error(400)]
            with self.assertRaises(ModelRequestError) as raised:
                self._adapter()._post({"model": "m"})
        self.assertEqual(open_.call_count, 1)
        self.assertEqual(raised.exception.status_code, 400)

    def test_exhausted_retries_surface_the_last_error(self):
        with mock.patch("tools.web_chat.model._sleep_with_cancel"), \
                mock.patch("tools.web_chat.model.urllib.request.urlopen") as open_:
            open_.side_effect = [_http_error(503), _http_error(503)]
            with self.assertRaises(ModelRequestError) as raised:
                self._adapter(retries=2)._post({"model": "m"})
        self.assertEqual(open_.call_count, 2)
        self.assertEqual(raised.exception.kind, ModelErrorKind.SERVER)

    def test_http_date_retry_after_is_parsed(self):
        retry_after = format_datetime(
            datetime.now(timezone.utc) + timedelta(seconds=4), usegmt=True)
        with mock.patch("tools.web_chat.model._sleep_with_cancel") as sleep, \
                mock.patch("tools.web_chat.model.urllib.request.urlopen") as open_:
            open_.side_effect = [_http_error(503, retry_after),
                                 FakeResponse({"ok": True})]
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
        with mock.patch("tools.web_chat.model._sleep_with_cancel"), \
                mock.patch("tools.web_chat.model.urllib.request.urlopen") as open_:
            open_.side_effect = [_http_error(503), FakeResponse(success)]
            self._adapter().complete_with_context(
                [{"role": "user", "content": "hi"}], context)
        self.assertEqual(context.reserved, 2)
        self.assertEqual(open_.call_count, 2)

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
        with mock.patch("tools.web_chat.model._sleep_with_cancel"), \
                mock.patch("tools.web_chat.model.urllib.request.urlopen") as open_:
            open_.side_effect = [_http_error(503)]
            with self.assertRaises(ModelRequestError) as raised:
                self._adapter().complete_with_context(
                    [{"role": "user", "content": "hi"}], context)
        self.assertEqual(raised.exception.kind, ModelErrorKind.BUDGET_EXCEEDED)
        self.assertEqual(context.reserved, 2)
        self.assertEqual(open_.call_count, 1)

    def test_batch_post_is_not_retried(self):
        with mock.patch("tools.web_chat.model.urllib.request.urlopen") as open_:
            open_.side_effect = [_http_error(503)]
            with self.assertRaises(ModelRequestError):
                self._adapter()._post({"requests": []}, path="/messages/batches")
        self.assertEqual(open_.call_count, 1)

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
        with mock.patch("tools.web_chat.model._sleep_with_cancel"), \
                mock.patch("tools.web_chat.model.urllib.request.urlopen") as open_:
            open_.side_effect = [_http_error(503), FakeResponse(success)]
            adapter.complete_with_context(
                [{"role": "user", "content": "hi"}], context)
        self.assertEqual(context.reserved, 2)
        self.assertEqual(open_.call_count, 2)

    def test_cancellation_during_retry_wait_stops_before_second_request(self):
        import threading
        from tools.web_chat.model import _sleep_with_cancel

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

        with mock.patch("tools.web_chat.model._sleep_with_cancel",
                        side_effect=cancel_wait), \
                mock.patch("tools.web_chat.model.urllib.request.urlopen") as open_:
            open_.side_effect = [_http_error(503)]
            with self.assertRaises(ModelRequestError) as raised:
                self._adapter().complete_with_context(
                    [{"role": "user", "content": "hi"}], context)
        self.assertEqual(raised.exception.kind, ModelErrorKind.UNKNOWN)
        self.assertEqual(open_.call_count, 1)
        self.assertEqual(context.reserved, 1)

    def test_anthropic_file_upload_is_not_retried_after_5xx(self):
        adapter = AnthropicMessagesAdapter(
            base_url="http://example/v1", model="m", api_key="k", timeout=1)
        adapter.retries = 3
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "upload.txt"
            path.write_text("payload", encoding="utf-8")
            with mock.patch("tools.web_chat.anthropic_adapter.urllib.request.urlopen") as open_:
                open_.side_effect = [_http_error(503)]
                with self.assertRaises(ModelRequestError):
                    adapter.upload_file(str(path))
        self.assertEqual(open_.call_count, 1)


if __name__ == "__main__":
    unittest.main()
