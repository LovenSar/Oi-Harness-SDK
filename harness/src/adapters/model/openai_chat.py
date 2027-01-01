"""OpenAI-compatible chat adapter with streaming, reasoning and tool calls.

Configuration comes from the environment so no credential is written to a file:

* ``OI_WEB_BASE_URL``       default ``https://opencode.ai/inference/go/openai/v1``
* ``OI_WEB_MODEL``          default ``deepseek-v4.1-flash``
* ``OI_WEB_API_KEY``        falls back to ``LLM_API_KEY``
* ``OI_WEB_TIMEOUT``        falls back to ``LLM_TIMEOUT``
* ``OI_WEB_MAX_TOKENS``     falls back to ``LLM_MAX_TOKENS``
* ``OI_WEB_REASONING``      falls back to ``LLM_REASONING_EFFORT``; default ``low``
* ``OI_WEB_STREAM``         ``0`` disables streaming; default on
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import replace
import os
import socket
import threading
import time
from typing import Any, Callable, Mapping, Sequence
from uuid import uuid4

import httpx

from oi_core.contracts import (
    ModelEvent,
    ModelResponse,
    ToolBatchLimitError,
    ToolCall,
    ToolResult,
    _decode_tool_arguments,
)
from oi_core.errors import ModelErrorKind, ModelRequestError, ModelResponseErrorKind
from oi_core.engine.intent import TRUNCATION_FINISH_REASONS
from oi_core.gateway_headers import gateway_session_headers
from oi_core.model_capabilities import (
    ModelCapabilities,
    capabilities_from_catalog,
    catalog_entry,
    resolve_model_capabilities,
)
from oi_core.transport import (
    HTTP_TIMING,
    MAX_ERROR_BODY_BYTES,
    MAX_HTTP_BODY_BYTES,
    RequestCancelledError,
    classify_http_status,
    current_timing,
    dumps,
    dumps_bytes,
    iter_sse_events,
    jittered_backoff,
    loads,
    openai_chat_base,
    parse_retry_after,
    read_bounded_bytes,
    request_bytes,
    sleep_with_cancel,
    stream_request,
)
from oi_core.tools import tool_input_json_schema

DEFAULT_BASE_URL = "https://opencode.ai/inference/go/openai/v1"
DEFAULT_MODEL = "deepseek-v4.1-flash"
DEFAULT_REASONING_EFFORT = "low"
DEFAULT_OUTPUT_TOKENS = 4096
DEFAULT_MAX_ATTEMPTS = 3
MAX_EMPTY_RESPONSE_RETRIES = 2
EMPTY_RESPONSE_RECOVERY = (
    "[RUNTIME RECOVERY] The previous turn contained reasoning but no visible "
    "assistant text and no tool call. Continue from the current state: call "
    "the next tool, or if the work is truly finished write the final answer."
)

TOOL_DESCRIPTIONS = {
    "bash": "Run a shell command in the workspace and return stdout/stderr.",
    "job": "Run and manage a long-running shell command as a background job. "
           "Use action=start with command to launch, action=status with job_id "
           "and wait_seconds to wait for completion and read the log tail, and "
           "action=stop to terminate. Prefer this over blocking bash or "
           "hand-rolled shell background polling for builds, pulls and exports.",
    "read_file": "Read a UTF-8 text file inside the workspace.",
    "write_file": "Write a UTF-8 text file inside the workspace. "
                  "Pass expected_sha256 to guard an overwrite.",
    "list_dir": "List entries of a directory inside the workspace.",
}

# The kernel validates these as numbers. Declaring them as strings makes models
# send "120" and the call is rejected before the executor ever sees it.
INTEGER_ARGUMENTS = frozenset({
    "timeout", "max_chars", "max_turns", "wait_seconds", "tail_lines",
    "max_request_attempts", "max_model_tokens",
})

ARGUMENT_DESCRIPTIONS = {
    "command": "Shell command to run.",
    "action": "Job action: start, status or stop.",
    "job_id": "Background job id returned by action=start.",
    "wait_seconds": "For status: seconds to wait for completion (max 600).",
    "tail_lines": "For status: log tail lines to return (default 40).",
    "timeout": "Timeout in seconds (integer, 1-300); default 60.",
    "path": "Path inside the workspace.",
    "content": "UTF-8 text to write.",
    "max_chars": "Maximum characters to return (integer, default 20000).",
    "expected_sha256": "Expected SHA-256 of the current file; "
                       "use 'missing' for a new file.",
    "task": "Task for the child agent.",
    "label": "Short label for the child.",
    "max_turns": "Maximum model turns for the child (integer).",
    "max_request_attempts": "Maximum model request attempts for the child (integer).",
    "max_model_tokens": "Maximum model tokens for the child (integer).",
}

DeltaCallback = Callable[[str, str], None]

_CATEGORY_TO_KIND = {
    "context_limit": ModelErrorKind.CONTEXT_LIMIT,
    "auth": ModelErrorKind.AUTHENTICATION,
    "rate_limit": ModelErrorKind.RATE_LIMIT,
    "timeout": ModelErrorKind.TIMEOUT,
    "server": ModelErrorKind.SERVER,
    "invalid_request": ModelErrorKind.INVALID_REQUEST,
    "unknown": ModelErrorKind.UNKNOWN,
}

_REQUEST_DEADLINE: ContextVar[float | None] = ContextVar(
    "_web_chat_request_deadline", default=None
)
_REQUEST_RESERVE: ContextVar[Callable[[], bool] | None] = ContextVar(
    "_web_chat_request_reserve", default=None
)
_REQUEST_CANCEL: ContextVar[Any] = ContextVar(
    "_web_chat_request_cancel", default=None
)
_REQUEST_ATTEMPTS: ContextVar[list[int] | None] = ContextVar(
    "_web_chat_request_attempts", default=None
)
_REQUEST_OBSERVE: ContextVar[Callable[[str, Mapping[str, Any]], None] | None] = ContextVar(
    "_web_chat_request_observe", default=None
)
_REQUEST_MODEL_EVENT: ContextVar[Callable[[ModelEvent], None] | None] = ContextVar(
    "_web_chat_request_model_event", default=None
)


def resolve_default_config(env: Mapping[str, str] | None = None) -> tuple[str, str]:
    """Resolve base URL and model as one group so providers cannot be mixed."""
    source = os.environ if env is None else env
    if any(str(source.get(name) or "").strip()
           for name in ("OI_WEB_BASE_URL", "OI_WEB_MODEL")):
        base = str(source.get("OI_WEB_BASE_URL") or "").strip() or DEFAULT_BASE_URL
        model = str(source.get("OI_WEB_MODEL") or "").strip() or DEFAULT_MODEL
    elif any(str(source.get(name) or "").strip()
             for name in ("LLM_BASE_URL", "LLM_MODEL")):
        base = str(source.get("LLM_BASE_URL") or "").strip() or DEFAULT_BASE_URL
        model = str(source.get("LLM_MODEL") or "").strip() or DEFAULT_MODEL
    else:
        base, model = DEFAULT_BASE_URL, DEFAULT_MODEL
    return base, model


def _report_observation(kind: str, **payload: Any) -> None:
    observer = _REQUEST_OBSERVE.get()
    if observer is None:
        return
    try:
        observer(kind, payload)
    except Exception:
        pass


def _emit_model_event(kind: str, *, text: str = "",
                      payload: Mapping[str, Any] | None = None) -> None:
    """把上游流式增量转成 ModelEvent 交给内核回调；异常不影响请求主流程。"""
    emitter = _REQUEST_MODEL_EVENT.get()
    if emitter is None:
        return
    try:
        emitter(ModelEvent(kind, text=text, payload=dict(payload or {})))
    except Exception:
        pass


def _clean_text(value: Any) -> str:
    """Drop lone surrogates so the string is safe for UTF-8 files and logs."""
    text = str(value or "")
    return text.encode("utf-8", "replace").decode("utf-8")


def _message_refusal(message: Mapping[str, Any]) -> str:
    direct = message.get("refusal")
    if direct:
        return _clean_text(direct)
    content = message.get("content")
    if not isinstance(content, list):
        return ""
    return "".join(
        _clean_text(item.get("refusal") or item.get("text"))
        for item in content
        if isinstance(item, Mapping) and item.get("type") == "refusal"
    )


def _response_error_kind(finish_reason: str, refusal: str = "") -> str:
    if finish_reason == "content_filter":
        return ModelResponseErrorKind.PROVIDER_CONTENT_FILTER.value
    if finish_reason == "refusal" or refusal:
        return ModelResponseErrorKind.MODEL_REFUSAL.value
    return ""


def _response_usage(
    replies: Sequence[ModelResponse | ModelRequestError | ToolBatchLimitError],
) -> tuple[int, int | None, int | None, int | None]:
    attempts = sum(item.request_attempts for item in replies)
    sent = [item for item in replies if item.request_attempts > 0]
    if len(sent) != attempts:
        # HTTP 重试仅返回末次用量，次数与响应条目数不一致时总量未知。
        return attempts, None, None, None

    def total(values: Sequence[int | None]) -> int | None:
        result = 0
        for value in values:
            if type(value) is not int or value < 0:
                return None
            result += value
        return result

    def cache_total() -> int | None:
        result = 0
        for item in sent:
            if not isinstance(item, ModelResponse) or item.input_tokens is None:
                return None
            value = item.metrics.get("cache_read_tokens")
            if type(value) is not int or not 0 <= value <= item.input_tokens:
                return None
            result += value
        return result

    return (
        attempts,
        total([item.input_tokens for item in sent]),
        total([item.output_tokens for item in sent]),
        cache_total(),
    )


def _aggregate_response(replies: Sequence[ModelResponse]) -> ModelResponse:
    if len(replies) == 1 and replies[-1].request_attempts <= 1:
        return replies[-1]
    response = replies[-1]
    attempts, input_tokens, output_tokens, cache_tokens = (
        _response_usage(replies)
    )
    metrics = dict(response.metrics)
    metrics.pop("usage_covered_attempts", None)
    if input_tokens is not None and output_tokens is not None:
        metrics["usage_covered_attempts"] = attempts
    metrics["last_request_input_tokens"] = response.input_tokens
    if cache_tokens is not None:
        metrics["cache_read_tokens"] = cache_tokens
    else:
        metrics.pop("cache_read_tokens", None)
    return replace(
        response,
        request_attempts=attempts,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        metrics=metrics,
    )


def _aggregate_request_error(
    replies: Sequence[ModelResponse],
    exc: ModelRequestError | ToolBatchLimitError,
) -> ModelRequestError | ToolBatchLimitError:
    if not replies and (
        exc.request_attempts <= 1
        or (exc.input_tokens is None and exc.output_tokens is None)
    ):
        return exc
    attempts, input_tokens, output_tokens, _ = _response_usage(
        (*replies, exc)
    )
    if isinstance(exc, ToolBatchLimitError):
        return ToolBatchLimitError(
            exc.count, attempts, input_tokens, output_tokens
        )
    return ModelRequestError(
        str(exc),
        kind=exc.kind,
        retryable=exc.retryable,
        status_code=exc.status_code,
        retry_after=exc.retry_after,
        request_attempts=attempts,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )


def _cache_metrics(usage: Mapping[str, Any]) -> dict[str, int]:
    """Cached tokens are a subset of prompt tokens. Missing is distinct from zero."""
    details = usage.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, Mapping) else None
    total = usage.get("prompt_tokens")
    if type(total) is int and type(cached) is int and 0 <= cached <= total:
        return {"cache_read_tokens": cached}
    return {}


def _attempt_metrics(timing: Mapping[str, Any]) -> dict[str, int | float]:
    """Project only the successful HTTP attempt from this call's timing sink."""
    start = timing.get("request_started_at")
    headers = timing.get("headers_at")
    size = timing.get("request_bytes")
    if (type(start) is not float or type(headers) is not float
            or not 0 <= start <= headers <= time.monotonic()
            or type(size) is not int or not 0 <= size < 2**63
            or type(timing.get("status_code")) is not int
            or not 200 <= timing["status_code"] < 300):
        return {}
    result = {"attempt_headers_seconds": round(headers - start, 6), "attempt_request_bytes": size}
    ready = timing.get("send_started_at")
    sent = timing.get("body_sent_at")
    if type(ready) is float and type(sent) is float and start <= ready <= sent <= headers:
        result.update(attempt_prepare_seconds=round(ready - start, 6),
                      attempt_send_seconds=round(sent - ready, 6),
                      attempt_wait_headers_seconds=round(headers - sent, 6))
    return result


