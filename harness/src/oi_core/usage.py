"""模型用量记账：请求级 ledger 与运行级 totals 分离。

- 运行级 totals（``UsageMeter._totals``）由实例持有、加锁累计，跨请求汇总；
- 请求级 ledger 挂在 ContextVar 上，线程/上下文隔离，并发任务用量不串；
- provider 未上报的维度保持 ``None``，不猜比例、不补 0。

本模块不 import ``champion_agent``；champion 入口仅保留同签名薄包装与
模块级便捷函数，供 core 装配与既有测试使用。
"""
from __future__ import annotations

import threading
import time
from contextvars import ContextVar
from typing import Any, Mapping

# Provider 缓存读 token 的常见字段名（主字段优先）。
CACHE_READ_FIELDS = ("prompt_cache_hit_tokens", "cache_read_input_tokens", "cached_tokens")
CACHE_READ_DETAIL_FIELDS = ("prompt_tokens_details", "input_tokens_details")
CACHE_MISS_FIELDS = ("prompt_cache_miss_tokens",)

_TIMING_KEYS = (
    "duration_seconds", "ttft_seconds", "retry_wait_seconds", "finish_reason",
    "provider_status", "model", "request_bytes", "response_bytes", "attempts",
)


def usage_count(usage: Mapping[str, Any], fields: tuple[str, ...]) -> int | None:
    """Return the first non-negative int among the named provider fields."""
    for field in fields:
        value = usage.get(field)
        if type(value) is int and value >= 0:
            return value
    return None


def usage_cache_read(usage: Mapping[str, Any]) -> int | None:
    """Read one cache-hit count, preferring the provider's primary field."""
    value = usage_count(usage, CACHE_READ_FIELDS)
    if value is not None:
        return value
    for field in CACHE_READ_DETAIL_FIELDS:
        details = usage.get(field)
        if isinstance(details, dict):
            value = usage_count(details, ("cached_tokens",))
            if value is not None:
                return value
    return None


def cache_hit_rate(read_tokens: Any, miss_tokens: Any, input_tokens: Any) -> float | None:
    """Return cache reads over observed prompt tokens; never guess a ratio."""
    if type(read_tokens) is not int or read_tokens < 0:
        return None
    if type(miss_tokens) is int and miss_tokens >= 0:
        total = read_tokens + miss_tokens
        return round(read_tokens / total, 4) if total else None
    if (type(input_tokens) is int and input_tokens > 0
            and read_tokens <= input_tokens):
        return round(read_tokens / input_tokens, 4)
    return None


def _empty_totals() -> dict[str, int]:
    return {
        "input_tokens": 0, "output_tokens": 0,
        "cache_read_tokens": 0, "cache_miss_tokens": 0,
        "usage_reports": 0, "cache_read_reports": 0, "cache_miss_reports": 0,
    }


def _new_ledger() -> dict[str, Any]:
    return {
        "request_attempts": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_miss_tokens": 0,
        "input_complete": True,
        "output_complete": True,
        "cache_read_complete": True,
        "cache_miss_complete": True,
        "current_attempt": None,
        "started_at": time.monotonic(),
        "attempts": [],
        "ttft_seconds": None,
        "duration_seconds": None,
        "retry_wait_seconds": 0.0,
        "finish_reason": None,
        "provider_status": None,
        "model": None,
        "request_bytes": 0,
        "response_bytes": 0,
    }


