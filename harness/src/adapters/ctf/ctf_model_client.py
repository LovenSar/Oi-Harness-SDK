"""模型客户端：传输装配、重试/超时/失败分类、事件钩子与思考留存。

本模块是 core 模型调用的内核实现：传输（``request_json``）、会话头、
脱敏、日志、用量记账、事件钩子与环境配置全部在构造期显式注入，
不回退访问 ``champion_agent`` 模块命名空间。champion 入口保留同签名薄
包装与模块级便捷函数，供 core 装配与既有测试使用。

错误分类与重试语义与原实现逐字对齐：429/408/425/5xx 可重试，
401/403/上下文超限不可重试，传输未知错误按连接/超时归类。
"""
from __future__ import annotations

from contextvars import ContextVar
import http.client
import os
import re
import socket
import time
from typing import Any, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse, urlsplit

import httpx

from oi_core.transport import (
    HTTP_TIMING,
    MAX_ERROR_BODY_BYTES,
    MAX_HTTP_BODY_BYTES,
    RequestCancelledError,
    classify_http_status,
    current_timing as _transport_current_timing,
    jittered_backoff,
    loads,
    openai_chat_base,
    parse_retry_after,
    request_bytes,
    sleep_with_cancel,
)

try:
    from adapters.ctf.http_support import request_json as _http_support_request_json
except ImportError:  # pragma: no cover - optional compatibility facade
    _http_support_request_json = None

from adapters.ctf import ctf_tool_calls
from adapters.ctf.ctf_usage import UsageMeter, default_meter

_REAL_SLEEP = time.sleep
_REAL_MONOTONIC = time.monotonic
_REQUEST_CTX: ContextVar[tuple[Any, float | None] | None] = ContextVar(
    "_ctf_model_request_ctx", default=None
)
_CATEGORY_TO_FAILURE_KIND = {"auth": "authentication"}
_EMPTY_RESPONSE_RECOVERY = (
    "[RUNTIME RECOVERY] The previous attempt ended without a visible tool call "
    "or final answer. Keep the task, evidence, and reasoning rigor unchanged; "
    "finish this response with one valid tool call, or a concise final answer "
    "if the task is solved."
)


class LLMFailure(str):
    """String-compatible adapter error carrying a typed retry decision."""

    def __new__(cls, message, *, kind="unknown", retryable=False,
                status_code=None, retry_after=None):
        value = super().__new__(cls, str(message))
        value.kind = str(kind)
        value.retryable = bool(retryable)
        value.status_code = status_code
        value.retry_after = retry_after
        return value


def retry_after_seconds(value: Any) -> float | None:
    if not value:
        return None
    return parse_retry_after(str(value), max_seconds=float("inf"))


def failure_from_message(error: Any) -> LLMFailure:
    if isinstance(error, LLMFailure):
        return error
    text = str(error or "model request failed")
    lower = text.lower()
    match = re.search(r"^(?:http error\s*)?(\d{3})\b", lower)
    status = int(match.group(1)) if match else None
    if status in {401, 403} or any(marker in lower for marker in (
            "unauthorized", "forbidden", "invalid api key", "no_llm_key", "credential")):
        return LLMFailure(text, kind="authentication", status_code=status)
    if status == 429:
        return LLMFailure(text, kind="rate_limit", retryable=True, status_code=status)
    if status in {408, 425}:
        return LLMFailure(text, kind="timeout", retryable=True, status_code=status)
    if status in {500, 502, 503, 504, 529}:
        return LLMFailure(text, kind="server", retryable=True, status_code=status)
    if status == 413 or any(marker in lower for marker in (
            "context length", "context window", "context too long", "maximum context",
            "prompt is too long", "input is too long", "too many tokens",
            "token limit exceeded")):
        return LLMFailure(text, kind="context_limit", status_code=status)
    if status is not None:
        return LLMFailure(text, kind="invalid_request", status_code=status)
    if any(marker in lower for marker in ("timed out", "deadline exceeded", "read timeout")):
        return LLMFailure(text, kind="timeout", retryable=True)
    if any(marker in lower for marker in (
            "connection reset", "remote end closed", "temporarily unavailable",
            "service unavailable", "gateway timeout", "bad gateway")):
        return LLMFailure(text, kind="connection", retryable=True)
    if "no text content" in lower:
        return LLMFailure(text, kind="incomplete_response", retryable=True)
    if "invalid broker response" in lower or "protocol" in lower:
        return LLMFailure(text, kind="protocol")
    return LLMFailure(text)


