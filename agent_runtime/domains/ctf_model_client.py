"""模型客户端：传输装配、重试/超时/失败分类、事件钩子与思考留存。

本模块是 core 模型调用的内核实现：传输（``request_json``）、会话头、
脱敏、日志、用量记账、事件钩子与环境配置全部在构造期显式注入，
不回退访问 ``champion_agent`` 模块命名空间。champion 入口保留同签名薄
包装与模块级便捷函数，供 core 装配与既有测试使用。

错误分类与重试语义与原实现逐字对齐：429/408/425/5xx 可重试，
401/403/上下文超限不可重试，传输未知错误按连接/超时归类。
"""
from __future__ import annotations

import http.client
import os
import re
import socket
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse

from . import ctf_tool_calls
from .ctf_usage import UsageMeter, default_meter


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
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        try:
            stamp = parsedate_to_datetime(value)
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            return max(0.0, (stamp - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None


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
    if status in {500, 502, 503, 504}:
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
    if isinstance(error, HTTPError):
        status = error.code
        response_text = bytes(getattr(error, "response_body", b"")).decode(
            "utf-8", "replace").lower()
        context_overflow = any(marker in response_text for marker in (
            "context length", "context window", "context too long", "maximum context",
            "prompt is too long", "input is too long", "too many tokens",
            "token limit exceeded"))
        kind = ("authentication" if status in {401, 403} else
                "rate_limit" if status == 429 else
                "timeout" if status in {408, 425} else
                "server" if status in {500, 502, 503, 504} else
                "context_limit" if status == 413 or context_overflow else "invalid_request")
        retryable = kind in {"rate_limit", "timeout", "server"}
        headers = error.headers or {}
        retry_after = retry_after_seconds(headers.get("Retry-After"))
        return LLMFailure(safe_message, kind=kind, retryable=retryable,
                          status_code=status, retry_after=retry_after)
    if isinstance(error, URLError):
        if isinstance(error.reason, (TimeoutError, socket.timeout)):
            return LLMFailure(safe_message, kind="timeout", retryable=True)
        return LLMFailure(safe_message, kind="connection", retryable=True)
    if isinstance(error, (TimeoutError, socket.timeout)):
        return LLMFailure(safe_message, kind="timeout", retryable=True)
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
        self._timing_var = timing_var
        self._current_timing = current_timing
        self._time = time_module or time
        self.max_tokens = max_tokens
        self.timeout = timeout
        self.retries = max(1, retries)
        self.max_retry_delay = max_retry_delay
        self._empty_streak = 0
        self.last_finish_reason = ""

    # ── 单次 provider 请求 ─────────────────────────────────────────────

    def _tag_timing(self, **fields: Any) -> None:
        timing = self._current_timing() if self._current_timing else None
        if isinstance(timing, dict):
            timing.update(fields)
        reason = fields.get("finish_reason")
        if isinstance(reason, str) and reason:
            self.last_finish_reason = reason

    def once(self, messages: list[dict[str, Any]], max_tokens: int,
             timeout: int) -> tuple[str, Any]:
        self.reasoning.clear()
        self.last_finish_reason = ""
        env = self._environ
        if env.get("CORTEX_AGENT_URL"):
            data = self._transport(
                env["CORTEX_AGENT_URL"].rstrip("/") + "/agent/llm",
                env.get("CORTEX_AGENT_TOKEN", ""), "POST",
                {"messages": messages, "max_tokens": max_tokens}, timeout)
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
        base = (base or "https://api.openai.com/v1").rstrip("/")
        if "://" not in base:
            base = "https://" + base
        # 本客户端说的是 OpenAI 线协议。若配置把 Anthropic 兼容前缀写进 base，
        # 拼出来的 /anthropic/chat/completions 在多家网关上直接 404，先剥掉。
        if base.endswith("/anthropic"):
            base = base[: -len("/anthropic")]
        if urlparse(base).path in {"", "/"}:
            base += "/v1"
        # 部分网关（MiniMax 等）拒绝只有 system 的消息，报 chat content is empty。
        # 无 user/assistant 轮次时补一条最小 user，保证首轮可发。
        if not any(isinstance(message, dict)
                   and str(message.get("role")) != "system"
                   for message in messages):
            messages = list(messages) + [{"role": "user",
                                          "content": "开始执行任务。"}]
        payload: dict[str, Any] = {"model": model, "messages": messages,
                                   "max_tokens": max_tokens}
        effort = env.get("LLM_REASONING_EFFORT", "")
        if effort and self._empty_streak > 0:
            # 连续空内容（纯思考无正文）时按连续次数渐进降推理强度，让模型产出
            # 正文/工具调用，而不是原样重发同一高推理请求空转。
            for _ in range(min(self._empty_streak, 3)):
                effort = {"max": "high", "high": "medium",
                          "medium": "low", "low": ""}.get(effort.lower(), effort)
        if effort:
            payload["reasoning_effort"] = effort
        headers = self._session_headers(base, self._session_id) if self._session_headers else None
        data = self._transport(base + "/chat/completions", key, "POST", payload, timeout,
                               headers=headers)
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
        if isinstance(content, str):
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
                 stream: bool = False) -> tuple[str, Any]:
        # D8 协议预留：stream 签名已就位但当前恒按整响应处理，不向请求体写 stream:true。
        max_tokens = max_tokens or self.max_tokens
        timeout = timeout or self.timeout
        once = once_fn or self.once
        last: Any = ""
        if not self.meter.active_var.get():
            self.meter.begin()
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
                if self._timing_var is not None:
                    self._timing_var.set(attempt_timing)
                try:
                    content, err = once(messages, max_tokens, request_timeout)
                except Exception as exc:
                    content, err = "", failure_from_exception(exc, redact=self._redact)
                finally:
                    if self._timing_var is not None:
                        self._timing_var.set(None)
                    if (not attempt_timing.get("finish_reason")
                            and self.last_finish_reason):
                        attempt_timing["finish_reason"] = self.last_finish_reason
                    self.meter.finish_attempt()
                    self.meter.merge_timing(attempt_timing)
                if cancel_event is not None and cancel_event.is_set():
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
            self.meter.finalize_duration(self._time)
            self.meter.end()
