"""B14 可观测性：span 全链路记录、OTel 可选导出与刹车事件账本。

设计要点：
- 内核零外部依赖：span 用 16 位十六进制 id（OTel SpanId 口径），trace 用 32 位。
- 导出是可选的：默认不联网；只有显式传 endpoint 或设置环境变量
  ``OTEL_EXPORTER_OTLP_ENDPOINT`` 才发 OTLP/HTTP JSON；失败只返回错误信息，
  绝不抛异常影响运行。
- 刹车账本把会让运行停下/受限的事件按 sequence 排序保存并可重放，
  用于回答“这次为什么停”。
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence


def new_span_id() -> str:
    """16 位十六进制（8 字节）SpanId。"""
    return secrets.token_hex(8)


def normalize_trace_id(trace_id: str) -> str:
    """把内核 trace_id（可能是 run_id）稳定映射成 OTel 32 位十六进制。"""
    raw = str(trace_id or "")
    if len(raw) == 32 and all(ch in "0123456789abcdef" for ch in raw.lower()):
        return raw.lower()
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True)
class SpanHandle:
    trace_id: str
    span_id: str
    parent_span_id: str
    name: str
    start_ns: int
    attributes: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class SpanRecord:
    trace_id: str
    span_id: str
    parent_span_id: str
    name: str
    start_ns: int
    end_ns: int
    status: str = "ok"
    error: str = ""
    attributes: Mapping[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "name": self.name,
            "start_ns": self.start_ns,
            "end_ns": self.end_ns,
            "duration_ns": max(0, self.end_ns - self.start_ns),
            "status": self.status,
            "error": self.error,
            "attributes": dict(self.attributes),
        }


def _clean_attributes(attributes: Mapping[str, Any] | None) -> tuple[tuple[str, str], ...]:
    if not attributes:
        return ()
    cleaned: list[tuple[str, str]] = []
    for key, value in sorted(attributes.items(), key=lambda item: str(item[0])):
        if value is None:
            continue
        cleaned.append((str(key), str(value)[:500]))
    return tuple(cleaned)


class SpanRecorder:
    """线程安全的 span 收集器：start/finish 可跨线程（工具在工作线程里收尾）。"""

    def __init__(self, trace_id: str = "", *, clock: Callable[[], int] | None = None,
                 id_factory: Callable[[], str] | None = None) -> None:
        self.trace_id = str(trace_id or "")
        self._clock = clock or time.time_ns
        self._id_factory = id_factory or new_span_id
        self._lock = threading.Lock()
        self._open: dict[str, SpanHandle] = {}
        self._records: list[SpanRecord] = []
        self._order: dict[str, int] = {}

    def start(self, name: str, parent_span_id: str = "",
              attributes: Mapping[str, Any] | None = None) -> SpanHandle:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("span name must be non-empty text")
        with self._lock:
            parent_id = str(parent_span_id or "")
            if parent_id:
                known = (parent_id in self._open
                         or any(item.span_id == parent_id for item in self._records))
                if not known:
                    # 父 span 必须先存在：新 span 只能指向已登记 span，天然无环。
                    raise ValueError(f"unknown parent span: {parent_id}")
            elif self.trace_id and (
                    any(not item.parent_span_id for item in self._open.values())
                    or any(not item.parent_span_id for item in self._records)):
                raise ValueError("trace already has a root span")
            span_id = self._id_factory()
            while span_id in self._open or any(
                    item.span_id == span_id for item in self._records):
                span_id = self._id_factory()
            handle = SpanHandle(
                trace_id=self.trace_id, span_id=span_id,
                parent_span_id=parent_id, name=name.strip(),
                start_ns=int(self._clock()),
                attributes=_clean_attributes(attributes))
            self._open[span_id] = handle
            self._order[span_id] = len(self._order)
        return handle

    def finish(self, handle: SpanHandle | str, *, status: str = "ok",
               error: str = "") -> SpanRecord | None:
        span_id = handle.span_id if isinstance(handle, SpanHandle) else str(handle)
        with self._lock:
            started = self._open.pop(span_id, None)
            if started is None:
                return None
            record = SpanRecord(
                trace_id=started.trace_id, span_id=started.span_id,
                parent_span_id=started.parent_span_id, name=started.name,
                start_ns=started.start_ns, end_ns=int(self._clock()),
                status=str(status), error=str(error or "")[:500],
                attributes=dict(started.attributes))
            self._records.append(record)
            return record

    def active_span_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._open)

    def spans(self) -> tuple[SpanRecord, ...]:
        with self._lock:
            # 按 span 开始创建顺序排序，保证根 span 在子 span 之前且结果稳定。
            return tuple(sorted(self._records,
                                key=lambda item: self._order.get(item.span_id, 0)))

    def to_dicts(self) -> list[dict[str, Any]]:
        return [record.to_dict() for record in self.spans()]

    def clear(self) -> None:
        with self._lock:
            self._open.clear()
            self._records.clear()
            self._order.clear()


def otlp_payload(spans: Sequence[SpanRecord],
                 service_name: str = "oi-core") -> dict[str, Any]:
    """把 SpanRecord 列表转成 OTLP/HTTP JSON（/v1/traces）请求体。"""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for span in spans:
        trace = normalize_trace_id(span.trace_id)
        grouped.setdefault(trace, []).append({
            "traceId": trace,
            "spanId": span.span_id,
            "parentSpanId": span.parent_span_id,
            "name": span.name,
            "kind": 1,
            "startTimeUnixNano": str(span.start_ns),
            "endTimeUnixNano": str(span.end_ns),
            "attributes": [
                {"key": key, "value": {"stringValue": value}}
                for key, value in span.attributes.items()
            ],
            "status": {
                "code": 2 if span.status == "error" else 1,
                "message": span.error,
            },
        })
    resource = {"attributes": [
        {"key": "service.name", "value": {"stringValue": service_name}}]}
    resource_spans = [
        {"resource": resource,
         "scopeSpans": [{"scope": {"name": "oi-core"}, "spans": items}]}
        for items in grouped.values()
    ]
    return {"resourceSpans": resource_spans}


def _default_opener(target: str, headers: Mapping[str, str], body: bytes,
                    timeout: float) -> int:
    """POST through the shared bounded transport; returns HTTP status."""
    from ..transport.http import request_bytes
    status, _headers, _body = request_bytes(
        "POST", target, headers=headers, content=body, timeout=timeout)
    return int(status)


def export_spans(
    spans: Sequence[SpanRecord],
    *,
    endpoint: str = "",
    headers: Mapping[str, str] | None = None,
    timeout: float = 2.0,
    opener: Callable[..., Any] | None = None,
    file_path: str | os.PathLike[str] | None = None,
    service_name: str = "oi-core",
) -> dict[str, Any]:
    """可选 OTLP 导出：不抛异常，返回 {exported, skipped, error}。

    - ``file_path`` 给出时写本地 JSON 文件（离线留档）；
    - 否则写往 ``endpoint``（缺省读 ``OTEL_EXPORTER_OTLP_ENDPOINT``）；
    - 两者都没有则跳过，不发网络请求。
    """
    records = list(spans)
    if not records:
        return {"exported": 0, "skipped": True, "error": ""}
    payload = otlp_payload(records, service_name=service_name)
    if file_path:
        try:
            Path(file_path).write_text(
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                encoding="utf-8")
            return {"exported": len(records), "skipped": False, "error": ""}
        except Exception as exc:  # 导出失败绝不影响调用方
            return {"exported": 0, "skipped": False,
                    "error": f"{type(exc).__name__}: {exc}"[:500]}
    url = (endpoint or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip()
    if not url:
        return {"exported": 0, "skipped": True, "error": ""}
    if url.rstrip("/").endswith("/v1/traces"):
        target = url
    else:
        target = url.rstrip("/") + "/v1/traces"
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    request_headers = {"Content-Type": "application/json"}
    request_headers.update({str(k): str(v) for k, v in (headers or {}).items()})
    try:
        if opener is not None:
            import urllib.request
            request = urllib.request.Request(
                target, data=body, headers=request_headers, method="POST")
            response = opener(request, timeout=timeout)
            status = int(getattr(response, "status", 0) or 0)
            close = getattr(response, "close", None)
            if callable(close):
                close()
        else:
            status = _default_opener(target, request_headers, body, timeout)
        if status and not (200 <= status < 300):
            return {"exported": 0, "skipped": False,
                    "error": f"collector returned HTTP {status}"}
        return {"exported": len(records), "skipped": False, "error": ""}
    except Exception as exc:
        return {"exported": 0, "skipped": False,
                "error": f"{type(exc).__name__}: {exc}"[:500]}


# ── 刹车事件账本：会让运行停下/受限的事件 ─────────────────────────────

BRAKE_EVENT_KINDS: frozenset[str] = frozenset({
    "run_stopped",              # 取消 / 时限 / 外部指令停止
    "budget_exceeded",          # 请求次数或令牌预算耗尽
    "context_window_exceeded",  # 上下文窗口装不下
    "model_blocked",            # 模型拒答转 BLOCKED
    "needs_reconciliation",     # 未知副作用待对账
    "run_waiting_approval",     # 等待显式审批
    "turn_limit",               # 轮次上限
    "runtime_error",            # 未归类运行错误
    "model_fallback",           # 连败切换备用模型
    "intent_arbitration",       # 追问方向
    "tool_tombstoned",          # 流式预启动结果废弃
    "model_tool_input_error",   # 工具参数增量非法
    "hook_stopped",             # 停止钩子要求继续后又停止
})


@dataclass(frozen=True)
class BrakeRecord:
    sequence: int
    kind: str
    reason: str
    trace_id: str = ""
    span_id: str = ""
    parent_span_id: str = ""
    detail: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sequence": self.sequence,
            "kind": self.kind,
            "reason": self.reason,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "detail": dict(self.detail),
        }


def _event_fields(event: Any) -> tuple[int, str, Mapping[str, Any]]:
    if isinstance(event, Mapping):
        payload = event.get("payload")
        payload = payload if isinstance(payload, Mapping) else {}
        try:
            sequence = int(event.get("sequence", 0) or 0)
        except (TypeError, ValueError):
            sequence = 0
        return sequence, str(event.get("kind", "") or ""), payload
    try:
        sequence = int(getattr(event, "sequence", 0) or 0)
    except (TypeError, ValueError):
        sequence = 0
    payload = getattr(event, "payload", {})
    if not isinstance(payload, Mapping):
        payload = {}
    return sequence, str(getattr(event, "kind", "") or ""), payload


def _reason_from_payload(kind: str, payload: Mapping[str, Any]) -> str:
    if kind == "run_summary":
        status = payload.get("status")
        if isinstance(status, str) and status.strip() and status != "completed":
            return status[:500]
    for key in ("reason", "stop_reason", "error", "blocked_reason", "detail",
                "message"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value[:500]
    return kind


def is_brake_event(kind: str, payload: Mapping[str, Any] | None = None) -> bool:
    if kind in BRAKE_EVENT_KINDS:
        return True
    if payload:
        if payload.get("brake"):
            return True
        # 非正常完成的终态汇总本身就是一次刹车（取消/超时/预算/错误）。
        if kind == "run_summary" and str(payload.get("status") or "") not in {
                "", "completed"}:
            return True
    return False


def replay_brakes(events: Iterable[Any]) -> tuple[BrakeRecord, ...]:
    """从事件序列重放刹车账本（按 sequence 稳定排序，可重复回放）。"""
    records: list[BrakeRecord] = []
    for event in events:
        sequence, kind, payload = _event_fields(event)
        if not is_brake_event(kind, payload):
            continue
        detail = {str(key): payload.get(key) for key in sorted(payload)
                  if key not in {"trace_id", "parent_run_id", "span_id",
                                 "parent_span_id"}
                  and isinstance(payload.get(key), (str, int, float, bool, type(None)))}
        records.append(BrakeRecord(
            sequence=sequence, kind=kind,
            reason=_reason_from_payload(kind, payload),
            trace_id=str(payload.get("trace_id") or ""),
            span_id=str(payload.get("span_id") or ""),
            parent_span_id=str(payload.get("parent_span_id") or ""),
            detail=detail))
    records.sort(key=lambda item: (item.sequence, item.kind))
    return tuple(records)


class BrakeLedger:
    """增量收集刹车事件，支持随时重放。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: list[Any] = []

    def record(self, event: Any) -> bool:
        sequence, kind, payload = _event_fields(event)
        if not is_brake_event(kind, payload):
            return False
        with self._lock:
            self._events.append(event)
        return True

    def extend(self, events: Iterable[Any]) -> int:
        added = 0
        for event in events:
            if self.record(event):
                added += 1
        return added

    def replay(self) -> tuple[BrakeRecord, ...]:
        with self._lock:
            snapshot = list(self._events)
        return replay_brakes(snapshot)

    def to_dicts(self) -> list[dict[str, Any]]:
        return [record.to_dict() for record in self.replay()]


__all__ = [
    "BRAKE_EVENT_KINDS", "BrakeLedger", "BrakeRecord", "SpanHandle",
    "SpanRecord", "SpanRecorder", "export_spans", "is_brake_event",
    "new_span_id", "normalize_trace_id", "otlp_payload", "replay_brakes",
]