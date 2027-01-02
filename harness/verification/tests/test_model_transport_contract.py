"""Transport contract tests for Commander, ModelClient, and MCPHttpClient."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time
from unittest.mock import patch

import pytest

from adapters.ctf.mcp_http import MCPHttpClient, MCPHttpError, MCPSessionError
from adapters.ctf import ctf_model_client
from adapters.ctf.ctf_model_client import ModelClient
from adapters.model.anthropic_messages import AnthropicMessagesAdapter
from adapters.model.openai_chat import OpenAIChatAdapter
from oi_core.contracts import ModelRequestContext, ModelResponse, ToolResult
from oi_core.engine import AgentRuntime, RuntimeHooks
from oi_core.errors import ModelResponseErrorKind
from oi_core.model_capabilities import ModelCapabilities
from oi_core.orchestration import commander as commander_mod
from oi_core.orchestration.commander import Commander, CommanderConfig, CommanderError
from oi_core.policy import AllowAllPolicy
from oi_core.transport import HTTP_TIMING, close_pooled_clients, dumps_bytes, loads


class _ContractServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False


def _model_adapter(adapter_type, chunks=()):
    adapter = object.__new__(adapter_type)
    adapter.model = "local-fixture"
    adapter.calls = 0
    adapter.input_tokens = 0
    adapter.output_tokens = 0
    adapter.last_ttft = None
    adapter._stream_chunks = lambda _payload, cancel_event=None: iter(chunks)
    adapter._emit_delta = lambda *_args: None
    return adapter


@pytest.fixture
def contract_server():
    """Loopback HTTP server supporting Commander, OpenAI chat, and Streamable MCP."""
    state: dict = {
        "lock": threading.Lock(),
        "requests": [],
        "attempts": 0,
        "mcp_session": "sess-1",
        "mcp_expired_once": False,
        "mcp_expire_status": 404,
        "mcp_sse_mismatch_only": False,
        "stop": threading.Event(),
    }

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def _send(
            self,
            status: int,
            body: bytes,
            *,
            content_type: str = "application/json",
            headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b""
            payload = loads(raw) if raw else {}
            req_headers = {k.lower(): v for k, v in self.headers.items()}
            with state["lock"]:
                state["requests"].append((self.path, req_headers, payload))

            if self.path.startswith("/slow/"):
                state["stop"].wait(4.0)
                return

            if self.path.startswith("/retry/"):
                with state["lock"]:
                    state["attempts"] += 1
                    attempt = state["attempts"]
                if attempt == 1:
                    self._send(
                        429,
                        b'{"error":"rate limited"}',
                        headers={"Retry-After": "0.05"},
                    )
                    return
                if attempt == 2:
                    self._send(503, b'{"error":"service unavailable"}')
                    return
                body = dumps_bytes(
                    {
                        "choices": [
                            {
                                "finish_reason": "stop",
                                "message": {
                                    "role": "assistant",
                                    "content": (
                                        '{"thought":"ok","decisions":'
                                        '[{"action":"hold","target":"T1","reason":"recovered"}]}'
                                    ),
                                },
                            }
                        ],
                        "usage": {"prompt_tokens": 3, "completion_tokens": 4},
                    }
                )
                self._send(200, body)
                return

            if self.path.startswith("/too-big-retry-after/"):
                self._send(
                    429,
                    b'{"error":"slow down"}',
                    headers={"Retry-After": "120"},
                )
                return

            if self.path.startswith("/status-"):
                # Path format: /status-<code>/...
                code_str = self.path.split("/", 2)[1].split("-", 1)[1]
                code = int(code_str)
                err_body = state.get("status_body", b'{"error":"context limit"}')
                self._send(code, err_body)
                return

            if self.path == "/mcp":
                method = payload.get("method")
                req_id = payload.get("id")
                session_hdr = req_headers.get("mcp-session-id", "")
                if method == "initialize":
                    with state["lock"]:
                        sess = state["mcp_session"]
                    resp = dumps_bytes(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "protocolVersion": "2024-11-05",
                                "capabilities": {},
                                "serverInfo": {"name": "contract", "version": "1"},
                            },
                        }
                    )
                    self._send(200, resp, headers={"Mcp-Session-Id": sess})
                    return
                if method == "notifications/initialized":
                    self._send(202, b"")
                    return
                if state.get("mcp_expire_session") and session_hdr == "sess-1":
                    with state["lock"]:
                        state["mcp_session"] = "sess-2"
                    expire_status = int(state.get("mcp_expire_status", 404))
                    self._send(expire_status, b"session expired")
                    return
                if method == "tools/list" and state.get("mcp_sse_id_match"):
                    sse = (
                        'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress","params":{"p":1}}\n\n'
                        'event: message\ndata: {"jsonrpc":"2.0","id":9999,"result":{"tools":[{"name":"wrong"}]}}\n\n'
                        f'event: message\ndata: {{"jsonrpc":"2.0","id":{req_id},"result":{{"tools":[{{"name":"echo"}}]}}}}\n\n'
                        'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/log","params":{"msg":"tail"}}\n\n'
                    ).encode("utf-8")
                    self._send(200, sse, content_type="text/event-stream")
                    return
                if method == "tools/list" and state.get("mcp_sse_mismatch_only"):
                    sse = (
                        'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress","params":{"p":1}}\n\n'
                        'event: message\ndata: {"jsonrpc":"2.0","id":9999,"result":{"tools":[]}}\n\n'
                    ).encode("utf-8")
                    self._send(200, sse, content_type="text/event-stream")
                    return
                self._send(
                    200,
                    dumps_bytes(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "echo_id": req_id,
                                "tools": [{"name": "echo"}],
                                "content": [{"type": "text", "text": "ok"}],
                            },
                        }
                    ),
                )
                return

            self._send(404, b'{"error":"unknown"}')

    server = _ContractServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()
    try:
        with patch("urllib.request.getproxies", return_value={}):
            yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        state["stop"].set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        close_pooled_clients()


def _make_commander(base_url: str, *, max_attempts: int = 3) -> Commander:
    cfg = CommanderConfig(
        base_url=base_url,
        api_key="test-key",
        model="test-model",
        timeout=5.0,
        max_tokens=256,
    )
    return Commander(
        cfg,
        actions={"hold": "hold position"},
        role="Test commander.",
        max_attempts=max_attempts,
    )


def _make_model_client(base_url: str, *, retries: int = 3) -> ModelClient:
    return ModelClient(
        environ={
            "LLM_API_KEY": "test-key",
            "LLM_MODEL": "test-model",
            "LLM_BASE_URL": base_url,
        },
        timeout=5,
        retries=retries,
        max_retry_delay=60,
    )


@pytest.mark.parametrize("client_kind", ["commander", "ctf_model_client"])
def test_cancel_event_aborts_inflight_and_resets_http_timing(contract_server, client_kind):
    base_url, _state = contract_server
    outer_timing = {"outer": True}
    outer_token = HTTP_TIMING.set(outer_timing)
    cancel = threading.Event()
    timer = threading.Timer(0.08, cancel.set)
    timer.start()
    started = time.monotonic()
    try:
        if client_kind == "commander":
            commander = _make_commander(base_url + "/slow/v1", max_attempts=2)
            with pytest.raises(CommanderError, match="cancelled"):
                commander.advise({"turn": 1}, cancel_event=cancel)
        else:
            client = _make_model_client(base_url + "/slow/v1", retries=2)
            content, err = client.complete(
                [{"role": "user", "content": "hi"}], cancel_event=cancel
            )
            assert (content, err) == ("", "[CANCELLED]")
        elapsed = time.monotonic() - started
        assert elapsed < 1.5
        assert HTTP_TIMING.get() is outer_timing
    finally:
        timer.cancel()
        timer.join(timeout=1)
        HTTP_TIMING.reset(outer_token)

    assert HTTP_TIMING.get() is None


def test_model_client_resets_http_timing_on_exception_and_across_runs():
    assert HTTP_TIMING.get() is None

    def exploding_transport(*_args, **_kwargs):
        assert HTTP_TIMING.get() is not None
        raise RuntimeError("boom")

    client = ModelClient(
        transport=exploding_transport,
        environ={
            "LLM_API_KEY": "test-key",
            "LLM_MODEL": "test-model",
            "LLM_BASE_URL": "https://example.invalid/v1",
        },
        retries=1,
    )
    content, err = client.complete([{"role": "user", "content": "hi"}])
    assert content == ""
    assert "boom" in str(err)
    assert HTTP_TIMING.get() is None


@pytest.mark.parametrize("client_kind", ["commander", "ctf_model_client"])
def test_429_retry_after_and_5xx_retry_with_jittered_backoff(contract_server, client_kind):
    base_url, state = contract_server
    backoff_calls: list[tuple[int, float | None]] = []

    if client_kind == "commander":
        real_backoff = commander_mod.jittered_backoff

        def spy_backoff(attempt, **kwargs):
            backoff_calls.append((attempt, kwargs.get("retry_after")))
            return real_backoff(attempt, **kwargs)

        with patch.object(commander_mod, "jittered_backoff", side_effect=spy_backoff):
            advice = _make_commander(base_url + "/retry/v1", max_attempts=3).advise(
                {"turn": 1}
            )
        assert advice.thought == "ok"
        assert advice.decisions[0]["action"] == "hold"
    else:
        real_backoff = ctf_model_client.jittered_backoff

        def spy_backoff(attempt, **kwargs):
            backoff_calls.append((attempt, kwargs.get("retry_after")))
            return real_backoff(attempt, **kwargs)

        with patch.object(ctf_model_client, "jittered_backoff", side_effect=spy_backoff):
            text, err = _make_model_client(base_url + "/retry/v1", retries=3).complete(
                [{"role": "user", "content": "hi"}]
            )
        assert err is None
        assert '"thought":"ok"' in text

    assert state["attempts"] == 3
    assert len(backoff_calls) == 2
    assert backoff_calls[0][0] == 0
    assert backoff_calls[0][1] == pytest.approx(0.05)
    assert backoff_calls[1][0] == 1
    assert backoff_calls[1][1] is None


def test_model_client_aborts_immediately_when_retry_after_exceeds_limit(contract_server):
    base_url, state = contract_server
    client = _make_model_client(base_url + "/too-big-retry-after/v1", retries=3)
    content, err = client.complete([{"role": "user", "content": "hi"}])
    assert content == ""
    assert err.kind == "rate_limit"
    assert err.retry_after == 120.0
    assert len(state["requests"]) == 1


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (413, b'{"error":"payload too large"}'),
        (400, b'{"error":{"message":"maximum context length exceeded"}}'),
        (400, b'{"error":{"message":"prompt is too long"}}'),
    ],
)
@pytest.mark.parametrize("client_kind", ["commander", "ctf_model_client"])
def test_413_and_context_limit_are_not_retried(contract_server, status, body, client_kind):
    base_url, state = contract_server
    state["status_body"] = body
    route = f"{base_url}/status-{status}/v1"

    if client_kind == "commander":
        with pytest.raises(CommanderError, match="context_limit"):
            _make_commander(route, max_attempts=3).advise({"turn": 1})
    else:
        content, err = _make_model_client(route, retries=3).complete(
            [{"role": "user", "content": "hi"}]
        )
        assert content == ""
        assert err.kind == "context_limit"
        assert err.retryable is False
        assert err.status_code == status

    assert len(state["requests"]) == 1


def test_ctf_model_client_empty_string_vs_content_and_tool_call_empty_streak():
    seen_efforts: list[str | None] = []
    responses = iter(
        [
            {"choices": [{"message": {"role": "assistant", "content": ""}}]},
            {"choices": [{"message": {"role": "assistant", "content": "   \n"}}]},
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "type": "function",
                                    "function": {
                                        "name": "bash",
                                        "arguments": '{"command":"id"}',
                                    },
                                }
                            ],
                        }
                    }
                ]
            },
            {"choices": [{"message": {"role": "assistant", "content": ""}}]},
            {"choices": [{"message": {"role": "assistant", "content": "done"}}]},
        ]
    )

    def fake_transport(_url, _key, _method, payload, _timeout, headers=None):
        seen_efforts.append(payload.get("reasoning_effort"))
        return next(responses)

    client = ModelClient(
        transport=fake_transport,
        environ={
            "LLM_API_KEY": "k",
            "LLM_MODEL": "m",
            "LLM_BASE_URL": "https://example.invalid/v1",
            "LLM_REASONING_EFFORT": "high",
            "LLM_REASONING_DOWNGRADE": "1",
        },
        retries=1,
    )

    # Empty string "" and whitespace-only must increment _empty_streak and downgrade effort.
    txt1, err1 = client.once([{"role": "user", "content": "q"}], 100, 10)
    assert txt1 == ""
    assert err1.kind == "incomplete_response"
    assert client._empty_streak == 1

    txt2, err2 = client.once([{"role": "user", "content": "q"}], 100, 10)
    assert txt2 == ""
    assert err2.kind == "incomplete_response"
    assert client._empty_streak == 2

    # Native tool call with content=None must reset _empty_streak.
    txt3, err3 = client.once([{"role": "user", "content": "q"}], 100, 10)
    assert err3 is None
    assert "bash" in txt3
    assert client._empty_streak == 0

    # Empty string again starts streak at 1, then non-empty string resets it to 0.
    txt4, err4 = client.once([{"role": "user", "content": "q"}], 100, 10)
    assert txt4 == ""
    assert err4.kind == "incomplete_response"
    assert client._empty_streak == 1

    txt5, err5 = client.once([{"role": "user", "content": "q"}], 100, 10)
    assert (txt5, err5) == ("done", None)
    assert client._empty_streak == 0

    assert seen_efforts == ["high", "medium", "low", "high", "medium"]


def _reasoning_test_client(transport, *, retries=1, downgrade=False):
    class FastTime:
        @staticmethod
        def monotonic():
            return time.monotonic()

        @staticmethod
        def sleep(_seconds):
            return None

    environ = {
        "LLM_API_KEY": object(),
        "LLM_MODEL": "reasoning-contract-test",
        "LLM_BASE_URL": "https://example.invalid/v1",
        "LLM_REASONING_EFFORT": "max",
    }
    if downgrade:
        environ["LLM_REASONING_DOWNGRADE"] = "1"
    return ModelClient(
        transport=transport,
        environ=environ,
        retries=retries,
        time_module=FastTime(),
    )


def _reasoning_response(content):
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}


def test_model_client_default_reasoning_effort_uses_environment_max():
    payloads = []

    def transport(_url, _token, _method, payload, _timeout, headers=None):
        payloads.append(dict(payload))
        return _reasoning_response("answer")

    client = _reasoning_test_client(transport)

    content, error = client.once([], 128, 10)

    assert (content, error) == ("answer", None)
    assert payloads[0]["reasoning_effort"] == "max"


def test_model_client_explicit_empty_reasoning_effort_is_omitted():
    payloads = []

    def transport(_url, _token, _method, payload, _timeout, headers=None):
        payloads.append(dict(payload))
        return _reasoning_response("answer")

    client = _reasoning_test_client(transport)

    content, error = client.once([], 128, 10, reasoning_effort="")

    assert (content, error) == ("answer", None)
    assert "reasoning_effort" not in payloads[0]


def test_model_client_explicit_complete_isolates_empty_streak_and_retries():
    responses = iter([
        _reasoning_response(""),
        _reasoning_response(""),
        _reasoning_response("answer"),
    ])
    efforts = []

    def transport(_url, _token, _method, payload, _timeout, headers=None):
        efforts.append(payload.get("reasoning_effort"))
        return next(responses)

    client = _reasoning_test_client(transport, retries=3)
    client._empty_streak = 2

    content, error = client.complete([], max_tokens=128, reasoning_effort="max")

    assert (content, error) == ("answer", None)
    assert efforts == ["max", "max", "max"]
    assert client._empty_streak == 2


def test_model_client_strict_max_does_not_downgrade_after_empty_responses():
    responses = iter([
        _reasoning_response(""),
        _reasoning_response(""),
        _reasoning_response("answer"),
    ])
    efforts = []

    def transport(_url, _token, _method, payload, _timeout, headers=None):
        efforts.append(payload.get("reasoning_effort"))
        return next(responses)

    client = _reasoning_test_client(transport, retries=3)

    content, error = client.complete([], max_tokens=128)

    assert (content, error) == ("answer", None)
    assert efforts == ["max", "max", "max"]


def test_model_client_recovers_an_empty_response_without_lowering_max():
    responses = iter([
        _reasoning_response(""),
        _reasoning_response("answer"),
    ])
    payloads = []

    def transport(_url, _token, _method, payload, _timeout, headers=None):
        payloads.append(dict(payload))
        return next(responses)

    client = _reasoning_test_client(transport, retries=3)
    original = [{"role": "user", "content": "task"}]
    content, error = client.complete(original, max_tokens=128)

    assert (content, error) == ("answer", None)
    assert [payload["reasoning_effort"] for payload in payloads] == ["max", "max"]
    assert payloads[0]["messages"] == original
    assert len(payloads[1]["messages"]) == len(original) + 1
    recovery = payloads[1]["messages"][-1]
    assert recovery["role"] == "user"
    assert "RUNTIME RECOVERY" in recovery["content"]
    assert original == [{"role": "user", "content": "task"}]


def test_model_client_legacy_downgrade_requires_explicit_opt_in():
    responses = iter([
        _reasoning_response(""),
        _reasoning_response(""),
        _reasoning_response("answer"),
    ])
    efforts = []

    def transport(_url, _token, _method, payload, _timeout, headers=None):
        efforts.append(payload.get("reasoning_effort"))
        return next(responses)

    client = _reasoning_test_client(transport, retries=3, downgrade=True)

    content, error = client.complete([], max_tokens=128, reasoning_effort="max")

    assert (content, error) == ("answer", None)
    assert efforts == ["max", "high", "medium"]


def test_model_client_explicit_empty_complete_keeps_main_empty_streak():
    responses = iter([_reasoning_response("")] * 3)
    payloads = []

    def transport(_url, _token, _method, payload, _timeout, headers=None):
        payloads.append(dict(payload))
        return next(responses)

    client = _reasoning_test_client(transport, retries=3)
    client._empty_streak = 2

    content, error = client.complete([], max_tokens=128, reasoning_effort="")

    assert content == ""
    assert error.kind == "incomplete_response"
    assert all("reasoning_effort" not in payload for payload in payloads)
    assert client._empty_streak == 2


def test_mcp_http_concurrent_next_id_lock(contract_server):
    base_url, state = contract_server
    client = MCPHttpClient(base_url + "/mcp", token="tok", timeout=5)
    client.initialize()
    state["requests"].clear()

    workers = 12
    barrier = threading.Barrier(workers)
    results: list[int] = []
    errors: list[BaseException] = []
    results_lock = threading.Lock()

    def worker():
        try:
            barrier.wait(timeout=2)
            res = client.request("tools/list")
            with results_lock:
                results.append(res["echo_id"])
        except BaseException as exc:  # pragma: no cover
            with results_lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert errors == []
    assert len(results) == workers
    assert len(set(results)) == workers
    sent_ids = [
        req[2]["id"] for req in state["requests"] if req[2].get("method") == "tools/list"
    ]
    assert sorted(sent_ids) == sorted(results)


def test_mcp_http_sse_matches_jsonrpc_id_and_ignores_notifications(contract_server):
    base_url, state = contract_server
    state["mcp_sse_id_match"] = True
    client = MCPHttpClient(base_url + "/mcp", token="tok", timeout=5)
    client.initialize()

    tools = client.list_tools()
    assert tools == [{"name": "echo"}]

    state["mcp_sse_id_match"] = False
    state["mcp_sse_mismatch_only"] = True
    with pytest.raises(MCPHttpError, match="no matching message"):
        client.request("tools/list")


@pytest.mark.parametrize("expire_status", [404, 400])
def test_mcp_http_expired_session_reinitializes_idempotent_only(
    contract_server, expire_status
):
    base_url, state = contract_server
    state["mcp_expire_session"] = True
    state["mcp_expire_status"] = expire_status
    client = MCPHttpClient(base_url + "/mcp", token="tok", timeout=5)
    client.initialize()
    assert client.session_id == "sess-1"

    # Idempotent tools/list detects expired session, re-initializes once, and succeeds.
    tools = client.list_tools()
    assert tools == [{"name": "echo"}]
    assert client.session_id == "sess-2"

    # Non-idempotent call_tool must NOT replay if session expires again.
    state["mcp_session"] = "sess-1"
    with client._lock:
        client.session_id = "sess-1"
    before_calls = len(state["requests"])
    with pytest.raises(MCPSessionError) as caught:
        client.call_tool("echo", {"x": 1})
    assert caught.value.session_invalid is True
    assert len(state["requests"]) == before_calls + 1


def _openai_arguments_response(raw: str, streaming: bool):
    adapter = _model_adapter(OpenAIChatAdapter)
    call_item = {
        "id": "openai-call", "type": "function",
        "function": {"name": "read_file", "arguments": raw},
    }
    if streaming:
        chunk = {"choices": [{"delta": {"tool_calls": [
            {"index": 0, **call_item},
        ]}, "finish_reason": "tool_calls"}]}
        adapter._stream_chunks = lambda _payload, cancel_event=None: iter([chunk])
        return adapter._stream_response({}, time.monotonic())
    return adapter._response_from_blocking({
        "choices": [{"message": {"tool_calls": [call_item]}}],
    }, 0.01)


def _openai_blocking_call():
    return {
        "id": "blocked-call", "type": "function",
        "function": {"name": "read_file", "arguments": "{}"},
    }


def _openai_complete_with_local_transport(*, streaming: bool,
                                          capabilities: ModelCapabilities,
                                          blocking_fallback: bool = False):
    adapter = OpenAIChatAdapter(
        base_url="http://local.test",
        model="local-fixture",
        api_key="",
        timeout=1,
        stream=streaming,
        reasoning_effort="",
        max_attempts=1,
        gateway_session_id="contract-test",
    )
    adapter.capabilities = capabilities
    payloads = []
    if streaming:
        def stream_chunks(payload, cancel_event=None):
            payloads.append(dict(payload))
            if blocking_fallback:
                yield {
                    "__blocking__": {
                        "choices": [{"message": {"content": "answer"},
                                     "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                    }
                }
            else:
                yield {
                    "choices": [{"delta": {"content": "answer"},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                }

        adapter._stream_chunks = stream_chunks
    else:
        def post(payload):
            payloads.append(dict(payload))
            return {
                "choices": [{"message": {"content": "answer"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }

        adapter._post = post
    response = adapter._complete(
        [{"role": "user", "content": "hello"}],
        max_tokens=128,
        allow_tool_calls=False,
    )
    assert len(payloads) == 1
    return response, payloads[0]


@pytest.mark.parametrize(("streaming", "capability_limit", "effective", "clamped",
                          "blocking_fallback"), [
    (False, 32, 32, True, False),
    (True, 32, 32, True, False),
    (False, None, 128, False, False),
    (True, None, 128, False, False),
    pytest.param(True, 32, 32, True, True, id="stream_blocking_fallback"),
])
def test_openai_complete_records_output_limit_metrics(streaming, capability_limit,
                                                       effective, clamped,
                                                       blocking_fallback):
    response, payload = _openai_complete_with_local_transport(
        streaming=streaming,
        capabilities=ModelCapabilities(max_output_tokens=capability_limit),
        blocking_fallback=blocking_fallback,
    )

    metrics = response.metrics
    assert type(payload["max_tokens"]) is int
    assert type(metrics["requested_output_tokens"]) is int
    assert type(metrics["effective_output_tokens"]) is int
    assert type(metrics["output_limit_clamped"]) is bool
    assert metrics["requested_output_tokens"] == 128
    assert metrics["effective_output_tokens"] == effective
    assert metrics["output_limit_clamped"] is clamped
    assert payload["max_tokens"] == metrics["effective_output_tokens"]


@pytest.mark.parametrize(("choice", "error_kind", "finish_reason"), [
    ({"finish_reason": "content_filter",
      "message": {"content": "partial", "tool_calls": [_openai_blocking_call()]}},
     ModelResponseErrorKind.PROVIDER_CONTENT_FILTER.value, "content_filter"),
    ({"finish_reason": "stop",
      "message": {"refusal": "cannot help", "tool_calls": [_openai_blocking_call()]}},
     ModelResponseErrorKind.MODEL_REFUSAL.value, "stop"),
    ({"finish_reason": "refusal", "message": {}},
     ModelResponseErrorKind.MODEL_REFUSAL.value, "refusal"),
])
def test_openai_nonstream_blocking_response_classifies_provider_signal(
        choice, error_kind, finish_reason):
    adapter = _model_adapter(OpenAIChatAdapter)
    response = adapter._response_from_blocking({"choices": [choice]}, 0.01)
    assert response.blocked is True
    assert response.error_kind == error_kind
    assert response.finish_reason == finish_reason
    assert response.tool_calls == ()


def test_openai_plain_text_refusal_without_provider_signal_stays_observable_text():
    """A natural-language refusal is not guessed as a safety signal."""
    adapter = _model_adapter(OpenAIChatAdapter)
    response = adapter._response_from_blocking({
        "choices": [{
            "finish_reason": "stop",
            "message": {"content": "不能提供。"},
        }],
    }, 0.01)
    assert response.blocked is False
    assert response.error_kind == ""
    assert response.text == "不能提供。"
    assert response.tool_calls == ()


@pytest.mark.parametrize("finish_reason", ["content_filter", "refusal"])
def test_openai_stream_finish_reason_blocks_tool_calls(finish_reason):
    adapter = _model_adapter(OpenAIChatAdapter)
    adapter._stream_chunks = lambda _payload, cancel_event=None: iter([{
        "choices": [{
            "delta": {"content": "partial", "tool_calls": [{
                "index": 0, **_openai_blocking_call(),
            }]},
            "finish_reason": finish_reason,
        }],
    }])
    response = adapter._stream_response({}, time.monotonic())
    expected = (ModelResponseErrorKind.PROVIDER_CONTENT_FILTER.value
                if finish_reason == "content_filter"
                else ModelResponseErrorKind.MODEL_REFUSAL.value)
    assert response.blocked is True
    assert response.error_kind == expected
    assert response.finish_reason == finish_reason
    assert response.tool_calls == ()


def test_openai_stream_delta_refusal_is_blocked():
    adapter = _model_adapter(OpenAIChatAdapter)
    adapter._stream_chunks = lambda _payload, cancel_event=None: iter([{
        "choices": [{"delta": {"refusal": "cannot help"},
                     "finish_reason": "stop"}],
    }])
    response = adapter._stream_response({}, time.monotonic())
    assert response.blocked is True
    assert response.error_kind == ModelResponseErrorKind.MODEL_REFUSAL.value
    assert response.finish_reason == "stop"
    assert response.text == "cannot help"
    assert response.tool_calls == ()


@pytest.mark.parametrize(("stop_reason", "stop_details"), [
    ("refusal", None),
    ("end_turn", {"type": "refusal"}),
])
def test_anthropic_nonstream_refusal_is_not_a_normal_stop(stop_reason, stop_details):
    adapter = _model_adapter(AnthropicMessagesAdapter)
    body = {
        "content": [{"type": "text", "text": "cannot help"},
                    {"type": "tool_use", "id": "blocked-call",
                     "name": "read_file", "input": {}}],
        "stop_reason": stop_reason,
    }
    if stop_details is not None:
        body["stop_details"] = stop_details
    response = adapter._from_message(body, 0.01, False)
    assert response.blocked is True
    assert response.error_kind == ModelResponseErrorKind.MODEL_REFUSAL.value
    assert response.finish_reason == "refusal"
    assert response.tool_calls == ()


@pytest.mark.parametrize("delta", [
    {"stop_reason": "refusal"},
    {"stop_reason": "end_turn", "stop_details": {"type": "refusal"}},
])
def test_anthropic_stream_message_delta_refusal_is_blocked(delta):
    adapter = _model_adapter(AnthropicMessagesAdapter)
    adapter._stream_chunks = lambda _payload, cancel_event=None: iter([
        {"type": "message_start", "message": {"usage": {}}},
        {"type": "message_delta", "delta": delta, "usage": {}},
        {"type": "message_stop"},
    ])
    response = adapter._stream_response({}, time.monotonic())
    assert response.blocked is True
    assert response.error_kind == ModelResponseErrorKind.MODEL_REFUSAL.value
    assert response.finish_reason == "refusal"
    assert response.tool_calls == ()


def test_reasoning_only_adapter_response_is_incomplete_reasoning():
    adapter = _model_adapter(OpenAIChatAdapter)
    response = adapter._response_from_blocking({
        "choices": [{"finish_reason": "stop",
                     "message": {"content": "", "reasoning_content": "think"}}],
    }, 0.01)
    assert response.incomplete is True
    assert response.error_kind == ModelResponseErrorKind.INCOMPLETE_REASONING.value


@pytest.mark.parametrize("finish_reason", ["length", "max_tokens"])
def test_openai_truncated_empty_response_is_not_retried_as_empty(finish_reason):
    adapter = _model_adapter(OpenAIChatAdapter)
    seen_messages = []
    reservations = []

    def complete(messages, *_args, **_kwargs):
        seen_messages.append([dict(item) for item in messages])
        return ModelResponse(text="", finish_reason=finish_reason)

    adapter._complete = complete
    context = ModelRequestContext(
        cancel_event=None,
        reserve_attempt=lambda: not reservations.append(True),
    )

    response = adapter.complete_with_context(
        [{"role": "user", "content": "solve"}], context)

    assert len(seen_messages) == 1
    assert len(reservations) == 1
    assert response.text == ""
    assert response.finish_reason == finish_reason


def test_anthropic_reasoning_only_adapter_response_is_incomplete_reasoning():
    adapter = _model_adapter(AnthropicMessagesAdapter)
    response = adapter._from_message({
        "content": [{"type": "thinking", "thinking": "think"}],
        "stop_reason": "end_turn",
    }, 0.01, False)
    assert response.incomplete is True
    assert response.error_kind == ModelResponseErrorKind.INCOMPLETE_REASONING.value


def test_model_blocked_event_and_run_summary_keep_response_error_kind():
    class Model:
        def complete(self, _messages):
            return ModelResponse(
                text="cannot help",
                history_items=({"role": "assistant", "content": "cannot help"},),
                blocked=True,
                error_kind=ModelResponseErrorKind.MODEL_REFUSAL.value,
            )

        @staticmethod
        def format_tool_results(_results):
            return ()

    class Tools:
        def execute(self, _call):
            raise AssertionError("blocked response must not execute tools")

    events = []
    result = AgentRuntime(
        Model(), Tools(), [], policy=AllowAllPolicy(),
        hooks=RuntimeHooks(on_event=events.append),
    ).run()
    blocked = next(event for event in events if event.kind == "model_blocked")
    summary = next(event for event in events if event.kind == "run_summary")
    assert blocked.payload["error_kind"] == ModelResponseErrorKind.MODEL_REFUSAL.value
    assert summary.payload["error_kind"] == ModelResponseErrorKind.MODEL_REFUSAL.value
    assert result.error_kind == ModelResponseErrorKind.MODEL_REFUSAL.value


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(("raw", "problem"), [
    ("{}", ""),
    ("", "incomplete or invalid JSON"),
    ('{"path":', "incomplete or invalid JSON"),
    ("[]", "received array"),
    ("null", "received null"),
    ("7", "received number"),
    ('"text"', "received string"),
])
def test_openai_tool_arguments_distinguish_objects_syntax_and_scalars(
        streaming, raw, problem):
    response = _openai_arguments_response(raw, streaming)
    call, = response.tool_calls
    if problem:
        assert problem in call.argument_error
        assert call.arguments == {}
    else:
        assert call.argument_error == ""
        assert call.arguments == {}


@pytest.mark.parametrize("streaming", [False, True])
def test_openai_missing_arguments_remains_distinct_from_empty_json(streaming):
    adapter = _model_adapter(OpenAIChatAdapter)
    item = {"id": "openai-call", "type": "function",
            "function": {"name": "read_file"}}
    if streaming:
        chunk = {"choices": [{"delta": {"tool_calls": [
            {"index": 0, **item},
        ]}, "finish_reason": "tool_calls"}]}
        adapter._stream_chunks = lambda _payload, cancel_event=None: iter([chunk])
        response = adapter._stream_response({}, time.monotonic())
    else:
        response = adapter._response_from_blocking({
            "choices": [{"message": {"tool_calls": [item]}}],
        }, 0.01)
    call, = response.tool_calls
    assert call.argument_error == "" and call.arguments == {}


def _anthropic_stream_arguments_response(raw: str):
    adapter = _model_adapter(AnthropicMessagesAdapter)
    chunks = [
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "tool_use", "id": "anthropic-call", "name": "read_file"}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "input_json_delta", "partial_json": raw}},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
    ]
    adapter._stream_chunks = lambda _payload, cancel_event=None: iter(chunks)
    return adapter._stream_response({}, time.monotonic())


@pytest.mark.parametrize(("raw", "problem"), [
    ("{}", ""),
    ("", "incomplete or invalid JSON"),
    ('{"path":', "incomplete or invalid JSON"),
    ("[]", "received array"),
    ("null", "received null"),
    ("7", "received number"),
    ('"text"', "received string"),
])
def test_anthropic_streaming_tool_input_distinguishes_objects_syntax_and_scalars(
        raw, problem):
    response = _anthropic_stream_arguments_response(raw)
    call, = response.tool_calls
    if problem:
        assert problem in call.argument_error
        assert call.arguments == {}
    else:
        assert call.argument_error == ""
        assert call.arguments == {}


@pytest.mark.parametrize("streaming", [False, True])
def test_anthropic_missing_tool_input_remains_distinct_from_empty_text(streaming):
    adapter = _model_adapter(AnthropicMessagesAdapter)
    if streaming:
        chunks = [
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "tool_use", "id": "anthropic-call",
                               "name": "read_file"}},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
        ]
        adapter._stream_chunks = lambda _payload, cancel_event=None: iter(chunks)
        response = adapter._stream_response({}, time.monotonic())
    else:
        response = adapter._from_message({
            "content": [{"type": "tool_use", "id": "anthropic-call",
                         "name": "read_file"}],
            "stop_reason": "tool_use",
        }, 0.01, False)
    call, = response.tool_calls
    assert call.argument_error == "" and call.arguments == {}


@pytest.mark.parametrize(("value", "problem"), [
    ({}, ""),
    ([], "received array"),
    (None, "received null"),
    (9, "received number"),
    ("text", "received string"),
    ("{", "received string"),
])
def test_anthropic_nonstream_tool_input_requires_a_json_object(value, problem):
    adapter = _model_adapter(AnthropicMessagesAdapter)
    response = adapter._from_message({
        "content": [{"type": "tool_use", "id": "anthropic-call",
                     "name": "read_file", "input": value}],
        "stop_reason": "tool_use",
    }, 0.01, False)
    call, = response.tool_calls
    if problem:
        assert problem in call.argument_error
        assert call.arguments == {}
    else:
        assert call.argument_error == ""
        assert call.arguments == {}


def test_valid_custom_raw_argument_is_not_a_parse_error():
    response = _openai_arguments_response('{"_raw":"valid user value"}', False)
    call, = response.tool_calls
    assert call.argument_error == ""
    assert call.arguments == {"_raw": "valid user value"}


def test_provider_tool_receipts_preserve_identity_output_and_error_state():
    result = ToolResult("call-1", "read_file", "original output", "failed",
                        "original error", side_effect_unknown=True)
    openai = _model_adapter(OpenAIChatAdapter)
    receipt, = openai.format_tool_results([result])
    assert receipt["tool_call_id"] == "call-1"
    assert receipt["content"] == "original output"
    assert receipt["is_error"] is True

    system, messages = AnthropicMessagesAdapter._convert_messages([
        {"role": "assistant", "tool_calls": [{
            "id": "call-1", "function": {"name": "read_file", "arguments": "{}"},
        }]},
        {"role": "tool", "tool_call_id": receipt["tool_call_id"],
         "content": receipt["content"], "is_error": receipt["is_error"]},
    ])
    assert system == []
    tool_use, = messages[0]["content"]
    tool_result, = messages[1]["content"]
    assert tool_use["id"] == tool_result["tool_use_id"] == "call-1"
    assert tool_result["content"] == "original output"
    assert tool_result["is_error"] is True


def test_mixed_provider_batch_returns_one_paired_result_per_call():
    adapter = _model_adapter(OpenAIChatAdapter)
    response = adapter._response_from_blocking({
        "choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [
            {"id": "bad-call", "function": {"name": "read_file", "arguments": "{"}},
            {"id": "good-call", "function": {
                "name": "read_file", "arguments": '{"path":"fixture.txt"}',
            }},
        ]}}],
    }, 0.01)

    class Model:
        def __init__(self):
            self.responses = [response, ModelResponse(text="done")]

        def complete(self, _messages):
            return self.responses.pop(0)

        @staticmethod
        def format_tool_results(results):
            return tuple({"role": "tool", "tool_call_id": item.call_id,
                          "content": item.model_content,
                          "is_error": item.status != "completed"}
                         for item in results)

    class Tools:
        def __init__(self):
            self.calls = []

        def execute(self, call):
            self.calls.append(call)
            return "fixture contents"

    tools = Tools()
    result = AgentRuntime(Model(), tools, [], policy=AllowAllPolicy()).run()

    assert [item.call_id for item in result.tool_results] == ["bad-call", "good-call"]
    assert result.tool_results[0].status == "rejected"
    assert "complete JSON object" in result.tool_results[0].error
    assert result.tool_results[0].output == result.tool_results[0].error
    assert result.tool_results[0].side_effect_unknown is False
    assert result.tool_results[1].status == "completed"
    assert [call.id for call in tools.calls] == ["good-call"]