def failure_from_exception(error: Any, *, redact: Callable[[Any], Any]) -> LLMFailure:
    safe_message = redact(str(error))[:300]
    if isinstance(error, RequestCancelledError):
        return LLMFailure(safe_message, kind="cancelled", retryable=False)
    if isinstance(error, HTTPError):
        status = error.code
        response_text = bytes(getattr(error, "response_body", b"")).decode(
            "utf-8", "replace")
        category, retryable = classify_http_status(status, response_text)
        kind = _CATEGORY_TO_FAILURE_KIND.get(category, category)
        headers = error.headers or {}
        retry_after = retry_after_seconds(headers.get("Retry-After"))
        return LLMFailure(safe_message, kind=kind, retryable=retryable,
                          status_code=status, retry_after=retry_after)
    if isinstance(error, URLError):
        if isinstance(error.reason, (TimeoutError, socket.timeout)):
            return LLMFailure(safe_message, kind="timeout", retryable=True)
        return LLMFailure(safe_message, kind="connection", retryable=True)
    if isinstance(error, (httpx.TimeoutException, TimeoutError, socket.timeout)):
        return LLMFailure(safe_message, kind="timeout", retryable=True)
    if isinstance(error, httpx.TransportError):
        cause = error.__cause__ or error.__context__
        if isinstance(cause, (TimeoutError, socket.timeout)):
            return LLMFailure(safe_message, kind="timeout", retryable=True)
        return LLMFailure(safe_message, kind="connection", retryable=True)
    if isinstance(error, ConnectionError):
        return LLMFailure(safe_message, kind="connection", retryable=True)
    if isinstance(error, (http.client.IncompleteRead, http.client.RemoteDisconnected)):
        return LLMFailure(safe_message, kind="connection", retryable=True)
    return failure_from_message(safe_message)


def retryable_llm_error(error: Any) -> bool:
    return failure_from_message(error).retryable


class ReasoningState:
    """最近一次模型回复的思考内容；只给本地对话展示，不写回 messages。"""

    def __init__(self) -> None:
        self._text = ""

    def clear(self) -> None:
        self._text = ""

    def get(self) -> str:
        return self._text

    def remember(self, message: Any) -> None:
        """Keep this turn's thinking beside the reply, not inside it."""
        self.clear()
        if not isinstance(message, dict):
            return
        raw = message.get("reasoning_content")
        if not isinstance(raw, str):
            raw = message.get("reasoning")
        if isinstance(raw, str):
            self._text = raw


class ModelEventHook:
    """Observability sink for provider attempts, retries and failures.

    The hook is optional; a broken listener must never break the model call.
    """

    def __init__(self) -> None:
        self._hook: Callable[[Mapping[str, Any]], None] | None = None

    def set(self, hook: Any) -> None:
        self._hook = hook if callable(hook) else None

    def emit(self, kind: str, **payload: Any) -> None:
        hook = self._hook
        if hook is None:
            return
        try:
            hook({"kind": kind, **payload})
        except Exception:
            # Observability must never break the model call.
            pass


def _lower_reasoning_effort(effort: str, empty_streak: int) -> str:
    for _ in range(min(empty_streak, 3)):
        effort = {"max": "high", "high": "medium",
                  "medium": "low", "low": ""}.get(effort.lower(), effort)
    return effort


