"""Web adapters retry retryable HTTP statuses before surfacing the failure."""
from __future__ import annotations

import io
import json
import unittest
import urllib.error
from email.message import Message
from unittest import mock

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
                                    api_key="k", timeout=1)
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

    def test_429_honors_retry_after_and_retries(self):
        with mock.patch("tools.web_chat.model._sleep_with_cancel") as sleep, \
                mock.patch("tools.web_chat.model.urllib.request.urlopen") as open_:
            open_.side_effect = [_http_error(429, "2"),
                                 FakeResponse({"ok": True})]
            self._adapter()._post({"model": "m"})
        self.assertGreaterEqual(sleep.call_args[0][0], 2.0)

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


if __name__ == "__main__":
    unittest.main()