class UsageMeter:
    """Per-run model usage ledger and totals.

    A meter owns its own totals lock and ContextVars; two meters never share
    accumulated tokens. Within one meter, the request ledger is context-local
    so concurrent tasks/threads do not mix their per-request figures.
    """

    def __init__(self) -> None:
        self._totals = _empty_totals()
        self._lock = threading.Lock()
        self._ledger: ContextVar[Any] = ContextVar("oi_core_model_usage", default=None)
        self._active: ContextVar[bool] = ContextVar("oi_core_model_usage_active", default=False)

    @property
    def active_var(self) -> ContextVar[bool]:
        return self._active

    # ── 请求级 ledger 生命周期 ──────────────────────────────────────────

    def begin(self) -> None:
        """Start a context-local usage ledger for one adapter request."""
        self._ledger.set(_new_ledger())
        self._active.set(True)

    def end(self) -> None:
        """End the active request ledger without discarding its snapshot."""
        self._active.set(False)

    def begin_attempt(self) -> None:
        """Open the counting window for one network attempt.

        Must be paired with ``finish_attempt``. Calling it outside an active
        ledger is a no-op: callers may reuse the meter without extra guards.
        """
        state = self._ledger.get()
        if state is not None:
            state["request_attempts"] += 1
            state["current_attempt"] = {
                "input_tokens": False, "output_tokens": False,
                "cache_read_tokens": False, "cache_miss_tokens": False,
            }

    def finish_attempt(self) -> None:
        """Close the window and mark dimensions the provider never reported.

        Only dimensions reported while the window was open count as complete;
        a dimension absent from the response stays incomplete so snapshots can
        return ``None`` instead of a fabricated zero.
        """
        state = self._ledger.get()
        if state is None or state["current_attempt"] is None:
            return
        for dimension in ("input_tokens", "output_tokens",
                          "cache_read_tokens", "cache_miss_tokens"):
            if not state["current_attempt"][dimension]:
                state[dimension.replace("_tokens", "_complete")] = False
        state["current_attempt"] = None

    # ── 用量记录 ───────────────────────────────────────────────────────

    def record_usage(self, data: Mapping[str, Any]) -> None:
        """Fold one provider usage payload into totals and the request ledger.

        Totals always accumulate, even outside a request or attempt window.
        The request ledger only accumulates while an attempt window is open;
        this asymmetry is deliberate, so a missed ``begin_attempt`` yields
        correct run totals but an empty per-request snapshot.
        """
        usage = data.get("usage") if isinstance(data, dict) else None
        if not isinstance(usage, dict):
            return
        input_tokens = usage.get("prompt_tokens", usage.get("input_tokens"))
        output_tokens = usage.get("completion_tokens", usage.get("output_tokens"))
        cache_read = usage_cache_read(usage)
        cache_miss = usage_count(usage, CACHE_MISS_FIELDS)
        state = self._ledger.get()
        with self._lock:
            self._totals["usage_reports"] += 1
            if cache_read is not None:
                self._totals["cache_read_tokens"] += cache_read
                self._totals["cache_read_reports"] += 1
            if cache_miss is not None:
                self._totals["cache_miss_tokens"] += cache_miss
                self._totals["cache_miss_reports"] += 1
        if type(input_tokens) is int and input_tokens >= 0:
            with self._lock:
                self._totals["input_tokens"] += input_tokens
            if state is not None and state["current_attempt"] is not None:
                state["input_tokens"] += input_tokens
                state["current_attempt"]["input_tokens"] = True
        if type(output_tokens) is int and output_tokens >= 0:
            with self._lock:
                self._totals["output_tokens"] += output_tokens
            if state is not None and state["current_attempt"] is not None:
                state["output_tokens"] += output_tokens
                state["current_attempt"]["output_tokens"] = True
        if cache_read is not None and state is not None and state["current_attempt"] is not None:
            state["cache_read_tokens"] += cache_read
            state["current_attempt"]["cache_read_tokens"] = True
        if cache_miss is not None and state is not None and state["current_attempt"] is not None:
            state["cache_miss_tokens"] += cache_miss
            state["current_attempt"]["cache_miss_tokens"] = True

    def add_retry_wait(self, delay: float) -> None:
        """Accumulate provider-requested backoff time for the request snapshot."""
        state = self._ledger.get()
        if state is not None:
            state["retry_wait_seconds"] += delay

    def finalize_duration(self, clock: Any) -> None:
        """Freeze wall-clock duration for the request from the injected clock.

        The clock is injected rather than imported so tests can pin time.
        """
        state = self._ledger.get()
        if state is not None:
            started = state.get("started_at")
            if type(started) in (int, float):
                state["duration_seconds"] = round(
                    max(0.0, clock.monotonic() - started), 3)

    def merge_timing(self, timing: Mapping[str, Any]) -> None:
        """Fold one provider attempt into the context-local usage ledger."""
        state = self._ledger.get()
        if state is None or not isinstance(timing, dict) or not timing:
            return
        state["attempts"].append(dict(timing))
        if state["ttft_seconds"] is None:
            started = timing.get("request_started_at")
            first = timing.get("first_byte_at")
            if type(started) in (int, float) and type(first) in (int, float):
                state["ttft_seconds"] = round(max(0.0, first - started), 3)
        for key, source in (("finish_reason", "finish_reason"),
                            ("model", "model"),
                            ("provider_status", "status_code")):
            value = timing.get(source)
            if value is not None:
                state[key] = value
        for key in ("request_bytes", "response_bytes"):
            value = timing.get(key)
            if type(value) is int and value >= 0:
                state[key] += value

    # ── 快照与汇总 ──────────────────────────────────────────────────────

    def snapshot(self) -> dict[str, Any]:
        state = self._ledger.get()
        timing: dict[str, Any] = {
            "duration_seconds": None, "ttft_seconds": None,
            "retry_wait_seconds": 0.0, "finish_reason": None,
            "provider_status": None, "model": None,
            "request_bytes": 0, "response_bytes": 0, "attempts": [],
        }
        if state is not None:
            for key in timing:
                if key in state and state[key] is not None:
                    timing[key] = state[key]
        if state is None or state["request_attempts"] == 0:
            return {"request_attempts": 0, "input_tokens": None, "output_tokens": None,
                    "cache_read_tokens": None, "cache_hit_rate": None,
                    "usage_complete": False, **timing}
        input_tokens = state["input_tokens"] if state["input_complete"] else None
        cache_read = state["cache_read_tokens"] if state["cache_read_complete"] else None
        cache_miss = state["cache_miss_tokens"] if state["cache_miss_complete"] else None
        return {
            "request_attempts": state["request_attempts"],
            "input_tokens": input_tokens,
            "output_tokens": (state["output_tokens"] if state["output_complete"] else None),
            "cache_read_tokens": cache_read,
            "cache_hit_rate": cache_hit_rate(cache_read, cache_miss, input_tokens),
            "usage_complete": state["input_complete"] and state["output_complete"],
            **timing,
        }

    def totals(self) -> dict[str, int]:
        """Keep the legacy totals shape used by existing consumers."""
        with self._lock:
            return {"input_tokens": self._totals["input_tokens"],
                    "output_tokens": self._totals["output_tokens"]}

    def summary(self) -> dict[str, Any]:
        """Return run-level totals, leaving cache fields unknown when unreported."""
        with self._lock:
            data = dict(self._totals)
        cache_read = (data["cache_read_tokens"]
                      if data["usage_reports"] > 0
                      and data["cache_read_reports"] == data["usage_reports"] else None)
        cache_miss = (data["cache_miss_tokens"]
                      if data["usage_reports"] > 0
                      and data["cache_miss_reports"] == data["usage_reports"] else None)
        return {
            "input_tokens": data["input_tokens"],
            "output_tokens": data["output_tokens"],
            "cache_read_tokens": cache_read,
            "cache_hit_rate": cache_hit_rate(
                cache_read, cache_miss, data["input_tokens"]),
        }

    def reset(self) -> None:
        """Clear run totals only; an in-flight request ledger is untouched."""
        with self._lock:
            for key in self._totals:
                self._totals[key] = 0


# 模块级默认单例：champion 薄包装与旧 v1 循环委托它；core 装配可另建实例。
default_meter = UsageMeter()


def begin_model_usage() -> None:
    default_meter.begin()


def end_model_usage() -> None:
    default_meter.end()


def model_usage_snapshot() -> dict[str, Any]:
    return default_meter.snapshot()


def record_usage(data: Mapping[str, Any]) -> None:
    default_meter.record_usage(data)


def begin_usage_attempt() -> None:
    default_meter.begin_attempt()


def finish_usage_attempt() -> None:
    default_meter.finish_attempt()


def merge_model_timing(timing: Mapping[str, Any]) -> None:
    default_meter.merge_timing(timing)


def usage_totals() -> dict[str, int]:
    return default_meter.totals()


def usage_summary() -> dict[str, Any]:
    return default_meter.summary()


def reset_usage_totals() -> None:
    default_meter.reset()
