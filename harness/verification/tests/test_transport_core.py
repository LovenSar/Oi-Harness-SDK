"""Unit and loopback-socket tests for ``oi_core.transport`` and ``commander``."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time
from unittest.mock import MagicMock, patch

import httpx
import pytest

from oi_core.orchestration.commander import (
    Commander,
    CommanderConfig,
    CommanderError,
    _first_json_object,
    parse_advice,
)
from oi_core.transport.http import (
    RETRYABLE_STATUS_CODES,
    RequestCancelledError,
    _RequestDeadline,
    _SSL_CONTEXT_CACHE,
    _resolve_verify_context,
    classify_http_status,
    close_pooled_clients,
    get_client,
    http_request_timeout,
    jittered_backoff,
    openai_chat_base,
    parse_retry_after,
    proxy_for_url,
    read_bounded_bytes,
    request_bytes,
    sleep_with_cancel,
    stream_request,
)
from oi_core.transport.json_codec import dumps, dumps_bytes, loads
from oi_core.transport.sse import iter_sse_events, iter_sse_json


class _LoopbackServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False


@pytest.fixture
def loopback_server():
    """Spin up a local loopback HTTP server with configurable route handler."""
    state: dict = {
        "requests": [],
        "attempts": 0,
        "stop": threading.Event(),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def _send_json(self, status: int, body: bytes, headers: dict[str, str] | None = None):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            state["requests"].append(("GET", self.path, b""))
            if self.path == "/cookie-echo":
                state.setdefault("cookies", []).append(self.headers.get("Cookie", ""))
                self._send_json(
                    200,
                    b'{"ok":true}',
                    headers={"Set-Cookie": "session=secret; Path=/"},
                )
                return
            if self.path == "/stall":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", "100")
                self.end_headers()
                try:
                    self.wfile.write(b"first-")
                    self.wfile.flush()
                    state["stop"].wait(5.0)
                except OSError:
                    pass
                return
            if self.path == "/drip":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", "50")
                self.end_headers()
                try:
                    for _ in range(50):
                        self.wfile.write(b"x")
                        self.wfile.flush()
                        if state["stop"].wait(0.05):
                            return
                except OSError:
                    pass
                return
            self._send_json(200, b'{"ok":true}')

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b""
            state["requests"].append(("POST", self.path, raw))
            if self.path == "/retry-then-ok/v1/chat/completions":
                state["attempts"] += 1
                if state["attempts"] == 1:
                    self._send_json(
                        429,
                        b'{"error":"slow down"}',
                        headers={"Retry-After": "0"},
                    )
                    return
                if state["attempts"] == 2:
                    self._send_json(503, b'{"error":"unavailable"}')
                    return
                payload = dumps_bytes(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": '{"thought":"recovered","decisions":[{"action":"hold","target":"T1","reason":"ok"}]}'
                                }
                            }
                        ]
                    }
                )
                self._send_json(200, payload)
                return
            if self.path == "/auth-fail/v1/chat/completions":
                state["attempts"] += 1
                self._send_json(401, b'{"error":"unauthorized"}')
                return
            if self.path == "/slow-commander/v1/chat/completions":
                state["stop"].wait(3.0)
                return
            self._send_json(200, b'{"echo":' + (raw or b"null") + b"}")

    server = _LoopbackServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        state["stop"].set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        close_pooled_clients()


# ---------------------------------------------------------------------------
# json_codec
# ---------------------------------------------------------------------------


def test_json_codec_roundtrips_and_types():
    payload = {"msg": "你好", "items": [1, True, None, {"nested": "ok"}]}
    raw = dumps_bytes(payload)
    assert isinstance(raw, bytes)
    assert loads(raw) == payload
    assert loads(bytearray(raw)) == payload
    assert loads(memoryview(raw)) == payload
    text = dumps(payload)
    assert isinstance(text, str)
    assert "你好" in text
    assert loads(text) == payload

    indented = dumps({"b": 2, "a": 1}, indent=True, sort_keys=True)
    assert indented == '{\n  "a": 1,\n  "b": 2\n}'


def test_json_codec_fallbacks_for_big_ints_and_non_str_keys():
    huge = 1 << 80
    encoded = dumps({"huge": huge, "neg": -huge})
    assert str(huge) in encoded
    assert f"-{huge}" in encoded

    non_str_keys = {1: "one", 2: "two"}
    assert loads(dumps_bytes(non_str_keys)) == {"1": "one", "2": "two"}

    with pytest.raises(TypeError):
        dumps_bytes({"bad": object()})


# ---------------------------------------------------------------------------
# http classification, retry-after, backoff, cancel sleep, url normalization
# ---------------------------------------------------------------------------


def test_classify_http_status_cases():
    assert classify_http_status(413) == ("context_limit", False)
    for phrase in (
        "context length exceeded",
        "maximum context window",
        "too many tokens in prompt",
        "token limit reached",
        "prompt is too long",
    ):
        assert classify_http_status(400, phrase) == ("context_limit", False)

    assert classify_http_status(429, "rate limit") == ("rate_limit", True)
    assert classify_http_status(401) == ("auth", False)
    assert classify_http_status(403) == ("auth", False)
    assert classify_http_status(408) == ("timeout", True)
    assert classify_http_status(425) == ("timeout", True)
    for code in (500, 502, 503, 504, 529):
        assert code in RETRYABLE_STATUS_CODES
        assert classify_http_status(code) == ("server", True)
    for code in (400, 404, 422):
        assert classify_http_status(code, "bad input") == ("invalid_request", False)


def test_parse_retry_after_numeric_date_and_cap():
    assert parse_retry_after(None) is None
    assert parse_retry_after("") is None
    assert parse_retry_after("not-a-date") is None
    assert parse_retry_after("nan") is None
    assert parse_retry_after("3") == 3.0
    assert parse_retry_after("1.25") == 1.25
    assert parse_retry_after("120", max_seconds=45.0) == 45.0
    assert parse_retry_after("-5") == 0.0

    future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=12), usegmt=True)
    parsed_future = parse_retry_after(future, max_seconds=60.0)
    assert parsed_future is not None
    assert 5.0 <= parsed_future <= 13.0

    far_future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=300), usegmt=True)
    assert parse_retry_after(far_future, max_seconds=15.0) == 15.0

    past = format_datetime(datetime.now(timezone.utc) - timedelta(seconds=30), usegmt=True)
    assert parse_retry_after(past) == 0.0


def test_jittered_backoff_bounds():
    for attempt in range(6):
        delay = jittered_backoff(attempt, base=0.5, cap=5.0)
        assert 0.0 <= delay <= 5.0

    assert jittered_backoff(0, base=0.5, cap=20.0, retry_after=7.0) >= 7.0
    assert jittered_backoff(0, base=0.5, cap=5.0, retry_after=10.0) == 5.0

    deadline = time.monotonic() + 0.25
    bounded = jittered_backoff(4, base=1.0, cap=20.0, deadline=deadline)
    assert 0.0 <= bounded <= 0.3


def test_sleep_with_cancel_immediate_wakeup_and_deadline():
    cancel = threading.Event()
    t = threading.Thread(target=lambda: (time.sleep(0.05), cancel.set()), daemon=True)
    t.start()
    started = time.monotonic()
    completed = sleep_with_cancel(5.0, cancel)
    elapsed = time.monotonic() - started
    t.join(timeout=1)
    assert completed is False
    assert elapsed < 0.5

    assert sleep_with_cancel(0.02, threading.Event()) is True
    assert sleep_with_cancel(1.0, None, deadline=time.monotonic() + 0.03) is False


def test_openai_chat_base_variants():
    assert openai_chat_base("") == "https://api.openai.com/v1"
    assert openai_chat_base("api.example.com") == "https://api.example.com/v1"
    assert openai_chat_base("https://api.example.com/anthropic") == "https://api.example.com/v1"
    assert openai_chat_base("https://api.example.com/v1/") == "https://api.example.com/v1"
    assert openai_chat_base("https://api.example.com/v1/chat/completions") == "https://api.example.com/v1"
    assert openai_chat_base("https://api.example.com/v1/responses") == "https://api.example.com/v1"


def test_http_request_timeout_and_pooled_client():
    assert http_request_timeout(10) == 10.0
    with pytest.raises(ValueError):
        http_request_timeout(0)
    with pytest.raises(TimeoutError):
        http_request_timeout(5.0, deadline=time.monotonic() - 0.1)

    c1 = get_client(timeout=12.0)
    c2 = get_client(timeout=12.0)
    assert c1 is c2
    assert isinstance(c1, httpx.Client)
    assert c1.follow_redirects is False
    c_proxy = get_client(timeout=12.0, proxy="http://127.0.0.1:8888")
    assert c_proxy is not c1
    close_pooled_clients()
    assert c1.is_closed


# ---------------------------------------------------------------------------
# stream_request, read_bounded_bytes, request_bytes
# ---------------------------------------------------------------------------


def test_request_bytes_and_stream_cancel_deadline(loopback_server):
    base_url, _state = loopback_server
    with patch("urllib.request.getproxies", return_value={}):
        status, headers, body = request_bytes("POST", base_url + "/echo", json_body={"x": 1})
        assert status == 200
        assert headers["content-type"] == "application/json"
        assert loads(body) == {"echo": {"x": 1}}

        # Cancel interrupts an in-flight stalled stream promptly without hanging.
        cancel = threading.Event()
        trigger = threading.Thread(target=lambda: (time.sleep(0.08), cancel.set()), daemon=True)
        trigger.start()
        started = time.monotonic()
        with pytest.raises(RequestCancelledError):
            with stream_request("GET", base_url + "/stall", timeout=5.0, cancel_event=cancel) as resp:
                read_bounded_bytes(resp, cancel_event=cancel)
        trigger.join(timeout=1)
        assert time.monotonic() - started < 1.0

        # Wall-clock deadline aborts slow drip response cleanly.
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            request_bytes("GET", base_url + "/drip", timeout=0.18)
        assert time.monotonic() - started < 1.0

        # Size limit enforced on read_bounded_bytes.
        with pytest.raises(ValueError, match="size limit"):
            request_bytes("GET", base_url + "/ok", max_bytes=4)


# ---------------------------------------------------------------------------
# sse
# ---------------------------------------------------------------------------


def test_sse_events_and_json_parsing():
    lines = [
        b": keepalive comment\n",
        b"event: message\n",
        b"data: line1\n",
        b"data:  line2\n",
        b"\n",
        "data: single\r\n",
        "\r\n",
        "event: trailing\n",
        "data: eof-frame",
    ]
    assert list(iter_sse_events(lines)) == [
        ("message", "line1\n line2"),
        (None, "single"),
        ("trailing", "eof-frame"),
    ]

    json_lines = [
        ": ignore\n",
        "data: {\"n\": 1}\n",
        "\n",
        "event: delta\n",
        "data: {\"a\":\n",
        "data: 2}\n",
        "\n",
        "data: [DONE]\n",
        "\n",
    ]
    assert list(iter_sse_json(json_lines)) == [
        (None, {"n": 1}),
        ("delta", {"a": 2}),
    ]


# ---------------------------------------------------------------------------
# commander balanced-brace extraction, retry, and cancel
# ---------------------------------------------------------------------------


def test_commander_balanced_brace_extraction():
    # Multiple objects -> picks first valid object.
    multi = '{"thought":"first","decisions":[{"action":"hold","target":"T1"}]} {"thought":"second"}'
    advice = parse_advice(multi, allowed_actions={"hold": "wait"})
    assert advice.thought == "first"
    assert advice.decisions == ({"action": "hold", "target": "T1"},)

    # Stray prose braces + unclosed brace before real JSON.
    noisy = (
        'Note {see} and {unclosed\n'
        '```json\n'
        '{"thought": "escaped } { \\"quote\\" ok", "decisions": [{"action": "hold", "target": "T2"}]}\n'
        '```\n'
        'trailing {braces}'
    )
    advice2 = parse_advice(noisy, allowed_actions={"hold": "wait"})
    assert advice2.thought == 'escaped } { "quote" ok'
    assert advice2.decisions == ({"action": "hold", "target": "T2"},)

    # Non-JSON prose returns empty dict.
    assert _first_json_object("no json {here} at all") == {}


def test_commander_retries_transient_errors_and_honors_cancel(loopback_server):
    base_url, state = loopback_server
    actions = {"hold": "keep going"}

    with patch("urllib.request.getproxies", return_value={}):
        # Retry 429 -> 503 -> 200.
        cmd = Commander(
            CommanderConfig(base_url=base_url + "/retry-then-ok/v1", api_key="k", model="m"),
            actions=actions,
            role="Coordinate.",
            max_attempts=3,
        )
        advice = cmd.advise({"jobs": []})
        assert state["attempts"] == 3
        assert advice.thought == "recovered"
        assert advice.decisions == ({"action": "hold", "target": "T1", "reason": "ok"},)

        # Non-retryable 401 fails on first attempt without retrying.
        state["attempts"] = 0
        auth_cmd = Commander(
            CommanderConfig(base_url=base_url + "/auth-fail/v1", api_key="k", model="m"),
            actions=actions,
            role="Coordinate.",
            max_attempts=3,
        )
        with pytest.raises(CommanderError, match="401"):
            auth_cmd.advise({})
        assert state["attempts"] == 1

        # Pre-set and in-flight cancel_event abort cleanly.
        cancel_pre = threading.Event()
        cancel_pre.set()
        with pytest.raises(CommanderError, match="cancelled"):
            auth_cmd.advise({}, cancel_event=cancel_pre)

        slow_cmd = Commander(
            CommanderConfig(base_url=base_url + "/slow-commander/v1", api_key="k", model="m", timeout=5.0),
            actions=actions,
            role="Coordinate.",
            max_attempts=3,
        )
        cancel_inflight = threading.Event()
        stopper = threading.Thread(
            target=lambda: (time.sleep(0.08), cancel_inflight.set()), daemon=True
        )
        stopper.start()
        started = time.monotonic()
        with pytest.raises(CommanderError, match="cancelled"):
            slow_cmd.advise({}, cancel_event=cancel_inflight)
        stopper.join(timeout=1)
        assert time.monotonic() - started < 1.0


def test_http_pool_key_ignores_timeout_and_honors_proxy_port_and_ssl_env(monkeypatch):
    close_pooled_clients()
    try:
        # Shrinking deadlines / varied timeouts share one pooled client instead of leaking.
        assert get_client(timeout=12.0) is get_client(timeout=0.35)

        # Port-specific NO_PROXY rules preserve host:port without bypassing sibling ports.
        bypassed: list[str] = []
        monkeypatch.setattr(
            "urllib.request.getproxies",
            lambda: {"https": "http://127.0.0.1:8888", "http": "http://127.0.0.1:8888"},
        )

        def fake_bypass(target: str) -> bool:
            bypassed.append(target)
            return target in {"example.test:8000", "[::1]:8000"}

        monkeypatch.setattr("urllib.request.proxy_bypass", fake_bypass)
        assert proxy_for_url("https://example.test:8000/v1") is None
        assert proxy_for_url("https://example.test:9000/v1") == "http://127.0.0.1:8888"
        assert proxy_for_url("https://[::1]:8000/v1") is None
        assert bypassed == ["example.test:8000", "example.test:9000", "[::1]:8000"]

        # Private-CA SSL_CERT_FILE builds & caches a dedicated context despite trust_env=False.
        monkeypatch.setenv("SSL_CERT_FILE", "/tmp/nonexistent-custom-ca.pem")
        monkeypatch.delenv("SSL_CERT_DIR", raising=False)
        with patch("oi_core.transport.http.ssl.create_default_context") as create_ctx:
            sentinel_ctx = object()
            create_ctx.return_value = sentinel_ctx
            assert _resolve_verify_context(True) is sentinel_ctx
            create_ctx.assert_called_once_with(
                cafile="/tmp/nonexistent-custom-ca.pem",
                capath=None,
            )

        # _RequestDeadline.untrack_stream stops abort from closing released pooled streams.
        stream = MagicMock()
        tracker = _RequestDeadline(deadline=time.monotonic() + 5.0)
        tracker.track_stream(stream)
        tracker.untrack_stream(stream)
        tracker._abort()
        stream.close.assert_not_called()
    finally:
        close_pooled_clients()
        assert _SSL_CONTEXT_CACHE == {}


def test_pooled_client_isolates_cookies_between_callers_while_preserving_explicit_headers(loopback_server):
    base_url, state = loopback_server
    close_pooled_clients()
    try:
        request_bytes(
            "GET",
            f"{base_url}/cookie-echo",
            headers={"Authorization": "Bearer caller-a"},
        )
        request_bytes(
            "GET",
            f"{base_url}/cookie-echo",
            headers={"Authorization": "Bearer caller-b"},
        )
        assert state["cookies"] == ["", ""]

        request_bytes(
            "GET",
            f"{base_url}/cookie-echo",
            headers={"Cookie": "explicit=1"},
        )
        assert state["cookies"][-1] == "explicit=1"
    finally:
        close_pooled_clients()


def test_json_codec_preserves_big_integers_and_rejects_nonfinite_when_disabled(loopback_server):
    from adapters.ctf import http_support

    base_url, _state = loopback_server
    big_pos = 1208925819614629174706177
    big_neg = -1208925819614629174706177
    decoded = loads(dumps_bytes({"pos": big_pos, "neg": big_neg}))
    assert isinstance(decoded["pos"], int)
    assert isinstance(decoded["neg"], int)
    assert decoded["pos"] == big_pos
    assert decoded["neg"] == big_neg

    with pytest.raises(ValueError):
        dumps_bytes({"x": float("nan")}, allow_nan=False)

    with pytest.raises(ValueError):
        http_support.request_json(f"{base_url}/echo", "", method="POST", body={"x": float("inf")})