class ModelClient:
    """显式依赖装配的模型客户端；core 装配注入，champion 薄包装复用。"""

    def __init__(self, *,
                 meter: UsageMeter | None = None,
                 transport: Callable[..., Any] | None = None,
                 session_headers: Callable[..., Any] | None = None,
                 redact: Callable[[Any], Any] | None = None,
                 log: Callable[[str], None] | None = None,
                 environ: Mapping[str, str] | None = None,
                 session_id: str | None = None,
                 event_hook: ModelEventHook | None = None,
                 reasoning: ReasoningState | None = None,
                 timing_var: Any = None,
                 current_timing: Callable[[], Any] | None = None,
                 time_module: Any = None,
                 max_tokens: int = 65536,
                 timeout: int = 240,
                 retries: int = 3,
                 max_retry_delay: int = 60) -> None:
        self.meter = meter or default_meter
        self._transport = transport
        self._session_headers = session_headers
        self._redact = redact or (lambda value: value)
        self._log = log or (lambda _msg: None)
        self._environ = os.environ if environ is None else environ
        self._session_id = session_id
        self.events = event_hook or ModelEventHook()
        self.reasoning = reasoning or ReasoningState()
        self._timing_var = HTTP_TIMING if timing_var is None else timing_var
        self._current_timing = (
            _transport_current_timing if current_timing is None else current_timing
        )
        self._time = time_module or time
        self.max_tokens = max_tokens
        self.timeout = timeout
        self.retries = max(1, retries)
        self.max_retry_delay = max_retry_delay
        self._empty_streak = 0
        self._reasoning_downgrade = str(
            self._environ.get("LLM_REASONING_DOWNGRADE", "")
        ).strip().lower() in {"1", "true", "yes", "on"}
        self.last_finish_reason = ""

    # ── 单次 provider 请求 ─────────────────────────────────────────────

    def _tag_timing(self, **fields: Any) -> None:
        timing = self._current_timing() if self._current_timing else None
        if isinstance(timing, dict):
            timing.update(fields)
        reason = fields.get("finish_reason")
        if isinstance(reason, str) and reason:
            self.last_finish_reason = reason

    def _post_json(
        self,
        url: str,
        token: str,
        payload: dict[str, Any],
        timeout: float,
        *,
        headers: Mapping[str, str] | None = None,
        cancel_event: Any = None,
        deadline: float | None = None,
    ) -> tuple[dict[str, Any] | None, Any]:
        if (
            self._transport is not None
            and self._transport is not _http_support_request_json
        ):
            if headers is None:
                data = self._transport(url, token, "POST", payload, timeout)
            else:
                data = self._transport(
                    url, token, "POST", payload, timeout, headers=headers
                )
            return data, None

        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.fragment
        ):
            raise ValueError("invalid API URL")

        req_headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (compatible; TPCTF-Agent/1.0)",
        }
        if token:
            req_headers["Authorization"] = "Bearer " + token
        for name, value in (headers or {}).items():
            if not isinstance(name, str) or not isinstance(value, str):
                raise ValueError("extra headers must be text")
            if any(char in name or char in value for char in "\r\n"):
                raise ValueError("extra headers must not contain line breaks")
            if name.lower() in {"authorization", "content-type", "accept"}:
                raise ValueError("extra headers must not override request headers")
            req_headers[name] = value

        status, resp_headers, raw = request_bytes(
            "POST",
            url,
            headers=req_headers,
            json_body=payload,
            timeout=float(timeout),
            deadline=deadline,
            cancel_event=cancel_event,
            max_bytes=min(8 * 1024 * 1024, MAX_HTTP_BODY_BYTES),
        )
        if status >= 300:
            body_text = raw[:MAX_ERROR_BODY_BYTES].decode("utf-8", "replace")
            category, retryable = classify_http_status(status, body_text)
            kind = _CATEGORY_TO_FAILURE_KIND.get(category, category)
            retry_after_raw = (
                resp_headers.get("retry-after") or resp_headers.get("Retry-After")
            )
            retry_after = parse_retry_after(
                retry_after_raw,
                max_seconds=max(3600.0, float(self.max_retry_delay) + 1.0),
            )
            safe_detail = str(self._redact(body_text))[:200]
            message = (
                f"HTTP Error {status}: {safe_detail}"
                if safe_detail
                else f"HTTP Error {status}"
            )
            return None, LLMFailure(
                message,
                kind=kind,
                retryable=retryable,
                status_code=status,
                retry_after=retry_after,
            )

        value = loads(raw or b"{}")
        if not isinstance(value, dict):
            raise ValueError("API response must be a JSON object")
        return value, None

    def once(
        self,
        messages: list[dict[str, Any]],
        max_tokens: int,
        timeout: int | float,
        *,
        cancel_event: Any = None,
        deadline: float | None = None,
        reasoning_effort: str | None = None,
    ) -> tuple[str, Any]:
        self.reasoning.clear()
        self.last_finish_reason = ""
        ctx_cancel, ctx_deadline = _REQUEST_CTX.get() or (None, None)
        if cancel_event is None:
            cancel_event = ctx_cancel
        if deadline is None:
            deadline = ctx_deadline
        env = self._environ
        if env.get("CORTEX_AGENT_URL"):
            data, err = self._post_json(
                env["CORTEX_AGENT_URL"].rstrip("/") + "/agent/llm",
                env.get("CORTEX_AGENT_TOKEN", ""),
                {"messages": messages, "max_tokens": max_tokens},
                timeout,
                cancel_event=cancel_event,
                deadline=deadline,
            )
            if err is not None:
                return "", err
            self._tag_timing(transport="broker", response_choices=1)
            self.meter.record_usage(data)
            self.reasoning.remember(data)
            native = ctf_tool_calls.native_tool_call(data)
            if native:
                return native, None
            content = data.get("content")
            if isinstance(content, list):
                content = "".join(part.get("text", "") for part in content
                                  if isinstance(part, dict))
            if isinstance(content, str):
                return content, None
            return "", LLMFailure("invalid broker response", kind="protocol")
        key = env.get("LLM_API_KEY", "") or env.get("OPENAI_API_KEY", "")
        model = env.get("LLM_MODEL", "") or env.get("OPENAI_MODEL", "")
        base = env.get("LLM_BASE_URL", "") or env.get("OPENAI_BASE_URL", "")
        if not key:
            return "", LLMFailure("no_llm_key", kind="authentication")
        base = openai_chat_base(base)
        # 部分网关（MiniMax 等）拒绝只有 system 的消息，报 chat content is empty。
        # 无 user/assistant 轮次时补一条最小 user，保证首轮可发。
        if not any(isinstance(message, dict)
                   and str(message.get("role")) != "system"
                   for message in messages):
            messages = list(messages) + [{"role": "user",
                                          "content": "开始执行任务。"}]
        payload: dict[str, Any] = {"model": model, "messages": messages,
                                   "max_tokens": max_tokens}
        effort = (env.get("LLM_REASONING_EFFORT", "")
                  if reasoning_effort is None else reasoning_effort)
        if (effort and self._reasoning_downgrade
                and self._empty_streak > 0 and reasoning_effort is None):
            # 连续空内容（纯思考无正文）时按连续次数渐进降推理强度，让模型产出
            # 正文/工具调用，而不是原样重发同一高推理请求空转。
            effort = _lower_reasoning_effort(effort, self._empty_streak)
        if effort:
            payload["reasoning_effort"] = effort
        headers = self._session_headers(base, self._session_id) if self._session_headers else None
        data, err = self._post_json(
            base + "/chat/completions",
            key,
            payload,
            timeout,
            headers=headers,
            cancel_event=cancel_event,
            deadline=deadline,
        )
        if err is not None:
            return "", err
        self._tag_timing(transport="direct", model=model,
                         base_host=urlparse(base).hostname or "")
        self.meter.record_usage(data)
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            self._tag_timing(finish_reason="no_choices", response_choices=0)
            return "", LLMFailure("model returned no choices", kind="incomplete_response")
        self._tag_timing(finish_reason=choices[0].get("finish_reason"),
                         response_choices=len(choices))
        message = choices[0].get("message")
        self.reasoning.remember(message)
        native = ctf_tool_calls.native_tool_call(message) if isinstance(message, dict) else None
        if native:
            self._empty_streak = 0
            return native, None
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content
                              if isinstance(part, dict))
        if isinstance(content, str) and content.strip():
            self._empty_streak = 0
            return content, None
        self._empty_streak += 1
        return "", LLMFailure("model returned no text content",
                              kind="incomplete_response", retryable=True)

    # ── 重试循环 ───────────────────────────────────────────────────────

    def complete(self, messages: list[dict[str, Any]], max_tokens: int | None = None,
                 timeout: int | None = None, cancel_event: Any = None,
                 attempt_guard: Callable[[], bool] | None = None,
                 deadline: float | None = None,
                 once_fn: Callable[..., tuple[str, Any]] | None = None,
                 stream: bool = False,
                 reasoning_effort: str | None = None) -> tuple[str, Any]:
        # D8 协议预留：stream 签名已就位但当前恒按整响应处理，不向请求体写 stream:true。
        max_tokens = max_tokens or self.max_tokens
        timeout = timeout or self.timeout
        once = once_fn or self.once
        last: Any = ""
        if not self.meter.active_var.get():
            self.meter.begin()
        isolated_empty_streak = reasoning_effort is not None
        previous_empty_streak = self._empty_streak
        if isolated_empty_streak:
            self._empty_streak = 0
        try:
            for attempt in range(self.retries):
                if cancel_event is not None and cancel_event.is_set():
                    return "", "[CANCELLED]"
                if deadline is not None and self._time.monotonic() >= deadline:
                    return "", LLMFailure("run deadline exceeded", kind="deadline_exceeded")
                request_timeout = timeout
                if deadline is not None:
                    remaining = deadline - self._time.monotonic()
                    if remaining <= 0:
                        return "", LLMFailure("run deadline exceeded", kind="deadline_exceeded")
                    request_timeout = min(timeout, remaining)
                if attempt_guard is not None and not attempt_guard():
                    return "", LLMFailure("model request attempt budget exhausted",
                                          kind="budget_exceeded")
                self.events.emit("model_attempt", attempt=attempt + 1,
                                 retries=self.retries, timeout=round(request_timeout, 1))
                self.meter.begin_attempt()
                attempt_timing: dict[str, Any] = {}
                timing_token = (
                    self._timing_var.set(attempt_timing)
                    if self._timing_var is not None else None
                )
                ctx_token = _REQUEST_CTX.set((cancel_event, deadline))
                try:
                    request_messages = messages
                    if (attempt > 0 and isinstance(last, LLMFailure)
                            and last.kind == "incomplete_response"):
                        request_messages = list(messages)
                        request_messages.append({
                            "role": "user",
                            "content": _EMPTY_RESPONSE_RECOVERY,
                        })
                    if reasoning_effort is None:
                        content, err = once(
                            request_messages, max_tokens, request_timeout)
                    else:
                        attempt_effort = (
                            _lower_reasoning_effort(
                                reasoning_effort, self._empty_streak)
                            if self._reasoning_downgrade else reasoning_effort
                        )
                        content, err = once(
                            request_messages, max_tokens, request_timeout,
                            reasoning_effort=attempt_effort)
                except RequestCancelledError:
                    return "", "[CANCELLED]"
                except Exception as exc:
                    content, err = "", failure_from_exception(exc, redact=self._redact)
                finally:
                    _REQUEST_CTX.reset(ctx_token)
                    if timing_token is not None:
                        self._timing_var.reset(timing_token)
                    if (not attempt_timing.get("finish_reason")
                            and self.last_finish_reason):
                        attempt_timing["finish_reason"] = self.last_finish_reason
                    self.meter.finish_attempt()
                    self.meter.merge_timing(attempt_timing)
                if err == "[CANCELLED]" or (
                    cancel_event is not None and cancel_event.is_set()
                ):
                    return "", "[CANCELLED]"
                if deadline is not None and self._time.monotonic() >= deadline:
                    return "", LLMFailure("run deadline exceeded", kind="deadline_exceeded")
                if not err:
                    if ctf_tool_calls.incomplete_tool_response(content):
                        err = LLMFailure("model returned an incomplete tool call",
                                         kind="incomplete_response", retryable=True)
                    else:
                        return content, None
                failure = failure_from_message(err)
                last = failure
                if not failure.retryable or attempt + 1 >= self.retries:
                    self.events.emit("model_failed", attempt=attempt + 1,
                                     retries=self.retries, error=str(failure))
                    return "", failure
                if failure.retry_after is not None and failure.retry_after > self.max_retry_delay:
                    self.events.emit("model_failed", attempt=attempt + 1,
                                     retries=self.retries, error=str(failure))
                    return "", failure
                self._log(f"[!] transient LLM error ({attempt + 1}/{self.retries}): {failure}")
                time_patched = (
                    self._time is not time
                    or getattr(self._time, "sleep", None) is not _REAL_SLEEP
                    or getattr(self._time, "monotonic", None) is not _REAL_MONOTONIC
                )
                if not time_patched:
                    # 429 限流通常是并发窗口内的短时拥堵，1s/2s 的短退避会在
                    # 10 并发下很快耗尽重试；对限流使用 2s 起步、30s 封顶的
                    # 抖动退避，其他错误仍保持原有快速重试节奏。
                    rate_limited = failure.kind == "rate_limit"
                    delay = jittered_backoff(
                        attempt,
                        base=2.0 if rate_limited else 1.0,
                        cap=max(30.0 if rate_limited else 8.0,
                                float(failure.retry_after or 0.0)),
                        retry_after=failure.retry_after,
                        deadline=deadline,
                    )
                    self.events.emit("model_retry", attempt=attempt + 1,
                                     retries=self.retries, error=str(failure), wait=delay)
                    if deadline is not None and self._time.monotonic() >= deadline:
                        return "", LLMFailure("run deadline exceeded", kind="deadline_exceeded")
                    self.meter.add_retry_wait(delay)
                    if not sleep_with_cancel(delay, cancel_event, deadline=deadline):
                        if cancel_event is not None and cancel_event.is_set():
                            return "", "[CANCELLED]"
                        return "", LLMFailure("run deadline exceeded", kind="deadline_exceeded")
                else:
                    delay = max(min(8, 2 ** attempt), failure.retry_after or 0)
                    self.events.emit("model_retry", attempt=attempt + 1,
                                     retries=self.retries, error=str(failure), wait=delay)
                    if deadline is not None:
                        remaining = deadline - self._time.monotonic()
                        if remaining <= 0:
                            return "", LLMFailure("run deadline exceeded", kind="deadline_exceeded")
                        delay = min(delay, remaining)
                    self.meter.add_retry_wait(delay)
                    if cancel_event is not None:
                        if cancel_event.wait(delay):
                            return "", "[CANCELLED]"
                        if deadline is not None and self._time.monotonic() >= deadline:
                            return "", LLMFailure("run deadline exceeded", kind="deadline_exceeded")
                    else:
                        self._time.sleep(delay)
            return "", last
        finally:
            if isolated_empty_streak:
                self._empty_streak = previous_empty_streak
            self.meter.finalize_duration(self._time)
            self.meter.end()