def tool_schemas(specs: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Build OpenAI function schemas from kernel ToolSpec objects."""
    schemas: list[dict[str, Any]] = []
    for name, spec in specs.items():
        parameters = tool_input_json_schema(spec)
        if parameters is None:
            properties = {}
            for field in (*spec.required, *spec.optional):
                numeric = field in INTEGER_ARGUMENTS and field not in spec.required
                entry = {"type": "integer" if numeric else "string"}
                if field in getattr(spec, "array_fields", ()):
                    entry = {"type": "array", "items": {}}
                elif field in ARGUMENT_DESCRIPTIONS and (field not in INTEGER_ARGUMENTS or numeric):
                    entry["description"] = ARGUMENT_DESCRIPTIONS[field]
                properties[field] = entry
            parameters = {
                "type": "object",
                "properties": properties,
                "required": list(spec.required),
            }
        schemas.append({
            "type": "function",
            "function": {
                "name": name,
                "description": TOOL_DESCRIPTIONS.get(name, name),
                "parameters": parameters,
            },
        })
    return schemas


def _is_quota_error(obj: Any) -> bool:
    return isinstance(obj, Mapping) and obj.get("code") == "insufficient_quota"


def _classify_http_error(status: int, body: str = "") -> tuple[ModelErrorKind, bool]:
    """Map an HTTP status and body onto ``(ModelErrorKind, retryable)``."""
    category, retryable = classify_http_status(status, body)
    return _CATEGORY_TO_KIND.get(category, ModelErrorKind.UNKNOWN), retryable


def _coerce_kind(status: int, body: str = "") -> tuple[ModelErrorKind, bool]:
    """Map an HTTP status to a typed failure kind and retryability."""
    return _classify_http_error(status, body)


def _sleep_with_cancel(
    delay: float,
    cancel_event: Any,
    deadline: float | None = None,
) -> bool:
    """Sleep *delay* seconds while supporting both ``Event`` and duck-typed cancels."""
    if cancel_event is None or hasattr(cancel_event, "wait"):
        return sleep_with_cancel(delay, cancel_event, deadline=deadline)
    end = time.monotonic() + max(0.0, float(delay))
    if deadline is not None:
        end = min(end, float(deadline))
    while True:
        if cancel_event.is_set():
            return False
        remaining = end - time.monotonic()
        if remaining <= 0:
            return deadline is None or time.monotonic() < float(deadline)
        time.sleep(min(0.05, remaining))


_sleep_cancel_aware = _sleep_with_cancel


def _stream_error_from_payload(
    error_obj: Any,
    *,
    emitted_partial: bool = False,
    request_attempts: int = 1,
) -> ModelRequestError:
    """Normalize an SSE or JSON ``error`` payload into a ``ModelRequestError``."""
    status_code: int | None = None
    if isinstance(error_obj, Mapping):
        err_type = str(error_obj.get("type") or error_obj.get("code") or "")
        err_msg = str(error_obj.get("message") or "")
        raw_status = error_obj.get("status") or error_obj.get("status_code")
        if isinstance(raw_status, int):
            status_code = raw_status
        elif isinstance(error_obj.get("code"), int):
            status_code = error_obj["code"]
        detail = f"{err_type}: {err_msg}".strip(": ") or dumps(dict(error_obj))
    else:
        err_type = ""
        err_msg = str(error_obj or "stream error")
        detail = err_msg

    probe_status = status_code if status_code is not None else 400
    kind, retryable = _classify_http_error(probe_status, f"{err_type} {err_msg}")
    if kind is not ModelErrorKind.CONTEXT_LIMIT:
        lower_type = err_type.lower()
        if status_code is not None:
            kind, retryable = _classify_http_error(status_code, detail)
        elif lower_type in {"authentication_error", "permission_error"}:
            kind, retryable = ModelErrorKind.AUTHENTICATION, False
        elif lower_type == "rate_limit_error":
            kind, retryable = ModelErrorKind.RATE_LIMIT, True
        elif lower_type in {"invalid_request_error", "not_found_error", "request_too_large"}:
            kind, retryable = ModelErrorKind.INVALID_REQUEST, False
        else:
            kind, retryable = ModelErrorKind.SERVER, True

    if _is_quota_error(error_obj) and all(
        v is None or (type(v) is int and v == 429)
        for v in (error_obj.get("status"), error_obj.get("status_code"))
    ):
        kind, retryable = ModelErrorKind.QUOTA_EXHAUSTED, False
    if emitted_partial:
        retryable = False
    return ModelRequestError(
        f"stream error: {detail}"[:500],
        kind=kind,
        retryable=retryable,
        status_code=status_code,
        request_attempts=request_attempts,
    )


class OpenAIChatAdapter:
    """One request per call; streams deltas while assembling a ModelResponse."""

    # Mid-stream transient SSE errors are replayed here; the kernel resets its
    # assembler and discards prestarted read-only tools on stream_reset.
    # Subclasses with a different event schema must opt out.
    supports_midstream_replay = True
    supports_response_format = True

    def __init__(self, *, base_url: str | None = None, model: str | None = None,
                 api_key: str | None = None, timeout: float | None = None,
                 max_output_tokens: int | None = None,
                 tool_specs: Mapping[str, Any] | None = None,
                 stream: bool | None = None,
                 reasoning_effort: str | None = None,
                 on_delta: DeltaCallback | None = None,
                 max_attempts: int | None = None,
                 gateway_session_id: str | None = None) -> None:
        env = os.environ
        env_base, env_model = resolve_default_config(env)
        raw_base = base_url or env_base
        self.base_url = openai_chat_base(raw_base)
        self.model = model or env_model
        if api_key is not None:
            self.api_key = api_key
        elif "OI_WEB_API_KEY" in env:
            self.api_key = str(env.get("OI_WEB_API_KEY") or "")
        else:
            self.api_key = str(env.get("LLM_API_KEY") or "")
        configured_timeout = (
            timeout
            if timeout is not None
            else next(
                (env.get(name) for name in ("OI_WEB_TIMEOUT", "LLM_TIMEOUT")
                 if str(env.get(name) or "").strip()),
                180.0,
            )
        )
        self.timeout = float(configured_timeout)
        raw_attempts = (
            max_attempts
            if max_attempts is not None
            else next(
                (env.get(name) for name in ("OI_WEB_RETRIES", "LLM_RETRIES")
                 if str(env.get(name) or "").strip()),
                DEFAULT_MAX_ATTEMPTS,
            )
        )
        self.max_attempts = max(1, int(raw_attempts))
        configured_limit = max_output_tokens
        if configured_limit is None:
            for name in ("OI_WEB_MAX_TOKENS", "LLM_MAX_TOKENS"):
                raw_limit = str(env.get(name) or "").strip()
                if not raw_limit:
                    continue
                try:
                    parsed_limit = int(raw_limit)
                except ValueError:
                    parsed_limit = 0
                if parsed_limit > 0:
                    configured_limit = parsed_limit
                    break
        self._configured_output_limit = configured_limit
        self._tool_specs: dict[str, Any] = dict(tool_specs) if tool_specs else {}
        # A15：schema 惰性求值。构造期只保存规格，首次真正需要请求体或
        # 外部读取 tool_schemas 时才构建，结果缓存到规格变更。
        self._tool_schemas_cache: list[dict[str, Any]] | None = None
        self.tool_schema_builds = 0
        self.capabilities: ModelCapabilities | None = None
        self.endpoint = "/chat/completions"
        self.extra_headers: dict[str, str] = {}
        self.gateway_session_id = (
            str(gateway_session_id or "").strip() or uuid4().hex
        )
        if stream is None:
            stream = env.get("OI_WEB_STREAM", "1").strip() not in {"0", "false", "off"}
        self.stream = bool(stream)
        if reasoning_effort is not None:
            configured_effort = reasoning_effort
        else:
            configured_effort = next(
                (env.get(name) for name in ("OI_WEB_REASONING", "LLM_REASONING_EFFORT")
                 if str(env.get(name) or "").strip()),
                DEFAULT_REASONING_EFFORT,
            )
        self.reasoning_effort = str(configured_effort or "").strip()
        self.on_delta = on_delta
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.last_ttft: float | None = None
        self.last_payload: dict[str, Any] | None = None
        self.last_request_messages: list[dict[str, Any]] = []
        self.last_streamed = False
        # The HTTP response currently being read; closing/shutting down its
        # network stream unblocks a stalled stream read immediately.
        self._active_lock = threading.Lock()
        self._active_response: Any | None = None
        self._interrupted_ids: set[int] = set()

    @property
    def retries(self) -> int:
        return self.max_attempts

    @retries.setter
    def retries(self, value: int) -> None:
        self.max_attempts = max(1, int(value))

    def _url(self, path: str) -> str:
        return f"{self.base_url.rstrip('/')}{path}"

    def _track_response(self, response: Any) -> None:
        with self._active_lock:
            self._active_response = response

    def _untrack_response(self, response: Any) -> None:
        with self._active_lock:
            if self._active_response is response:
                self._active_response = None

    def _was_interrupted(self, response: Any) -> bool:
        if response is None:
            return False
        with self._active_lock:
            return id(response) in self._interrupted_ids

    def _consume_interrupted(self, response: Any) -> bool:
        if response is None:
            return False
        with self._active_lock:
            was = id(response) in self._interrupted_ids
            self._interrupted_ids.discard(id(response))
            return was

    def interrupt(self) -> bool:
        """Close the in-flight HTTP response; a stalled read unblocks at once."""
        with self._active_lock:
            response = self._active_response
            self._active_response = None
            if response is None:
                return False
            self._interrupted_ids.add(id(response))
        try:
            extensions = getattr(response, "extensions", None)
            stream = (
                extensions.get("network_stream")
                if isinstance(extensions, Mapping)
                else None
            )
            if stream is not None:
                get_info = getattr(stream, "get_extra_info", None)
                sock = get_info("socket") if callable(get_info) else None
                if sock is not None:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                try:
                    stream.close()
                except Exception:
                    pass
        except Exception:
            pass
        try:
            response.close()
        except Exception:
            pass
        return True

    # -- catalog ------------------------------------------------------
    @property
    def capabilities(self) -> ModelCapabilities | None:
        if self._capability_identity != (self.base_url, self.model):
            return None
        return self._capabilities

    @capabilities.setter
    def capabilities(self, value: ModelCapabilities | None) -> None:
        self._capability_identity = (self.base_url, self.model)
        self._capabilities = value

    @property
    def output_token_limit(self) -> int:
        caps = self.capabilities
        advertised = caps.max_output_tokens if caps else None
        return self._configured_output_limit or advertised or DEFAULT_OUTPUT_TOKENS

    @output_token_limit.setter
    def output_token_limit(self, value: int) -> None:
        self._configured_output_limit = value

    @property
    def tool_schemas(self) -> list[dict[str, Any]]:
        """按需构建并缓存工具 schema；规格未变时不重复构造。"""
        if self._tool_schemas_cache is None:
            self.tool_schema_builds += 1
            self._tool_schemas_cache = (
                tool_schemas(self._tool_specs) if self._tool_specs else [])
        return self._tool_schemas_cache

    @tool_schemas.setter
    def tool_schemas(self, value: Sequence[Mapping[str, Any]] | None) -> None:
        self._tool_schemas_cache = list(value or [])

    def set_tool_specs(self, tool_specs: Mapping[str, Any] | None) -> None:
        """替换工具规格（如延迟发现后更新），并让 schema 缓存失效。"""
        self._tool_specs = dict(tool_specs) if tool_specs else {}
        self._tool_schemas_cache = None

    def _tools_allowed(self) -> bool:
        # A catalog listing just the context length says nothing about tools.
        caps = self.capabilities
        return caps is None or "supports_tools" in caps.assumed_fields or caps.supports_tools

    def _get_json(self, path: str) -> dict[str, Any]:
        raw = self._request_bytes_with_retry(
            "GET",
            path,
            headers={"Accept": "application/json"},
            timeout=min(self.timeout, 30.0),
            max_attempts=1,
        )
        return loads(raw or b"{}")

    def discover(self) -> ModelCapabilities | None:
        """Read /v1/models and adopt this model's advertised capabilities."""
        self.capabilities = None
        try:
            body = self._get_json("/models")
        except Exception:
            return None
        entry = catalog_entry(body, self.model)
        if entry is None:
            return None
        extracted = capabilities_from_catalog(entry)
        if not extracted:
            return None
        capabilities = resolve_model_capabilities(catalog=extracted)
        self.apply_capabilities(capabilities)
        return capabilities

    def apply_capabilities(self, capabilities: ModelCapabilities) -> None:
        self.capabilities = capabilities

    # -- transport ----------------------------------------------------
    @staticmethod
    def _http_error(
        status: int,
        headers: Mapping[str, Any],
        body_bytes: bytes,
        *,
        attempt: int,
    ) -> ModelRequestError:
        detail = body_bytes.decode("utf-8", "replace")[:400]
        kind, retryable = _classify_http_error(status, detail)
        if status == 429:
            try:
                payload = loads(body_bytes)
            except (ValueError, RecursionError):
                payload = None
            error_obj = payload.get("error") if isinstance(payload, Mapping) else None
            if _is_quota_error(error_obj):
                kind, retryable = ModelErrorKind.QUOTA_EXHAUSTED, False
        retry_after = parse_retry_after(
            headers.get("retry-after") or headers.get("Retry-After")
        )
        return ModelRequestError(
            f"HTTP {status}: {detail}",
            kind=kind,
            retryable=retryable,
            status_code=status,
            retry_after=retry_after,
            request_attempts=attempt,
        )

    @staticmethod
    def _map_transport_exception(
        exc: BaseException,
        *,
        attempt: int,
        cancel_event: Any,
        deadline: float | None,
        interrupted: bool = False,
    ) -> ModelRequestError:
        if interrupted or isinstance(exc, RequestCancelledError) or (
            cancel_event is not None and cancel_event.is_set()
        ):
            raise ModelRequestError(
                "request cancelled by user",
                kind=ModelErrorKind.UNKNOWN,
                retryable=False,
                request_attempts=attempt,
            ) from exc
        if isinstance(exc, TimeoutError):
            if deadline is not None and time.monotonic() >= float(deadline):
                raise ModelRequestError(
                    "model request deadline exceeded",
                    kind=ModelErrorKind.DEADLINE_EXCEEDED,
                    retryable=False,
                    request_attempts=attempt,
                ) from exc
            return ModelRequestError(
                f"request timed out: {exc}",
                kind=ModelErrorKind.TIMEOUT,
                retryable=True,
                request_attempts=attempt,
            )
        if isinstance(exc, httpx.TransportError):
            if deadline is not None and time.monotonic() >= float(deadline):
                raise ModelRequestError(
                    "model request deadline exceeded",
                    kind=ModelErrorKind.DEADLINE_EXCEEDED,
                    retryable=False,
                    request_attempts=attempt,
                ) from exc
            return ModelRequestError(
                f"connection failed: {exc}",
                kind=ModelErrorKind.CONNECTION,
                retryable=True,
                request_attempts=attempt,
            )
        raise exc

    def _handle_retry_or_raise(
        self,
        err: ModelRequestError,
        *,
        attempt_index: int,
        cancel_event: Any,
        deadline: float | None,
        reserve: Callable[[], bool] | None,
    ) -> None:
        # HTTP 429 is returned immediately to the core with Retry-After so the
        # outer runner can coordinate backoff vs fallback-model selection.
        if (
            not err.retryable
            or err.status_code == 429
            or attempt_index + 1 >= self.max_attempts
        ):
            raise err
        if cancel_event is not None and cancel_event.is_set():
            raise ModelRequestError(
                "request cancelled by user",
                kind=ModelErrorKind.UNKNOWN,
                retryable=False,
                request_attempts=err.request_attempts,
            ) from err
        if deadline is not None and time.monotonic() >= float(deadline):
            raise err
        if err.retry_after is not None and deadline is not None:
            if time.monotonic() + err.retry_after >= float(deadline):
                raise err
        delay = jittered_backoff(
            attempt_index,
            retry_after=err.retry_after,
            deadline=deadline,
        )
        if not _sleep_with_cancel(delay, cancel_event):
            if cancel_event is not None and cancel_event.is_set():
                raise ModelRequestError(
                    "request cancelled by user",
                    kind=ModelErrorKind.UNKNOWN,
                    retryable=False,
                    request_attempts=err.request_attempts,
                ) from err
            raise err
        if callable(reserve) and not reserve():
            raise ModelRequestError(
                "request attempt budget exhausted",
                kind=ModelErrorKind.BUDGET_EXCEEDED,
                retryable=False,
                request_attempts=err.request_attempts,
            ) from err
        _report_observation(
            "model_retry", scope="adapter", attempt=attempt_index + 1,
            next_attempt=attempt_index + 2, delay_seconds=delay,
            error_category=err.kind.value)

    def _request_headers(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        merged = gateway_session_headers(self.base_url, self.gateway_session_id)
        merged.update(self.extra_headers)
        if self.api_key:
            merged["Authorization"] = f"Bearer {self.api_key}"
        if extra:
            merged.update(extra)
        return merged

    def _request_bytes_with_retry(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        cancel_event: Any | None = None,
        attempt_guard: Callable[[], bool] | None = None,
        timeout: float | None = None,
        max_attempts: int | None = None,
    ) -> bytes:
        deadline = _REQUEST_DEADLINE.get()
        reserve = attempt_guard if attempt_guard is not None else _REQUEST_RESERVE.get()
        attempts_box = _REQUEST_ATTEMPTS.get()
        effective_cancel = cancel_event if cancel_event is not None else _REQUEST_CANCEL.get()
        merged = self._request_headers(headers)
        url = self._url(path)
        req_timeout = self.timeout if timeout is None else timeout
        attempts_cap = self.max_attempts if max_attempts is None else max(1, int(max_attempts))

        for attempt_index in range(attempts_cap):
            attempt = attempt_index + 1
            if attempts_box is not None:
                attempts_box[0] = attempt
            self._raise_if_cancelled(effective_cancel)
            if deadline is not None and time.monotonic() >= float(deadline):
                raise ModelRequestError(
                    "model request deadline exceeded",
                    kind=ModelErrorKind.DEADLINE_EXCEEDED,
                    retryable=False,
                    request_attempts=attempt - 1,
                )
            try:
                _report_observation(
                    "model_attempt", scope="adapter", phase="started",
                    attempt=attempt)
                status, resp_headers, raw = request_bytes(
                    method,
                    url,
                    headers=merged,
                    content=body,
                    timeout=req_timeout,
                    deadline=deadline,
                    cancel_event=effective_cancel,
                )
            except (RequestCancelledError, TimeoutError, httpx.TransportError) as exc:
                err = self._map_transport_exception(
                    exc,
                    attempt=attempt,
                    cancel_event=effective_cancel,
                    deadline=deadline,
                )
                if attempt_index + 1 >= attempts_cap:
                    raise err
                self._handle_retry_or_raise(
                    err,
                    attempt_index=attempt_index,
                    cancel_event=effective_cancel,
                    deadline=deadline,
                    reserve=reserve,
                )
                continue

            if 200 <= status < 300:
                return raw

            err = self._http_error(status, resp_headers, raw, attempt=attempt)
            if attempt_index + 1 >= attempts_cap:
                raise err
            self._handle_retry_or_raise(
                err,
                attempt_index=attempt_index,
                cancel_event=effective_cancel,
                deadline=deadline,
                reserve=reserve,
            )

        raise ModelRequestError(
            "request failed after retries",
            kind=ModelErrorKind.UNKNOWN,
            retryable=False,
            request_attempts=attempts_cap,
        )

    def _post(self, payload: Mapping[str, Any],
              path: str | None = None,
              cancel_event: Any | None = None,
              attempt_guard: Callable[[], bool] | None = None) -> dict[str, Any]:
        request_path = path or self.endpoint
        # Non-inference POST endpoints (e.g. batch creation/cancellation) are not
        # safe to replay after an ambiguous 5xx or transport failure.
        max_attempts = None if request_path == self.endpoint else 1
        raw = self._request_bytes_with_retry(
            "POST",
            request_path,
            body=dumps_bytes(payload),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            cancel_event=cancel_event,
            attempt_guard=attempt_guard,
            max_attempts=max_attempts,
        )
        try:
            return loads(raw or b"{}")
        except ValueError as exc:
            attempts_box = _REQUEST_ATTEMPTS.get()
            attempts = attempts_box[0] if attempts_box is not None else 1
            raise ModelRequestError(
                f"provider returned non-JSON body: {exc}",
                kind=ModelErrorKind.PROTOCOL,
                retryable=False,
                request_attempts=attempts,
            ) from exc

    def _stream_chunks(self, payload: Mapping[str, Any], cancel_event: Any | None = None,
                       attempt_guard: Callable[[], bool] | None = None):
        """Yield decoded SSE chunks; a non-SSE reply is yielded as one blocking body."""
        deadline = _REQUEST_DEADLINE.get()
        reserve = attempt_guard if attempt_guard is not None else _REQUEST_RESERVE.get()
        attempts_box = _REQUEST_ATTEMPTS.get()
        effective_cancel = cancel_event if cancel_event is not None else _REQUEST_CANCEL.get()
        headers = self._request_headers(
            {"Content-Type": "application/json", "Accept": "text/event-stream"}
        )
        body_bytes = dumps_bytes(payload)
        url = self._url(self.endpoint)

        for attempt_index in range(self.max_attempts):
            attempt = attempt_index + 1
            if attempts_box is not None:
                attempts_box[0] = attempt
            self._raise_if_cancelled(effective_cancel)
            if deadline is not None and time.monotonic() >= float(deadline):
                raise ModelRequestError(
                    "model request deadline exceeded",
                    kind=ModelErrorKind.DEADLINE_EXCEEDED,
                    retryable=False,
                    request_attempts=attempt - 1,
                )

            timing = current_timing()
            if timing is not None:
                timing["request_started_at"] = time.monotonic()
                timing["request_bytes"] = len(body_bytes)

            started_yielding = False
            retry_requested = False
            response: Any = None
            try:
                _report_observation(
                    "model_attempt", scope="adapter", phase="started",
                    attempt=attempt)
                with stream_request(
                    "POST",
                    url,
                    headers=headers,
                    content=body_bytes,
                    timeout=self.timeout,
                    deadline=deadline,
                    cancel_event=effective_cancel,
                ) as response:
                    status = response.status_code
                    if timing is not None:
                        timing["status_code"] = status
                    if status < 200 or status >= 300:
                        if timing is not None:
                            timing["error_at"] = time.monotonic()
                            timing["error"] = "http_status"
                        try:
                            err_bytes = read_bounded_bytes(
                                response,
                                max_bytes=MAX_ERROR_BODY_BYTES,
                                deadline=deadline,
                                cancel_event=effective_cancel,
                            )
                        except Exception:
                            err_bytes = b""
                        err = self._http_error(
                            status, response.headers, err_bytes, attempt=attempt
                        )
                        self._handle_retry_or_raise(
                            err,
                            attempt_index=attempt_index,
                            cancel_event=effective_cancel,
                            deadline=deadline,
                            reserve=reserve,
                        )
                        continue

                    if timing is not None:
                        timing["headers_at"] = time.monotonic()
                    self._track_response(response)
                    try:
                        content_type = (response.headers.get("Content-Type") or "").lower()
                        if "text/event-stream" not in content_type:
                            raw_body = read_bounded_bytes(
                                response,
                                max_bytes=MAX_HTTP_BODY_BYTES,
                                deadline=deadline,
                                cancel_event=effective_cancel,
                                _timing=timing,
                            )
                            if timing is not None:
                                timing["ended_at"] = time.monotonic()
                                timing["response_bytes"] = len(raw_body)
                            try:
                                body = loads(raw_body or b"{}")
                            except ValueError as exc:
                                raise ModelRequestError(
                                    f"provider returned non-JSON body: {exc}",
                                    kind=ModelErrorKind.PROTOCOL,
                                    retryable=False,
                                    request_attempts=attempt,
                                ) from exc
                            started_yielding = True
                            yield {"__blocking__": body}
                            return

                        for event_type, data in iter_sse_events(response.iter_lines()):
                            self._raise_if_cancelled(effective_cancel)
                            if self._was_interrupted(response):
                                raise ModelRequestError(
                                    "request cancelled by user",
                                    kind=ModelErrorKind.UNKNOWN,
                                    retryable=False,
                                    request_attempts=attempt,
                                )
                            stripped = data.strip()
                            if stripped == "[DONE]":
                                break
                            if not stripped:
                                continue
                            if timing is not None and "first_byte_at" not in timing:
                                timing["first_byte_at"] = time.monotonic()
                            try:
                                chunk = loads(data)
                            except ValueError:
                                if event_type == "error":
                                    if not self.supports_midstream_replay:
                                        raise _stream_error_from_payload(
                                            stripped,
                                            emitted_partial=started_yielding,
                                            request_attempts=attempt,
                                        )
                                    err = _stream_error_from_payload(
                                        stripped,
                                        emitted_partial=emitted_output,
                                        request_attempts=attempt,
                                    )
                                    self._handle_retry_or_raise(
                                        err,
                                        attempt_index=attempt_index,
                                        cancel_event=effective_cancel,
                                        deadline=deadline,
                                        reserve=reserve,
                                    )
                                    retry_requested = True
                                    break
                                continue
                            if event_type == "error" and isinstance(chunk, Mapping):
                                if "error" not in chunk and chunk.get("type") != "error":
                                    chunk = {"type": "error", "error": chunk}
                            if (
                                self.supports_midstream_replay
                                and isinstance(chunk, Mapping)
                                and chunk.get("error") is not None
                            ):
                                err = _stream_error_from_payload(
                                    chunk["error"],
                                    emitted_partial=False,
                                    request_attempts=attempt,
                                )
                                self._handle_retry_or_raise(
                                    err,
                                    attempt_index=attempt_index,
                                    cancel_event=effective_cancel,
                                    deadline=deadline,
                                    reserve=reserve,
                                )
                                retry_requested = True
                                break
                            if isinstance(chunk, Mapping):
                                started_yielding = True
                                yield chunk

                        if not retry_requested:
                            if self._was_interrupted(response):
                                raise ModelRequestError(
                                    "request cancelled by user",
                                    kind=ModelErrorKind.UNKNOWN,
                                    retryable=False,
                                    request_attempts=attempt,
                                )
                            if timing is not None:
                                if "first_byte_at" not in timing:
                                    timing["first_byte_at"] = time.monotonic()
                                timing["ended_at"] = time.monotonic()
                            return
                    finally:
                        self._untrack_response(response)
                        self._consume_interrupted(response)
                if retry_requested:
                    # 已输出的文本/工具片段可能已进入内核装配器或提前起跑只读
                    # 工具；重放前先通知内核清空装配状态并废弃这些槽位。
                    _emit_model_event("stream_reset")
                    yield {"__retry_reset__": True}
                    continue
            except ModelRequestError:
                if timing is not None and "error" not in timing:
                    timing["error_at"] = time.monotonic()
                    timing["error"] = "ModelRequestError"
                raise
            except (RequestCancelledError, TimeoutError, httpx.TransportError) as exc:
                if timing is not None and "error" not in timing:
                    timing["error_at"] = time.monotonic()
                    timing["error"] = type(exc).__name__
                err = self._map_transport_exception(
                    exc,
                    attempt=attempt,
                    cancel_event=effective_cancel,
                    deadline=deadline,
                    interrupted=self._consume_interrupted(response),
                )
                if started_yielding:
                    raise ModelRequestError(
                        str(err),
                        kind=err.kind,
                        retryable=False,
                        status_code=err.status_code,
                        request_attempts=attempt,
                    ) from exc
                self._handle_retry_or_raise(
                    err,
                    attempt_index=attempt_index,
                    cancel_event=effective_cancel,
                    deadline=deadline,
                    reserve=reserve,
                )
            except Exception as exc:
                if timing is not None and "error" not in timing:
                    timing["error_at"] = time.monotonic()
                    timing["error"] = type(exc).__name__
                if self._consume_interrupted(response):
                    raise ModelRequestError(
                        "request cancelled by user",
                        kind=ModelErrorKind.UNKNOWN,
                        retryable=False,
                        request_attempts=attempt,
                    ) from exc
                raise

    def _emit_delta(self, stream: str, text: str) -> None:
        if not text:
            return
        # Both Chat and Messages adapters use this path. Standalone users
        # retain their optional callback, SDK clients subscribe once.
        _emit_model_event("text_delta" if stream == "content" else "reasoning_delta", text=text)
        if self.on_delta is None:
            return
        try:
            self.on_delta(stream, text)
        except Exception:
            pass

    @staticmethod
    def _raise_if_cancelled(cancel_event: Any, *, request_attempts: int = 1) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise ModelRequestError(
                "request cancelled by user",
                kind=ModelErrorKind.UNKNOWN,
                retryable=False,
                request_attempts=request_attempts,
            )

    def _invoke_with_timing(self, fn: Callable[[], ModelResponse]) -> ModelResponse:
        # A delta callback may invoke another model. Publish only the outermost
        # call to the external sink, never overwrite a live parent request.
        external = current_timing() if _REQUEST_ATTEMPTS.get() is None else None
        timing: dict[str, Any] = {}
        timing_token = HTTP_TIMING.set(timing)
        attempts_token = _REQUEST_ATTEMPTS.set([1])
        try:
            response = fn()
            metrics = _attempt_metrics(timing)
            return replace(response, metrics={**response.metrics, **metrics}) if metrics else response
        finally:
            _REQUEST_ATTEMPTS.reset(attempts_token)
            HTTP_TIMING.reset(timing_token)
            if external is not None:
                external.update(timing)

    @staticmethod
    def _current_attempts() -> int:
        attempts_box = _REQUEST_ATTEMPTS.get()
        return max(1, attempts_box[0]) if attempts_box is not None else 1

    # -- protocol -----------------------------------------------------
    def complete(self, messages: Sequence[Mapping[str, Any]]) -> ModelResponse:
        try:
            response = self._complete(messages, None)
        except (ModelRequestError, ToolBatchLimitError) as exc:
            combined = _aggregate_request_error((), exc)
            if combined is exc:
                raise
            raise combined from exc
        return _aggregate_response((response,))

    def complete_with_context(self, messages: Sequence[Mapping[str, Any]],
                              request_context) -> ModelResponse:
        cancel_event = getattr(request_context, "cancel_event", None)
        self._raise_if_cancelled(cancel_event, request_attempts=0)
        deadline = getattr(request_context, "deadline", None)
        if deadline is not None and time.monotonic() >= float(deadline):
            raise ModelRequestError(
                "model request deadline exceeded",
                kind=ModelErrorKind.DEADLINE_EXCEEDED,
                retryable=False,
                request_attempts=0,
            )
        reserve = getattr(request_context, "reserve_attempt", None)
        if callable(reserve) and not reserve():
            # The kernel's budget callback returned False: no request may be
            # sent, and the failure is terminal rather than retryable.
            raise ModelRequestError(
                "model request attempt budget exhausted",
                kind=ModelErrorKind.BUDGET_EXCEEDED,
                retryable=False,
                request_attempts=0,
            )
        limit = getattr(request_context, "max_output_tokens", None)
        effort = getattr(request_context, "reasoning_effort", None)
        response_format = getattr(request_context, "response_format", None)
        allow_tool_calls = getattr(request_context, "allow_tool_calls", True)
        observer = getattr(request_context, "on_observation", None)
        if not callable(observer):
            observer = None
        model_event_emitter = getattr(request_context, "on_model_event", None)
        if not callable(model_event_emitter):
            model_event_emitter = None
        self._raise_if_cancelled(cancel_event, request_attempts=0)
        deadline_token = _REQUEST_DEADLINE.set(deadline)
        reserve_token = _REQUEST_RESERVE.set(reserve)
        cancel_token = _REQUEST_CANCEL.set(cancel_event)
        observe_token = _REQUEST_OBSERVE.set(observer)
        event_token = _REQUEST_MODEL_EVENT.set(model_event_emitter)
        replies: list[ModelResponse] = []
        try:
            working_messages = list(messages)
            for empty_attempt in range(MAX_EMPTY_RESPONSE_RETRIES + 1):
                complete_kwargs = {
                    "effort": effort,
                    "cancel_event": cancel_event,
                    "allow_tool_calls": allow_tool_calls,
                }
                if response_format is not None:
                    complete_kwargs["response_format"] = response_format
                response = self._complete(working_messages, limit, **complete_kwargs)
                replies.append(response)
                if (response.text.strip() or response.tool_calls
                        or response.blocked or response.incomplete
                        or response.finish_reason in TRUNCATION_FINISH_REASONS):
                    break
                if empty_attempt >= MAX_EMPTY_RESPONSE_RETRIES:
                    break
                self._raise_if_cancelled(cancel_event, request_attempts=0)
                if deadline is not None and time.monotonic() >= float(deadline):
                    break
                if callable(reserve) and not reserve():
                    raise ModelRequestError(
                        "model request attempt budget exhausted",
                        kind=ModelErrorKind.BUDGET_EXCEEDED,
                        retryable=False,
                        request_attempts=0,
                    )
                _emit_model_event("stream_reset")
                working_messages = list(working_messages) + [{
                    "role": "user",
                    "content": EMPTY_RESPONSE_RECOVERY,
                }]
                _report_observation(
                    "model_retry", scope="adapter",
                    attempt=empty_attempt + 1, next_attempt=empty_attempt + 2,
                    delay_seconds=0.0, error_category="empty_response")
            return _aggregate_response(replies)
        except (ModelRequestError, ToolBatchLimitError) as exc:
            combined = _aggregate_request_error(replies, exc)
            if combined is exc:
                raise
            raise combined from exc
        finally:
            _REQUEST_MODEL_EVENT.reset(event_token)
            _REQUEST_OBSERVE.reset(observe_token)
            _REQUEST_CANCEL.reset(cancel_token)
            _REQUEST_RESERVE.reset(reserve_token)
            _REQUEST_DEADLINE.reset(deadline_token)

    def _complete(self, messages: Sequence[Mapping[str, Any]],
                  max_tokens: int | None,
                  effort: str | None = None,
                  cancel_event: Any | None = None,
                  attempt_guard: Callable[[], bool] | None = None,
                  allow_tool_calls: bool = True,
                  response_format: str | None = None) -> ModelResponse:
        def run() -> ModelResponse:
            self._raise_if_cancelled(cancel_event, request_attempts=0)
            started = time.monotonic()
            raw_requested = max_tokens or self.output_token_limit
            ceiling = self.capabilities.max_output_tokens if self.capabilities else None
            effective = min(raw_requested, ceiling) if ceiling else raw_requested
            clamped = bool(ceiling and raw_requested > effective)
            output_limit_metrics = {
                "requested_output_tokens": raw_requested,
                "effective_output_tokens": effective,
                "output_limit_clamped": clamped,
            }
            # The journal keeps is_error and prior reasoning for display, but
            # Chat Completions has neither tool field nor need for earlier
            # reasoning_content, and some providers reject it on input.
            # Strip both only from the wire copy.
            wire = [dict(item) for item in messages]
            for item in wire:
                if item.get("role") == "tool":
                    item.pop("is_error", None)
                elif item.get("role") == "assistant":
                    item.pop("reasoning_content", None)
            payload: dict[str, Any] = {
                "model": self.model,
                "messages": wire,
                "max_tokens": effective,
            }
            self.last_request_messages = payload["messages"]
            if allow_tool_calls and self._tools_allowed() and self.tool_schemas:
                payload["tools"] = self.tool_schemas
                payload["tool_choice"] = "auto"
            selected_effort = effort if effort is not None else self.reasoning_effort
            if selected_effort and selected_effort != "auto":
                payload["reasoning_effort"] = selected_effort
            if response_format is not None:
                payload["response_format"] = {"type": response_format}
            if not self.stream:
                return self._blocking_response(
                    payload, started, cancel_event=cancel_event,
                    attempt_guard=attempt_guard,
                    output_limit_metrics=output_limit_metrics,
                )
            return self._stream_response(
                payload, started, cancel_event=cancel_event,
                attempt_guard=attempt_guard,
                output_limit_metrics=output_limit_metrics,
            )

        return self._invoke_with_timing(run)

    def _blocking_response(self, payload: Mapping[str, Any],
                           started: float,
                           cancel_event: Any | None = None,
                           attempt_guard: Callable[[], bool] | None = None,
                           output_limit_metrics: Mapping[str, Any] | None = None
                           ) -> ModelResponse:
        self._raise_if_cancelled(cancel_event, request_attempts=0)
        cancel_token = (
            _REQUEST_CANCEL.set(cancel_event)
            if cancel_event is not None and _REQUEST_CANCEL.get() is None
            else None
        )
        reserve_token = (
            _REQUEST_RESERVE.set(attempt_guard)
            if attempt_guard is not None and _REQUEST_RESERVE.get() is None
            else None
        )
        try:
            body = self._post(payload)
        finally:
            if reserve_token is not None:
                _REQUEST_RESERVE.reset(reserve_token)
            if cancel_token is not None:
                _REQUEST_CANCEL.reset(cancel_token)
        self._raise_if_cancelled(cancel_event, request_attempts=self._current_attempts())
        elapsed = time.monotonic() - started
        self.last_payload = body
        self.last_streamed = False
        return self._response_from_blocking(
            body, elapsed, output_limit_metrics=output_limit_metrics)

    def _stream_response(self, payload: Mapping[str, Any],
                         started: float,
                         cancel_event: Any | None = None,
                         attempt_guard: Callable[[], bool] | None = None,
                         output_limit_metrics: Mapping[str, Any] | None = None
                         ) -> ModelResponse:
        stream_payload = dict(payload)
        stream_payload["stream"] = True
        stream_payload["stream_options"] = {"include_usage": True}
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        refusal_parts: list[str] = []
        calls: dict[int, dict[str, Any]] = {}
        call_id_to_index: dict[str, int] = {}
        started_tool_blocks: set[int] = set()
        named_tool_blocks: set[int] = set()
        last_tool_index: int | None = None
        next_tool_index = 0
        usage: dict[str, Any] = {}
        finish_reason = ""
        first_chunk_at: float | None = None
        emitted_partial = False
        self.last_streamed = True
        reserve_token = (
            _REQUEST_RESERVE.set(attempt_guard)
            if attempt_guard is not None and _REQUEST_RESERVE.get() is None
            else None
        )
        try:
            for chunk in self._stream_chunks(stream_payload, cancel_event=cancel_event):
                chunk_received_at = time.monotonic()
                self._raise_if_cancelled(cancel_event, request_attempts=self._current_attempts())
                if chunk.get("__retry_reset__"):
                    # 适配器在流中途瞬态失败后重放请求：丢弃上一尝试的
                    # 临时推理/文本/工具片段，只保留重试后的完整回复。
                    text_parts.clear()
                    reasoning_parts.clear()
                    refusal_parts.clear()
                    calls.clear()
                    call_id_to_index.clear()
                    started_tool_blocks.clear()
                    named_tool_blocks.clear()
                    last_tool_index = None
                    next_tool_index = 0
                    usage.clear()
                    finish_reason = ""
                    first_chunk_at = None
                    emitted_partial = False
                    continue
                if "__blocking__" in chunk:
                    elapsed = time.monotonic() - started
                    self.last_payload = chunk["__blocking__"]
                    self.last_streamed = False
                    return self._response_from_blocking(
                        chunk["__blocking__"], elapsed,
                        output_limit_metrics=output_limit_metrics)
                if chunk.get("error") is not None:
                    raise _stream_error_from_payload(
                        chunk["error"],
                        emitted_partial=emitted_partial,
                        request_attempts=self._current_attempts(),
                    )
                if isinstance(chunk.get("usage"), Mapping):
                    usage = dict(chunk["usage"])
                for choice in chunk.get("choices") or []:
                    if not isinstance(choice, Mapping):
                        continue
                    if choice.get("finish_reason"):
                        finish_reason = str(choice["finish_reason"])
                    delta = choice.get("delta") or {}
                    if not isinstance(delta, Mapping):
                        continue
                    content = delta.get("content")
                    if content:
                        if first_chunk_at is None:
                            first_chunk_at = chunk_received_at
                        text_parts.append(str(content))
                        emitted_partial = True
                        self._emit_delta("content", str(content))
                    reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                    if reasoning:
                        if first_chunk_at is None:
                            first_chunk_at = chunk_received_at
                        reasoning_parts.append(str(reasoning))
                        emitted_partial = True
                        self._emit_delta("reasoning", str(reasoning))
                    refusal = delta.get("refusal")
                    if refusal:
                        refusal_parts.append(_clean_text(refusal))
                        emitted_partial = True
                    for item in delta.get("tool_calls") or []:
                        if not isinstance(item, Mapping):
                            continue
                        function = item.get("function") or {}
                        raw_index = item.get("index")
                        index: int | None = None
                        if raw_index is not None and not isinstance(raw_index, bool):
                            try:
                                index = int(raw_index)
                            except (TypeError, ValueError):
                                index = None
                        if index is not None:
                            if index >= next_tool_index:
                                next_tool_index = index + 1
                        else:
                            call_id = str(item.get("id") or "")
                            if call_id and call_id in call_id_to_index:
                                index = call_id_to_index[call_id]
                            elif call_id:
                                index = next_tool_index
                                next_tool_index += 1
                            elif (
                                isinstance(function, Mapping)
                                and function.get("name")
                                and last_tool_index is not None
                                and calls.get(last_tool_index, {}).get("name")
                            ):
                                index = next_tool_index
                                next_tool_index += 1
                            elif last_tool_index is not None:
                                index = last_tool_index
                            else:
                                index = next_tool_index
                                next_tool_index += 1

                        last_tool_index = index
                        entry = calls.setdefault(index, {
                            "id": "", "name": "", "arguments": "",
                            "arguments_received": False,
                        })
                        if item.get("id"):
                            entry["id"] = str(item["id"])
                            call_id_to_index[entry["id"]] = index
                        if isinstance(function, Mapping):
                            if function.get("name"):
                                if first_chunk_at is None:
                                    first_chunk_at = chunk_received_at
                                entry["name"] += str(function["name"])
                            if "arguments" in function:
                                entry["arguments_received"] = True
                            if function.get("arguments"):
                                if first_chunk_at is None:
                                    first_chunk_at = chunk_received_at
                                entry["arguments"] += str(function["arguments"])
                        # 增量事件（A11）：先通告块与名称，再逐段投递参数增量。
                        if entry["id"] and index not in started_tool_blocks:
                            started_tool_blocks.add(index)
                            _emit_model_event("tool_delta", payload={
                                "index": index, "id": entry["id"], "name": "",
                                "phase": "start",
                            })
                        if entry["name"] and index not in named_tool_blocks:
                            named_tool_blocks.add(index)
                            _emit_model_event("tool_delta", payload={
                                "index": index, "id": entry["id"],
                                "name": entry["name"], "phase": "start",
                            })
                        args_piece = (str(function.get("arguments") or "")
                                      if isinstance(function, Mapping) else "")
                        if args_piece:
                            _emit_model_event("tool_delta", payload={
                                "index": index, "id": entry["id"],
                                "name": entry["name"], "phase": "delta",
                                "arguments_delta": args_piece,
                            })
        finally:
            if reserve_token is not None:
                _REQUEST_RESERVE.reset(reserve_token)
        elapsed = time.monotonic() - started
        text = _clean_text("".join(text_parts))
        reasoning = _clean_text("".join(reasoning_parts))
        refusal = _clean_text("".join(refusal_parts))
        error_kind = _response_error_kind(finish_reason, refusal)
        if refusal and not text:
            text = refusal
        tool_calls = self._parse_tool_calls([
            {"id": entry["id"] or f"call_{index}", "type": "function",
             "function": {"name": entry["name"], **(
                 {"arguments": entry["arguments"]}
                 if entry["arguments_received"] else {})}}
            for index, entry in sorted(calls.items()) if entry["name"]])
        self.last_payload = {"streamed": True}
        return self._assemble(
            text=text, reasoning=reasoning, tool_calls=tool_calls,
            finish_reason=finish_reason or "stop",
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
            extra_metrics={**_cache_metrics(usage), **(output_limit_metrics or {})},
            elapsed=elapsed,
            ttft=(first_chunk_at - started) if first_chunk_at is not None else None,
            streaming=True,
            request_attempts=self._current_attempts(),
            blocked=bool(error_kind), error_kind=error_kind)

    def _response_from_blocking(self, body: Mapping[str, Any],
                                elapsed: float,
                                output_limit_metrics: Mapping[str, Any] | None = None
                                ) -> ModelResponse:
        if body.get("error") is not None:
            raise _stream_error_from_payload(
                body["error"],
                emitted_partial=False,
                request_attempts=self._current_attempts(),
            )
        choice = (body.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        usage = body.get("usage") or {}
        finish_reason = str(choice.get("finish_reason") or "stop")
        refusal = _message_refusal(message)
        error_kind = _response_error_kind(finish_reason, refusal)
        text = _clean_text(message.get("content"))
        if refusal and not text:
            text = refusal
        tool_calls = self._parse_tool_calls(message.get("tool_calls"))
        return self._assemble(
            text=text,
            reasoning=_clean_text(message.get("reasoning_content")
                                  or message.get("reasoning") or ""),
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
            extra_metrics={**_cache_metrics(usage), **(output_limit_metrics or {})},
            elapsed=elapsed, ttft=None, streaming=False,
            request_attempts=self._current_attempts(),
            blocked=bool(error_kind), error_kind=error_kind)

    def _assemble(self, *, text: str, reasoning: str, tool_calls: Sequence[ToolCall],
                  finish_reason: str, input_tokens: Any, output_tokens: Any,
                  elapsed: float, ttft: float | None,
                  streaming: bool,
                  extra_metrics: Mapping[str, Any] | None = None,
                  request_attempts: int = 1,
                  blocked: bool = False,
                  incomplete: bool = False,
                  error_kind: str = "") -> ModelResponse:
        blocked = blocked or error_kind in {
            ModelResponseErrorKind.MODEL_REFUSAL.value,
            ModelResponseErrorKind.PROVIDER_CONTENT_FILTER.value,
        }
        if blocked:
            tool_calls = ()
        elif reasoning.strip() and not text.strip() and not tool_calls:
            incomplete = True
            error_kind = error_kind or ModelResponseErrorKind.INCOMPLETE_REASONING.value
        message = {"content": text}
        if reasoning:
            message["reasoning_content"] = reasoning
        history_item = self._history_item(message, text, tool_calls)
        self.calls += 1
        self.input_tokens += int(input_tokens or 0)
        self.output_tokens += int(output_tokens or 0)
        self.last_ttft = ttft
        return ModelResponse(
            text=text,
            tool_calls=tuple(tool_calls),
            history_items=(history_item,),
            finish_reason=finish_reason,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            request_attempts=request_attempts,
            incomplete=incomplete,
            reasoning=reasoning,
            blocked=blocked,
            metrics={"ttft_seconds": self.last_ttft, "model": self.model,
                     "stream": streaming, "elapsed_seconds": round(elapsed, 3),
                     **(dict(extra_metrics) if extra_metrics else {})},
            error_kind=error_kind,
        )

    @staticmethod
    def _parse_tool_calls(raw: Any) -> tuple[ToolCall, ...]:
        calls: list[ToolCall] = []
        for index, item in enumerate(raw or []):
            if not isinstance(item, Mapping):
                continue
            function = item.get("function") or {}
            if not isinstance(function, Mapping):
                continue
            name = str(function.get("name") or "")
            if not name:
                continue
            raw_arguments = function.get("arguments")
            arguments, argument_error = _decode_tool_arguments(
                raw_arguments, decoder=loads if isinstance(raw_arguments, str) else None,
                missing="arguments" not in function)
            calls.append(ToolCall(
                id=str(item.get("id") or f"call_{index}"),
                name=name, arguments=dict(arguments), ordinal=index,
                native=dict(item), argument_error=argument_error))
        return tuple(calls)

    @staticmethod
    def _history_item(message: Mapping[str, Any], text: str,
                      calls: Sequence[ToolCall]) -> dict[str, Any]:
        item: dict[str, Any] = {"role": "assistant", "content": text}
        if calls:
            item["tool_calls"] = [
                {"id": call.id, "type": "function",
                 "function": {"name": call.name,
                              "arguments": dumps(dict(call.arguments))}}
                for call in calls]
        if message.get("reasoning_content"):
            item["reasoning_content"] = message.get("reasoning_content")
        return item

    def estimate_request_tokens(self, messages: Sequence[Mapping[str, Any]],
                                output_tokens: int = 0) -> int:
        chars = len(dumps([dict(item) for item in messages]))
        return max(1, chars // 4) + max(0, int(output_tokens))

    def format_tool_results(self, results: Sequence[ToolResult]) -> Sequence[Mapping[str, Any]]:
        messages = []
        for result in results:
            item: dict[str, Any] = {"role": "tool", "tool_call_id": result.call_id,
                                    "content": result.model_content}
            if result.status != "completed" or result.side_effect_unknown:
                item["is_error"] = True
            messages.append(item)
        return messages
