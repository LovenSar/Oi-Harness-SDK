"""Transport, retry, cancellation, deadline, and SSE tests for harness/tools/web_chat."""
from __future__ import annotations

import ast
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
import time
from unittest.mock import patch

import pytest

from oi_core.contracts import ModelRequestContext, ModelResponse
from oi_core.errors import ModelErrorKind, ModelRequestError
from oi_core.transport import HTTP_TIMING, close_pooled_clients, current_timing, dumps_bytes, loads
from adapters.model.openai_chat import _attempt_metrics

from harness.tools.web_chat.anthropic_adapter import AnthropicMessagesAdapter
from harness.tools.web_chat.model import OpenAIChatAdapter
from harness.tools.web_chat.providers import fetch_models


class _LoopbackServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False


@pytest.fixture
def web_chat_server():
    """Spin up a configurable loopback HTTP server for web_chat adapter tests."""
    state: dict = {
        "requests": [],
        "attempts": {},
        "stop": threading.Event(),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0"))
            return self.rfile.read(length) if length else b""

        def _send(self, status: int, content_type: str, body: bytes,
                  headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _bump(self, key: str) -> int:
            count = state["attempts"].get(key, 0) + 1
            state["attempts"][key] = count
            return count

        def do_GET(self):
            state["requests"].append(("GET", self.path, dict(self.headers), b""))
            if self.path == "/models-ok/models":
                payload = dumps_bytes({
                    "data": [{
                        "id": "m1",
                        "owned_by": "acme",
                        "context_window": 128000,
                        "max_output_tokens": 8192,
                        "reasoning": True,
                        "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                        "tool_call": True,
                        "modalities": {"input": ["text", "image"]},
                    }]
                })
                self._send(200, "application/json", payload)
                return
            if self.path == "/models-err/models":
                self._send(401, "application/json", b'{"error":"bad key"}')
                return
            if self.path == "/models-bad-shape/models":
                self._send(200, "application/json", b'{"data":"not-a-list"}')
                return
            if self.path == "/v1/messages/batches/b1/results":
                self._send(200, "application/x-ndjson", b'{"custom_id":"1"}\n')
                return
            self._send(404, "application/json", b'{"error":"not found"}')

        def do_DELETE(self):
            state["requests"].append(("DELETE", self.path, dict(self.headers), b""))
            if self.path == "/v1/files/f1":
                self._send(200, "application/json", b'{"id":"f1","deleted":true}')
                return
            self._send(404, "application/json", b'{"error":"not found"}')

        def do_POST(self):
            raw = self._read_body()
            state["requests"].append(("POST", self.path, dict(self.headers), raw))

            # -- OpenAI routes ----------------------------------------
            if self.path == "/v1/chat/completions":
                n = self._bump(self.path)
                self._send(200, "text/event-stream", (
                    b'data: {"choices":[{"delta":{"reasoning_content":"step 1"}}]}\n\n'
                    b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
                    b'data: {"choices":[{"delta":{"content":" there"},"finish_reason":"stop"}]}\n\n'
                    b'data: {"usage":{"prompt_tokens":11,"completion_tokens":4}}\n\n'
                    b'data: [DONE]\n\n'
                ))
                return

            if self.path == "/missing-index/v1/chat/completions":
                self._send(200, "text/event-stream", (
                    b'data: {"choices":[{"delta":{"tool_calls":[{"id":"c1","function":{"name":"bash","arguments":"{\\"cmd\\":"}}]}}]}\n\n'
                    b'data: {"choices":[{"delta":{"tool_calls":[{"function":{"arguments":"\\"ls\\"}"}}]}}]}\n\n'
                    b'data: {"choices":[{"delta":{"tool_calls":[{"id":"c2","function":{"name":"read_file","arguments":"{\\"path\\":\\"a\\"}"}}]}}]}\n\n'
                    b'data: {"choices":[{"delta":{"tool_calls":[{"index":5,"id":"c5","function":{"name":"list_dir","arguments":"{\\"path\\":\\".\\"}"}}]}}]}\n\n'
                    b'data: {"choices":[{"delta":{"tool_calls":[{"index":2,"id":"c3","function":{"name":"write_file","arguments":"{}"}}]}}]}\n\n'
                    b'data: {"choices":[{"delta":{"tool_calls":[{"function":{"name":"ping","arguments":"{}"}}]}}]}\n\n'
                    b'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n\n'
                    b'data: [DONE]\n\n'
                ))
                return

            if self.path == "/retry-429/v1/chat/completions":
                n = self._bump(self.path)
                if n == 1:
                    self._send(503, "application/json", b'{"error":"transient unavailable"}',
                               headers={"Retry-After": "0"})
                    return
                if n == 2:
                    self._send(529, "application/json", b'{"error":"overloaded"}')
                    return
                self._send(200, "text/event-stream", (
                    b'data: {"choices":[{"delta":{"content":"recovered"},"finish_reason":"stop"}]}\n\n'
                    b'data: [DONE]\n\n'
                ))
                return

            if self.path == "/retry-blocking-429/v1/chat/completions":
                n = self._bump(self.path)
                if n == 1:
                    self._send(503, "application/json", b'{"error":"slow down"}',
                               headers={"Retry-After": "0"})
                    return
                self._send(200, "application/json", dumps_bytes({
                    "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 1},
                }))
                return

            if self.path == "/surface-429/v1/chat/completions":
                self._bump(self.path)
                self._send(429, "application/json", b'{"error":"rate limited"}',
                           headers={"Retry-After": "2"})
                return

            if self.path == "/too-large/v1/chat/completions":
                self._bump(self.path)
                self._send(413, "application/json", b'{"error":"payload too large"}')
                return

            if self.path == "/context-limit/v1/chat/completions":
                self._bump(self.path)
                self._send(400, "application/json",
                           b'{"error":{"message":"maximum context length is 8192 tokens"}}')
                return

            if self.path == "/sse-error-after-reasoning/v1/chat/completions":
                n = self._bump(self.path)
                if n == 1:
                    self._send(200, "text/event-stream", (
                        b'data: {"choices":[{"delta":{"reasoning_content":"first thought"}}]}\n\n'
                        b'data: {"error":{"type":"server_error","message":"Endpoint is unavailable"}}\n\n'
                    ))
                    return
                self._send(200, "text/event-stream", (
                    b'data: {"choices":[{"delta":{"reasoning_content":"second thought"}}]}\n\n'
                    b'data: {"choices":[{"delta":{"content":"recovered"},"finish_reason":"stop"}]}\n\n'
                    b'data: {"usage":{"prompt_tokens":11,"completion_tokens":4}}\n\n'
                    b'data: [DONE]\n\n'
                ))
                return

            if self.path == "/sse-error-after-partial/v1/chat/completions":
                n = self._bump(self.path)
                if n == 1:
                    self._send(200, "text/event-stream", (
                        b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
                        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1",'
                        b'"function":{"name":"read_file","arguments":"{\\"path\\":\\"a\\"}"}}]}}]}\n\n'
                        b'data: {"error":{"type":"server_error","message":"upstream reset","code":500}}\n\n'
                    ))
                    return
                self._send(200, "text/event-stream", (
                    b'data: {"choices":[{"delta":{"content":"recovered"},"finish_reason":"stop"}]}\n\n'
                    b'data: {"usage":{"prompt_tokens":11,"completion_tokens":4}}\n\n'
                    b'data: [DONE]\n\n'
                ))
                return

            if self.path == "/sse-error-context/v1/chat/completions":
                self._bump(self.path)
                self._send(200, "text/event-stream", (
                    b'data: {"error":{"type":"invalid_request_error","message":"prompt is too long"}}\n\n'
                ))
                return

            if self.path == "/drop-after-partial/v1/chat/completions":
                self._bump(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", "500")
                self.end_headers()
                self.wfile.write(b'data: {"choices":[{"delta":{"content":"first"}}]}\n\n')
                self.wfile.flush()
                # Close socket early without sending remaining bytes.
                self.connection.close()
                return

            if self.path == "/stall/v1/chat/completions":
                self._bump(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    self.wfile.write(b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n')
                    self.wfile.flush()
                    state["stop"].wait(5.0)
                except OSError:
                    pass
                return

            if self.path == "/slow-headers/v1/chat/completions":
                self._bump(self.path)
                state["stop"].wait(3.0)
                return

            # -- Anthropic routes -------------------------------------
            if self.path == "/anthropic-empty-check/v1/messages":
                body = loads(raw)
                for msg in body.get("messages", []):
                    for blk in msg.get("content", []):
                        if blk.get("type") == "text" and not blk.get("text"):
                            self._send(400, "application/json",
                                       b'{"type":"error","error":{"type":"invalid_request_error","message":"empty text block"}}')
                            return
                self._send(200, "text/event-stream", (
                    b'event: message_start\n'
                    b'data: {"type":"message_start","message":{"usage":{"input_tokens":7}}}\n\n'
                    b'event: content_block_start\n'
                    b'data: {"type":"content_block_start","index":0,"content_block":{"type":"thinking"}}\n\n'
                    b'event: content_block_delta\n'
                    b'data: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"hmm"}}\n\n'
                    b'event: content_block_start\n'
                    b'data: {"type":"content_block_start","index":1,"content_block":{"type":"text"}}\n\n'
                    b'event: content_block_delta\n'
                    b'data: {"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"clean"}}\n\n'
                    b'event: message_delta\n'
                    b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":3}}\n\n'
                ))
                return

            if self.path == "/anthropic-retry/v1/messages":
                n = self._bump(self.path)
                if n == 1:
                    self._send(503, "application/json", b'{"error":"limit"}',
                               headers={"Retry-After": "0"})
                    return
                self._send(200, "text/event-stream", (
                    b'event: content_block_start\n'
                    b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text"}}\n\n'
                    b'event: content_block_delta\n'
                    b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}}\n\n'
                    b'event: message_delta\n'
                    b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}\n\n'
                ))
                return

            if self.path == "/anthropic-stall/v1/messages":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    self.wfile.write(b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":1}}}\n\n')
                    self.wfile.flush()
                    state["stop"].wait(5.0)
                except OSError:
                    pass
                return

            if self.path == "/anthropic-sse-error/v1/messages":
                self._bump(self.path)
                self._send(200, "text/event-stream", (
                    b'event: content_block_start\n'
                    b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text"}}\n\n'
                    b'event: content_block_delta\n'
                    b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n'
                    b'event: error\n'
                    b'data: {"type":"error","error":{"type":"overloaded_error","message":"boom"}}\n\n'
                ))
                return

            if self.path == "/anthropic-413/v1/messages":
                self._bump(self.path)
                self._send(413, "application/json", b'{"error":{"message":"request too large"}}')
                return

            if self.path == "/v1/files":
                self._send(200, "application/json", b'{"id":"file_99"}')
                return

            self._send(404, "application/json", b'{"error":"unknown"}')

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


def test_web_chat_modules_have_zero_raw_urlopen():
    root = Path(__file__).resolve().parents[3]
    for rel in (
        "harness/tools/web_chat/model.py",
        "harness/tools/web_chat/anthropic_adapter.py",
        "harness/tools/web_chat/providers.py",
    ):
        tree = ast.parse((root / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                assert not (isinstance(func, ast.Attribute) and func.attr == "urlopen"), rel
                assert not (isinstance(func, ast.Name) and func.id == "urlopen"), rel
            assert not (isinstance(node, ast.Attribute) and node.attr == "_sock"), rel


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(("details", "expected"), [
    ({"cached_tokens": 0}, 0),
    ({"cached_tokens": 7}, 7),
    ({"cached_tokens": 11}, 11),
    ({"cached_tokens": 12}, None),
    ({"cached_tokens": -1}, None),
    ({"cached_tokens": True}, None),
    ({"cached_tokens": "7"}, None),
    ({}, None),
    (None, None),
    (["cached_tokens"], None),
])
def test_openai_reports_only_known_cache_reads(stream, details, expected):
    adapter = OpenAIChatAdapter(base_url="http://mock.invalid/v1", model="m", stream=stream)
    usage = {"prompt_tokens": 11, "completion_tokens": 4, "prompt_tokens_details": details}
    if stream:
        chunks = [{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]},
                  {"choices": [], "usage": usage}]
        with patch.object(adapter, "_stream_chunks", return_value=iter(chunks)):
            response = adapter.complete([{"role": "user", "content": "hello"}])
    else:
        response = adapter._response_from_blocking({"usage": usage}, 0.01)
    assert response.input_tokens == 11
    assert response.output_tokens == 4
    assert response.metrics.get("cache_read_tokens") == expected


_PHASES = ("attempt_prepare_seconds", "attempt_send_seconds", "attempt_wait_headers_seconds")


def _assert_attempt_phases(response):
    metrics = response.metrics
    durations = [metrics[k] for k in _PHASES]
    assert all(type(v) is float and v >= 0 for v in durations)
    assert sum(durations) == pytest.approx(metrics["attempt_headers_seconds"], abs=2.1e-6)
    assert not any(k.endswith("_at") for k in metrics)


def test_attempt_metrics_require_an_ordered_pair_from_the_last_attempt():
    now = time.monotonic()
    start = now - .25
    base = dict(request_started_at=start, headers_at=now, status_code=200, request_bytes=92)
    clean = _attempt_metrics(base)
    assert clean == {"attempt_headers_seconds": .25, "attempt_request_bytes": 92}
    for ready, sent in [(start - .1, start), (now, start), (now, now + .1),
                        (True, now), (start, None), (float("nan"), now), (now, float("inf"))]:
        assert _attempt_metrics(dict(base, send_started_at=ready, body_sent_at=sent)) == clean
    metrics = _attempt_metrics(dict(base, send_started_at=start + .02, body_sent_at=start + .05))
    assert [metrics[k] for k in _PHASES] == [.02, .03, .2]


@pytest.mark.parametrize("version", ["http11", "http2"])
def test_send_clock_forgets_incomplete_exchange_and_does_not_read_event_metadata(version):
    from oi_core.transport.http import _send_timing

    timing = dict(send_started_at=1.0, body_sent_at=2.0)
    callback = _send_timing(timing)
    assert timing == {}
    callback(version + ".send_request_body.complete", object())
    assert timing == {}
    callback(version + ".send_request_headers.started", object())
    callback(version + ".send_request_body.complete", object())
    assert set(timing) == {"send_started_at", "body_sent_at"}
    assert type(timing["send_started_at"]) is type(timing["body_sent_at"]) is float
    assert timing["send_started_at"] <= timing["body_sent_at"]
    callback(version + ".send_request_headers.started", object())
    assert set(timing) == {"send_started_at"}
    other = "http2" if version == "http11" else "http11"
    callback(other + ".send_request_body.complete", object())
    assert not timing
    callback(version + ".send_request_headers.started", object())
    callback(version + ".send_request_body.complete", object())
    callback(version + ".send_request_body.complete", object())
    assert not timing


def test_last_attempt_telemetry_does_not_reuse_outer_timing():
    adapter = OpenAIChatAdapter(base_url="http://unused/v1", model="m", stream=True)
    stale = dict(request_started_at=2.0, headers_at=3.0, request_bytes=73, status_code=200)
    token = HTTP_TIMING.set(stale)
    try:
        with patch.object(adapter, "_stream_chunks", return_value=iter([
            {"choices": [{"delta": {"content": "test"}, "finish_reason": "stop"}]}])):
            response = adapter.complete([])
        assert current_timing() is stale
        assert "attempt_headers_seconds" not in response.metrics
        assert "attempt_request_bytes" not in response.metrics
    finally:
        HTTP_TIMING.reset(token)


def test_nested_model_call_in_delta_keeps_distinct_attempt_timings(web_chat_server):
    base, _ = web_chat_server
    outer = OpenAIChatAdapter(base_url=base, model="m", stream=True)
    inner = OpenAIChatAdapter(base_url=base, model="m", stream=True)
    result, snapshots = [], []

    def on_delta(stream, text):
        if not snapshots:
            snapshots.append(dict(current_timing()))
            result.append(inner.complete([{"role": "user", "content": "long nested content " * 20}]))
            snapshots.append(dict(current_timing()))

    outer.on_delta = on_delta
    sink = {"external": True}
    token = HTTP_TIMING.set(sink)
    try:
        with patch("urllib.request.getproxies", return_value={}):
            response = outer.complete([{"role": "user", "content": "short"}])
        assert current_timing() is sink and sink["external"]
        assert snapshots[0] == snapshots[1]
        assert response.metrics["attempt_request_bytes"] == snapshots[0]["request_bytes"] == sink["request_bytes"]
        assert result[0].metrics["attempt_request_bytes"] > response.metrics["attempt_request_bytes"]
        assert sink["request_started_at"] == snapshots[0]["request_started_at"]
    finally:
        HTTP_TIMING.reset(token)


def test_openai_streaming_and_base_url_normalization(web_chat_server):
    base, _ = web_chat_server
    with patch("urllib.request.getproxies", return_value={}):
        # Base URL without /v1 is normalized via openai_chat_base.
        adapter = OpenAIChatAdapter(base_url=base, model="m", stream=True, api_key="k1")
        assert adapter.base_url == base + "/v1"

        deltas: list[tuple[str, str]] = []
        adapter.on_delta = lambda stream, text: deltas.append((stream, text))
        resp = adapter.complete([{"role": "user", "content": "hello"}])

        assert resp.text == "hi there"
        assert resp.reasoning == "step 1"
        assert resp.finish_reason == "stop"
        assert resp.input_tokens == 11
        assert resp.output_tokens == 4
        assert deltas == [("reasoning", "step 1"), ("content", "hi"), ("content", " there")]


def test_openai_omits_prior_reasoning_and_tool_error_from_wire(web_chat_server):
    base, state = web_chat_server
    messages = [
        {"role": "user", "content": "inspect"},
        {"role": "assistant", "content": "", "reasoning_content": "private reasoning",
         "tool_calls": [{"id": "c1", "type": "function",
                         "function": {"name": "list_dir", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "failed", "is_error": True},
    ]
    with patch("urllib.request.getproxies", return_value={}):
        adapter = OpenAIChatAdapter(base_url=base, model="m", stream=True, api_key="k1")
        adapter.complete(messages)

    posts = [raw for method, path, _headers, raw in state["requests"]
             if method == "POST" and path == "/v1/chat/completions"]
    wire = loads(posts[-1])["messages"]
    assert wire[1]["role"] == "assistant"
    assert "reasoning_content" not in wire[1]
    assert "is_error" not in wire[2]
    assert messages[1]["reasoning_content"] == "private reasoning"
    assert messages[2]["is_error"] is True


def test_openai_missing_and_non_sequential_tool_call_indices(web_chat_server):
    base, _ = web_chat_server
    with patch("urllib.request.getproxies", return_value={}):
        adapter = OpenAIChatAdapter(
            base_url=base + "/missing-index/v1", model="m", stream=True
        )
        resp = adapter.complete([{"role": "user", "content": "tools"}])

    assert resp.finish_reason == "tool_calls"
    calls = resp.tool_calls
    assert [(c.id, c.name, dict(c.arguments)) for c in calls] == [
        ("c1", "bash", {"cmd": "ls"}),
        ("c2", "read_file", {"path": "a"}),
        ("c3", "write_file", {}),
        ("c5", "list_dir", {"path": "."}),
        ("call_6", "ping", {}),
    ]


def test_openai_retries_429_and_529_and_honors_budget(web_chat_server):
    base, state = web_chat_server
    with patch("urllib.request.getproxies", return_value={}):
        adapter = OpenAIChatAdapter(
            base_url=base + "/retry-429/v1", model="m", stream=True, max_attempts=3
        )
        resp = adapter.complete([{"role": "user", "content": "retry"}])
        assert resp.text == "recovered"
        assert resp.request_attempts == 3
        assert 0 <= resp.metrics["attempt_headers_seconds"] <= resp.metrics["elapsed_seconds"] + .001
        assert resp.metrics["attempt_request_bytes"] > 0
        assert state["attempts"]["/retry-429/v1/chat/completions"] == 3

        # Blocking mode also retries 429.
        blocking = OpenAIChatAdapter(
            base_url=base + "/retry-blocking-429/v1", model="m", stream=False, max_attempts=2
        )
        b_resp = blocking.complete([{"role": "user", "content": "retry"}])
        assert b_resp.text == "ok"
        assert b_resp.request_attempts == 2
        assert 0 <= b_resp.metrics["attempt_headers_seconds"] <= b_resp.metrics["elapsed_seconds"] + .001
        assert b_resp.metrics["attempt_request_bytes"] > 0
        _assert_attempt_phases(resp)
        _assert_attempt_phases(b_resp)

        # HTTP 429 surfaces immediately as RATE_LIMIT with Retry-After so core decides backoff/fallback.
        rl = OpenAIChatAdapter(
            base_url=base + "/surface-429/v1", model="m", stream=True, max_attempts=3
        )
        with pytest.raises(ModelRequestError) as rl_exc:
            rl.complete([{"role": "user", "content": "rate-limit"}])
        assert rl_exc.value.kind is ModelErrorKind.RATE_LIMIT
        assert rl_exc.value.retryable is True
        assert rl_exc.value.retry_after == 2.0
        assert state["attempts"]["/surface-429/v1/chat/completions"] == 1

        # Budget exhaustion stops retrying on second attempt with BUDGET_EXCEEDED.
        state["attempts"]["/retry-429/v1/chat/completions"] = 0
        admissions = iter([True, False])
        ctx = ModelRequestContext(None, lambda: next(admissions))
        with pytest.raises(ModelRequestError) as exc_info:
            adapter.complete_with_context([{"role": "user", "content": "retry"}], ctx)
        assert exc_info.value.kind is ModelErrorKind.BUDGET_EXCEEDED
        assert state["attempts"]["/retry-429/v1/chat/completions"] == 1


def test_openai_413_and_context_limit_not_retried(web_chat_server):
    base, state = web_chat_server
    with patch("urllib.request.getproxies", return_value={}):
        for prefix in ("/too-large", "/context-limit"):
            adapter = OpenAIChatAdapter(
                base_url=base + prefix + "/v1", model="m", stream=True, max_attempts=3
            )
            with pytest.raises(ModelRequestError) as exc_info:
                adapter.complete([{"role": "user", "content": "x"}])
            assert exc_info.value.kind is ModelErrorKind.CONTEXT_LIMIT
            assert exc_info.value.retryable is False
            assert state["attempts"][prefix + "/v1/chat/completions"] == 1


def test_openai_midstream_sse_error_and_partial_drop(web_chat_server):
    base, state = web_chat_server
    with patch("urllib.request.getproxies", return_value={}):
        # Mid-stream transient {"error": ...} after partial content/tool deltas
        # is replayed; only the recovered attempt is committed.
        deltas: list[tuple[str, str]] = []
        adapter = OpenAIChatAdapter(
            base_url=base + "/sse-error-after-partial/v1",
            model="m",
            stream=True,
            max_attempts=3,
            on_delta=lambda s, t: deltas.append((s, t)),
        )
        resp = adapter.complete([{"role": "user", "content": "x"}])
        assert resp.text == "recovered"
        assert resp.request_attempts == 2
        assert deltas[-1] == ("content", "recovered")
        assert state["attempts"]["/sse-error-after-partial/v1/chat/completions"] == 2

        # Reasoning-only output is not committed; a transient server error
        # mid-stream must be replayed without keeping the failed attempt's text.
        retry_deltas: list[tuple[str, str]] = []
        retry_adapter = OpenAIChatAdapter(
            base_url=base + "/sse-error-after-reasoning/v1",
            model="m",
            stream=True,
            max_attempts=3,
            on_delta=lambda s, t: retry_deltas.append((s, t)),
        )
        retry_resp = retry_adapter.complete([{"role": "user", "content": "x"}])
        assert retry_resp.text == "recovered"
        assert retry_resp.reasoning == "second thought"
        assert retry_resp.request_attempts == 2
        assert state["attempts"]["/sse-error-after-reasoning/v1/chat/completions"] == 2
        assert retry_deltas[-2:] == [("reasoning", "second thought"),
                                     ("content", "recovered")]

        # Context-limit error inside SSE frame maps to CONTEXT_LIMIT.
        ctx_adapter = OpenAIChatAdapter(
            base_url=base + "/sse-error-context/v1", model="m", stream=True, max_attempts=3
        )
        with pytest.raises(ModelRequestError) as ctx_exc:
            ctx_adapter.complete([{"role": "user", "content": "x"}])
        assert ctx_exc.value.kind is ModelErrorKind.CONTEXT_LIMIT
        assert ctx_exc.value.retryable is False

        # Mid-stream socket drop after partial output must NOT retry.
        drop_deltas: list[tuple[str, str]] = []
        drop_adapter = OpenAIChatAdapter(
            base_url=base + "/drop-after-partial/v1",
            model="m",
            stream=True,
            max_attempts=3,
            on_delta=lambda s, t: drop_deltas.append((s, t)),
        )
        with pytest.raises(ModelRequestError) as drop_exc:
            drop_adapter.complete([{"role": "user", "content": "x"}])
        assert drop_deltas == [("content", "first")]
        assert drop_exc.value.retryable is False
        assert state["attempts"]["/drop-after-partial/v1/chat/completions"] == 1


def test_openai_cancel_event_and_deadline_and_http_timing(web_chat_server):
    base, state = web_chat_server
    with patch("urllib.request.getproxies", return_value={}):
        # Immediate cancel_event aborts stalled stream without hanging.
        cancel = threading.Event()
        stopper = threading.Thread(
            target=lambda: (time.sleep(0.08), cancel.set()), daemon=True
        )
        stopper.start()
        adapter = OpenAIChatAdapter(
            base_url=base + "/stall/v1", model="m", stream=True, timeout=5.0
        )
        started = time.monotonic()
        with pytest.raises(ModelRequestError) as cancel_exc:
            adapter.complete_with_context(
                [{"role": "user", "content": "x"}],
                ModelRequestContext(cancel, None),
            )
        stopper.join(timeout=1)
        assert time.monotonic() - started < 1.0
        assert cancel_exc.value.retryable is False

        # Deadline enforcement across slow headers.
        slow_adapter = OpenAIChatAdapter(
            base_url=base + "/slow-headers/v1", model="m", stream=True, timeout=5.0, max_attempts=3
        )
        started = time.monotonic()
        with pytest.raises(ModelRequestError) as dl_exc:
            slow_adapter.complete_with_context(
                [{"role": "user", "content": "x"}],
                ModelRequestContext(None, None, deadline=time.monotonic() + 0.15),
            )
        assert time.monotonic() - started < 1.0
        assert dl_exc.value.kind is ModelErrorKind.DEADLINE_EXCEEDED
        assert dl_exc.value.retryable is False

        # HTTP_TIMING propagates into outer dict and never leaks when unset.
        assert current_timing() is None
        ok_adapter = OpenAIChatAdapter(base_url=base, model="m", stream=True)
        timing: dict = {}
        token = HTTP_TIMING.set(timing)
        try:
            response = ok_adapter.complete([{"role": "user", "content": "hi"}])
        finally:
            HTTP_TIMING.reset(token)
        assert current_timing() is None
        for key in ("request_started_at", "headers_at", "first_byte_at", "ended_at"):
            assert isinstance(timing.get(key), float)
        assert timing["status_code"] == 200
        assert response.metrics["attempt_headers_seconds"] == pytest.approx(
            timing["headers_at"] - timing["request_started_at"], abs=1e-6)
        assert response.metrics["attempt_request_bytes"] == timing["request_bytes"]
        assert not any(key.endswith("_at") for key in response.metrics)

        # Error path also leaves current_timing() as None.
        err_adapter = OpenAIChatAdapter(
            base_url=base + "/too-large/v1", model="m", stream=True
        )
        with pytest.raises(ModelRequestError):
            err_adapter.complete([{"role": "user", "content": "hi"}])
        assert current_timing() is None


def test_anthropic_omits_empty_text_blocks_and_streams_and_retries(web_chat_server, tmp_path):
    base, state = web_chat_server
    with patch("urllib.request.getproxies", return_value={}):
        # Empty string content, empty list text blocks, and empty assistant turns
        # must never produce {"type": "text", "text": ""}.
        adapter = AnthropicMessagesAdapter(
            base_url=base + "/anthropic-empty-check/v1",
            model="claude-sonnet-5-5",
            api_key="ant-key",
            stream=True,
        )
        deltas: list[tuple[str, str]] = []
        adapter.on_delta = lambda s, t: deltas.append((s, t))
        resp = adapter.complete([
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": ""},
            {"role": "user", "content": [{"type": "text", "text": ""}, {"type": "text", "text": "next"}]},
            {"role": "assistant", "content": [{"type": "text", "text": ""}], "tool_calls": [
                {"id": "tu1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}
            ]},
            {"role": "tool", "tool_call_id": "tu1", "content": "ok"},
        ])
        assert resp.text == "clean"
        assert resp.reasoning == "hmm"
        assert deltas == [("reasoning", "hmm"), ("content", "clean")]

        # Retry on 503.
        retry_adapter = AnthropicMessagesAdapter(
            base_url=base + "/anthropic-retry/v1", model="m", stream=True, max_attempts=2
        )
        r_resp = retry_adapter.complete([{"role": "user", "content": "go"}])
        assert r_resp.text == "ok"
        assert r_resp.request_attempts == 2
        assert 0 <= r_resp.metrics["attempt_headers_seconds"] <= r_resp.metrics["elapsed_seconds"] + .001
        assert r_resp.metrics["attempt_request_bytes"] > 0
        _assert_attempt_phases(r_resp)

        # 413 maps to CONTEXT_LIMIT and is not retried.
        err_adapter = AnthropicMessagesAdapter(
            base_url=base + "/anthropic-413/v1", model="m", stream=True, max_attempts=3
        )
        with pytest.raises(ModelRequestError) as e413:
            err_adapter.complete([{"role": "user", "content": "go"}])
        assert e413.value.kind is ModelErrorKind.CONTEXT_LIMIT
        assert e413.value.retryable is False
        assert state["attempts"]["/anthropic-413/v1/messages"] == 1

        # Mid-stream event: error after partial output -> SERVER, retryable=False.
        sse_err_adapter = AnthropicMessagesAdapter(
            base_url=base + "/anthropic-sse-error/v1", model="m", stream=True, max_attempts=3
        )
        with pytest.raises(ModelRequestError) as sse_exc:
            sse_err_adapter.complete([{"role": "user", "content": "go"}])
        assert sse_exc.value.kind is ModelErrorKind.SERVER
        assert sse_exc.value.retryable is False
        assert state["attempts"]["/anthropic-sse-error/v1/messages"] == 1

        # Cancel abort on stalled stream.
        cancel = threading.Event()
        stopper = threading.Thread(
            target=lambda: (time.sleep(0.08), cancel.set()), daemon=True
        )
        stopper.start()
        stall_adapter = AnthropicMessagesAdapter(
            base_url=base + "/anthropic-stall/v1", model="m", stream=True, timeout=5.0
        )
        started = time.monotonic()
        with pytest.raises(ModelRequestError):
            stall_adapter.complete_with_context(
                [{"role": "user", "content": "go"}],
                ModelRequestContext(cancel, None),
            )
        stopper.join(timeout=1)
        assert time.monotonic() - started < 1.0

        # Files & batch_results use oi_core.transport cleanly.
        file_adapter = AnthropicMessagesAdapter(
            base_url=base + "/v1", model="m", api_key="ant-key"
        )
        sample = tmp_path / "note.txt"
        sample.write_text("payload", encoding="utf-8")
        assert file_adapter.upload_file(sample)["id"] == "file_99"
        assert file_adapter.delete_file("f1")["deleted"] is True
        assert "custom_id" in file_adapter.batch_results("b1")


def test_providers_fetch_models_via_httpx_transport(web_chat_server):
    base, state = web_chat_server
    with patch("urllib.request.getproxies", return_value={}):
        models, elapsed = fetch_models(base + "/models-ok", api_key="secret-123", timeout=5.0)
        assert elapsed >= 0.0
        assert len(models) == 1
        assert models[0]["id"] == "m1"
        assert models[0]["provider"] == "acme"
        assert models[0]["vision"] is True
        assert models[0]["reasoning_levels"] == ["low", "high"]
        get_req = next(r for r in state["requests"] if r[0] == "GET" and r[1] == "/models-ok/models")
        lowered_headers = {k.lower(): v for k, v in get_req[2].items()}
        assert lowered_headers.get("authorization") == "Bearer secret-123"

        with pytest.raises(RuntimeError, match="HTTP 401"):
            fetch_models(base + "/models-err", timeout=5.0)

        with pytest.raises(ValueError, match="model catalog is not a list"):
            fetch_models(base + "/models-bad-shape", timeout=5.0)


def test_openai_sse_terminates_immediately_on_done():
    class DoneThenExplodeResponse:
        status_code = 200
        headers = {"Content-Type": "text/event-stream"}
        reason_phrase = "OK"
        extensions = {}

        def iter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"hello"},"finish_reason":"stop"}]}'
            yield ""
            yield "data: [DONE]"
            yield ""
            raise AssertionError("must not read past [DONE] sentinel")

    from contextlib import contextmanager
    from harness.tools.web_chat.model import OpenAIChatAdapter

    @contextmanager
    def fake_stream(*_args, **_kwargs):
        yield DoneThenExplodeResponse()

    adapter = OpenAIChatAdapter(base_url="http://mock.invalid/v1", model="m", stream=True)
    with patch("harness.tools.web_chat.model.stream_request", fake_stream), \
            patch("urllib.request.getproxies", return_value={}):
        resp = adapter.complete([{"role": "user", "content": "x"}])
    assert resp.text == "hello"


def test_openai_retries_empty_stream_response_with_recovery_prompt(monkeypatch):
    from harness.tools.web_chat.model import OpenAIChatAdapter
    from oi_core.contracts import ModelResponse

    adapter = OpenAIChatAdapter(base_url="http://mock.invalid/v1", model="m", stream=True)
    calls = []

    def fake_complete(messages, max_tokens=None, effort=None,
                      cancel_event=None, allow_tool_calls=True):
        calls.append(list(messages))
        if len(calls) == 1:
            return ModelResponse(text="", reasoning="only reasoning", finish_reason="stop")
        return ModelResponse(text="recovered", finish_reason="stop")

    monkeypatch.setattr(adapter, "_complete", fake_complete)
    original = [{"role": "user", "content": "task"}]
    admissions = iter([True, True])
    ctx = ModelRequestContext(None, lambda: next(admissions))
    resp = adapter.complete_with_context(original, ctx)

    assert resp.text == "recovered"
    assert original == [{"role": "user", "content": "task"}]
    assert len(calls) == 2
    assert calls[0] == original
    assert len(calls[1]) == 2
    assert calls[1][-1]["role"] == "user"
    assert "[RUNTIME RECOVERY]" in calls[1][-1]["content"]


@pytest.mark.parametrize(
    ("first_input", "first_output", "first_cache", "attempts", "last_input", "expected"),
    [
        (11, 4, 7, 1, 17, (28, 7, 17, 2)),
        (None, 4, 7, 1, 17, (None, 7, None, 2)),
        (11, None, 7, 1, 17, (28, None, 17, 2)),
        (11, 4, None, 1, 17, (28, 7, None, 2)),
        (0, 0, 0, 1, 17, (17, 3, 10, 2)),
        (11, 4, 7, 2, 17, (None, None, None, 3)),
        (5, 4, 7, 1, 17, (22, 7, None, 2)),
        (11, 4, 7, 1, None, (None, 7, None, 2)),
    ],
)
def test_openai_empty_stream_retry_aggregates_known_usage(
    first_input, first_output, first_cache, attempts, last_input, expected
):
    from oi_core.context import provider_input_tokens

    adapter = OpenAIChatAdapter(base_url="http://mock.invalid/v1", model="m")
    first = ModelResponse(
        text="", reasoning="step", input_tokens=first_input,
        output_tokens=first_output, request_attempts=attempts,
        metrics={} if first_cache is None else {"cache_read_tokens": first_cache},
    )
    final = ModelResponse(
        text="ok", input_tokens=last_input, output_tokens=3,
        metrics={"cache_read_tokens": 10, "ttft_seconds": 0.5},
    )
    with patch.object(adapter, "_complete", side_effect=[first, final]):
        response = adapter.complete_with_context([], ModelRequestContext(None, lambda: True))

    assert (
        response.input_tokens,
        response.output_tokens,
        response.metrics.get("cache_read_tokens"),
        response.request_attempts,
    ) == expected
    assert provider_input_tokens(response) == last_input
    assert response.metrics["ttft_seconds"] == 0.5
    assert response.text == "ok"
    assert ("cache_read_tokens" in response.metrics) is (expected[2] is not None)


def test_openai_empty_stream_retry_admission_denial_reports_first_usage():
    adapter = OpenAIChatAdapter(base_url="http://mock.invalid/v1", model="m")
    first = ModelResponse(text="", input_tokens=11, output_tokens=4)
    admissions = iter((True, False))
    with patch.object(adapter, "_complete", return_value=first) as complete:
        with pytest.raises(ModelRequestError) as caught:
            adapter.complete_with_context([], ModelRequestContext(None, lambda: next(admissions)))

    assert complete.call_count == 1
    assert caught.value.kind is ModelErrorKind.BUDGET_EXCEEDED
    assert caught.value.input_tokens == 11
    assert caught.value.output_tokens == 4
    assert caught.value.request_attempts == 1


@pytest.mark.parametrize(
    ("error_input", "error_output", "expected_input", "expected_output"),
    [
        (13, 6, 24, 10),
        (None, 6, None, 10),
        (13, None, 24, None),
    ],
)
def test_openai_empty_stream_retry_preserves_original_error_and_aggregates_usage(
    error_input, error_output, expected_input, expected_output
):
    adapter = OpenAIChatAdapter(base_url="http://mock.invalid/v1", model="m")
    first = ModelResponse(text="", input_tokens=11, output_tokens=4)
    failure = ModelRequestError(
        "timeout", kind=ModelErrorKind.TIMEOUT, retryable=True,
        request_attempts=1, input_tokens=error_input, output_tokens=error_output,
    )
    with patch.object(adapter, "_complete", side_effect=[first, failure]) as complete:
        with pytest.raises(ModelRequestError) as caught:
            adapter.complete_with_context([], ModelRequestContext(None, lambda: True))

    assert complete.call_count == 2
    assert caught.value is not failure
    assert caught.value.kind is ModelErrorKind.TIMEOUT
    assert caught.value.retryable is True
    assert caught.value.request_attempts == 2
    assert caught.value.input_tokens == expected_input
    assert caught.value.output_tokens == expected_output
    assert failure.request_attempts == 1
    assert failure.input_tokens == error_input
    assert failure.output_tokens == error_output


def test_openai_empty_stream_retry_tool_batch_error_aggregates_usage():
    from oi_core.contracts import MAX_CALLS_PER_RESPONSE, ToolBatchLimitError

    adapter = OpenAIChatAdapter(base_url="http://mock.invalid/v1", model="m")
    first = ModelResponse(text="", input_tokens=11, output_tokens=4)
    failure = ToolBatchLimitError(MAX_CALLS_PER_RESPONSE + 1, 1, 13, 6)
    with patch.object(adapter, "_complete", side_effect=[first, failure]) as complete:
        with pytest.raises(ToolBatchLimitError) as caught:
            adapter.complete_with_context([], ModelRequestContext(None, lambda: True))
    err = caught.value
    assert complete.call_count == 2
    assert err.count == MAX_CALLS_PER_RESPONSE + 1
    assert err.request_attempts == 2
    assert err.input_tokens == 24
    assert err.output_tokens == 10


def test_openai_empty_stream_retry_exhaustion_returns_three_attempt_totals():
    adapter = OpenAIChatAdapter(base_url="http://mock.invalid/v1", model="m")
    responses = [
        ModelResponse(text="", input_tokens=11, output_tokens=4, metrics={"cache_read_tokens": 7}),
        ModelResponse(text="", input_tokens=13, output_tokens=5, metrics={"cache_read_tokens": 6}),
        ModelResponse(
            text="", input_tokens=17, output_tokens=3,
            metrics={"cache_read_tokens": 10, "ttft_seconds": 0.5},
        ),
    ]
    with patch.object(adapter, "_complete", side_effect=responses) as complete:
        response = adapter.complete_with_context([], ModelRequestContext(None, lambda: True))

    assert complete.call_count == 3
    assert response.text == ""
    assert response.input_tokens == 41
    assert response.output_tokens == 12
    assert response.metrics["cache_read_tokens"] == 23
    assert response.metrics["ttft_seconds"] == 0.5
    assert response.request_attempts == 3
