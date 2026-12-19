"""Optional OTLP/HTTP tracer for Langfuse during single-prompt CLI debugging.

The tracer reads standard ``OTEL_EXPORTER_OTLP_*`` variables or Langfuse's
``LANGFUSE_PUBLIC_KEY`` / ``LANGFUSE_SECRET_KEY`` / ``LANGFUSE_HOST`` pair. With
none of them set, no tracer is created and no network request is made.

Spans are buffered for the whole one-shot run and exported once when the run
ends, so tracing never delays model or tool calls and an unreachable collector
cannot interrupt execution. This module depends only on the standard library
plus the repository's existing ``httpx`` dependency.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import unquote
from uuid import uuid4

DEFAULT_ENDPOINT_SUFFIX = "/v1/traces"
DEFAULT_LANGFUSE_HOST = "https://cloud.langfuse.com"
DEFAULT_TRACE_TIMEOUT_SECONDS = 5.0
MAX_INPUT_CHARS = 20_000
MAX_OUTPUT_CHARS = 20_000
MAX_MESSAGE_CHARS = 8_000
MAX_TOOL_CHARS = 8_000
SERVICE_NAME = "oi-harness"
SCOPE_NAME = "oi-harness.langfuse_trace"
OK_TOOL_STATUSES = frozenset({"ok", "success", "completed"})


@dataclass(frozen=True)
class TraceConfig:
    """Resolved OTLP/HTTP target and headers; headers may contain credentials."""

    endpoint: str
    headers: Mapping[str, str]
    timeout: float = DEFAULT_TRACE_TIMEOUT_SECONDS


def _join_traces_endpoint(base: str) -> str:
    cleaned = base.rstrip("/")
    return cleaned if cleaned.endswith(DEFAULT_ENDPOINT_SUFFIX) else cleaned + DEFAULT_ENDPOINT_SUFFIX


def _parse_headers(raw: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    for item in raw.split(","):
        if "=" not in item:
            continue
        key, value = item.split("=", 1)
        key = key.strip()
        if key:
            headers[key] = unquote(value.strip())
    return headers


def trace_config_from_env(environ: Mapping[str, str] | None = None) -> TraceConfig | None:
    """Return trace settings when the environment enables an OTLP target."""
    env = os.environ if environ is None else environ
    if str(env.get("LANGFUSE_TRACING_ENABLED", "")).strip().lower() in {
        "0", "false", "no", "off",
    }:
        return None

    explicit = str(env.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "") or "").strip()
    base = str(env.get("OTEL_EXPORTER_OTLP_ENDPOINT", "") or "").strip()
    endpoint = explicit or (_join_traces_endpoint(base) if base else "")

    headers = _parse_headers(
        str(env.get("OTEL_EXPORTER_OTLP_TRACES_HEADERS", "")
            or env.get("OTEL_EXPORTER_OTLP_HEADERS", "") or ""))
    public_key = str(env.get("LANGFUSE_PUBLIC_KEY", "") or "").strip()
    secret_key = str(env.get("LANGFUSE_SECRET_KEY", "") or "").strip()

    if not endpoint:
        host = str(env.get("LANGFUSE_HOST", "") or env.get("LANGFUSE_BASE_URL", "") or "").strip()
        if not host and public_key and secret_key:
            host = DEFAULT_LANGFUSE_HOST
        if host:
            endpoint = host.rstrip("/") + "/api/public/otel/v1/traces"
    if not endpoint:
        return None

    # Langfuse's OTLP endpoint authenticates with the secret key as a Bearer
    # token and the public key in the langfuse-project-id header.
    if public_key and secret_key and not any(key.lower() == "authorization" for key in headers):
        headers["Authorization"] = f"Bearer {secret_key}"
    if public_key and not any(key.lower() == "langfuse-project-id" for key in headers):
        headers["langfuse-project-id"] = public_key
    if not any(key.lower() == "x-langfuse-ingestion-version" for key in headers):
        headers["x-langfuse-ingestion-version"] = "4"

    timeout = DEFAULT_TRACE_TIMEOUT_SECONDS
    raw_timeout = str(env.get("OI_TRACE_TIMEOUT_SECONDS", "") or "").strip()
    if raw_timeout:
        try:
            timeout = max(0.1, float(raw_timeout))
        except ValueError:
            timeout = DEFAULT_TRACE_TIMEOUT_SECONDS
    return TraceConfig(endpoint=endpoint, headers=headers, timeout=timeout)


def _attr_value(value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, (list, tuple)):
        return {"arrayValue": {"values": [_attr_value(item) for item in value]}}
    return {"stringValue": str(value)}


def _attributes(values: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [{"key": str(key), "value": _attr_value(value)}
            for key, value in values.items() if value is not None]


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _bounded_text(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else _json(value)
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n...[truncated {len(text) - limit} chars]"


def _bounded_messages(messages: Any) -> str:
    if not isinstance(messages, (list, tuple)):
        return _bounded_text(messages, MAX_INPUT_CHARS)
    compact: list[dict[str, Any]] = []
    for item in messages:
        if isinstance(item, Mapping):
            entry = {
                "role": str(item.get("role") or ""),
                "content": _bounded_text(item.get("content") or "", MAX_MESSAGE_CHARS),
            }
            if item.get("name"):
                entry["name"] = str(item.get("name"))
            if item.get("tool_call_id"):
                entry["tool_call_id"] = str(item.get("tool_call_id"))
            compact.append(entry)
        else:
            compact.append({"role": "", "content": _bounded_text(item, MAX_MESSAGE_CHARS)})
    return _bounded_text(compact, MAX_INPUT_CHARS)


class LangfuseTrace:
    """Collect OI runtime events into one trace and export OTLP/HTTP JSON."""

    def __init__(self, config: TraceConfig, *, name: str, session_id: str,
                 prompt: str = "", model: str = "", user_id: str | None = None) -> None:
        self.config = config
        self.name = name
        self.session_id = session_id
        self.model = model
        self.user_id = user_id
        self.trace_id = uuid4().hex
        self.root_span_id = uuid4().hex[:16]
        self.start_ns = time.time_ns()
        self._last_boundary_ns = self.start_ns
        self._prompt = _bounded_text(prompt, MAX_INPUT_CHARS)
        self._root: dict[str, Any] | None = None
        self._children: list[dict[str, Any]] = []
        self._pending_tools: dict[str, dict[str, Any]] = {}
        self._finished = False

    # -- trace-level attributes shared by every span -------------------
    def _common_attrs(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {
            "langfuse.trace.name": self.name,
            "langfuse.session.id": self.session_id,
        }
        if self.user_id:
            attrs["langfuse.user.id"] = self.user_id
        return attrs

    def _add_span(self, *, name: str, span_id: str, parent_id: str | None,
                  start_ns: int, end_ns: int, attrs: Mapping[str, Any],
                  error: str = "") -> dict[str, Any]:
        merged = self._common_attrs()
        merged.update(attrs)
        span: dict[str, Any] = {
            "traceId": self.trace_id,
            "spanId": span_id,
            "name": name,
            "kind": 1,
            "start": max(1, int(start_ns)),
            "end": max(int(start_ns), int(end_ns)),
            "attrs": merged,
            "error": error,
        }
        if parent_id:
            span["parentSpanId"] = parent_id
        self._children.append(span)
        return span

    # -- runtime hooks -------------------------------------------------
    def on_event(self, event: Any) -> None:
        """Consume one ``RuntimeEvent`` without raising into the run loop."""
        kind = str(getattr(event, "kind", "") or "")
        payload = dict(getattr(event, "payload", {}) or {})
        now = time.time_ns()
        if kind == "tool_started":
            call_id = str(payload.get("call_id") or "")
            self._pending_tools[call_id] = {
                "call_id": call_id,
                "name": str(payload.get("name") or "tool"),
                "ordinal": payload.get("ordinal"),
                "arguments": str(payload.get("arguments") or ""),
                "start_ns": now,
                "span_id": uuid4().hex[:16],
            }
        elif kind == "tool_completed":
            self._finish_tool(payload, now)
        elif kind == "runtime_error":
            self._last_boundary_ns = max(self._last_boundary_ns, now)

    def _finish_tool(self, payload: Mapping[str, Any], now: int) -> None:
        call_id = str(payload.get("call_id") or "")
        pending = self._pending_tools.pop(call_id, None) or {
            "call_id": call_id,
            "name": str(payload.get("name") or "tool"),
            "ordinal": payload.get("ordinal"),
            "arguments": "",
            "start_ns": self._last_boundary_ns,
            "span_id": uuid4().hex[:16],
        }
        name = str(payload.get("name") or pending.get("name") or "tool")
        status = str(payload.get("status") or "")
        error = str(payload.get("error") or "")
        failed = bool(error) or status.lower() not in OK_TOOL_STATUSES
        end_ns = max(int(now), int(pending["start_ns"]))
        attrs: dict[str, Any] = {
            "langfuse.observation.type": "tool",
            "langfuse.observation.input": _bounded_text(pending.get("arguments", ""), MAX_TOOL_CHARS),
            "langfuse.observation.output": _bounded_text(payload.get("output_preview") or "", MAX_TOOL_CHARS),
            "langfuse.observation.level": "ERROR" if failed else "DEFAULT",
            "langfuse.observation.metadata.tool.name": name,
            "langfuse.observation.metadata.tool.call_id": call_id,
            "langfuse.observation.metadata.tool.status": status,
            "langfuse.observation.metadata.tool.duration_seconds": payload.get("duration_seconds"),
            "langfuse.observation.metadata.tool.output_chars": payload.get("output_chars"),
            "langfuse.observation.metadata.tool.side_effect_unknown": payload.get("side_effect_unknown"),
        }
        if pending.get("ordinal") is not None:
            attrs["langfuse.observation.metadata.tool.ordinal"] = pending.get("ordinal")
        if payload.get("artifact_uri"):
            attrs["langfuse.observation.metadata.tool.artifact_uri"] = str(payload.get("artifact_uri"))
        if error:
            attrs["langfuse.observation.status_message"] = error[:500]
        self._add_span(
            name=name, span_id=str(pending["span_id"]), parent_id=self.root_span_id,
            start_ns=int(pending["start_ns"]), end_ns=end_ns, attrs=attrs,
            error=error[:500] if failed else "")
        self._last_boundary_ns = end_ns

    def on_response(self, response: Any, request_messages: Any = None) -> None:
        """Record one completed model response as a Langfuse generation span."""
        now = time.time_ns()
        metrics = dict(getattr(response, "metrics", {}) or {})
        tool_calls = []
        for call in getattr(response, "tool_calls", ()) or ():
            tool_calls.append({
                "id": str(getattr(call, "id", "") or ""),
                "name": str(getattr(call, "name", "") or ""),
                "arguments": _bounded_text(getattr(call, "arguments", "") or "", MAX_MESSAGE_CHARS),
            })
        output = {
            "text": _bounded_text(getattr(response, "text", "") or "", MAX_OUTPUT_CHARS),
            "tool_calls": tool_calls,
            "finish_reason": str(getattr(response, "finish_reason", "") or ""),
        }
        model = str(metrics.get("model") or self.model or "")
        usage: dict[str, Any] = {}
        if getattr(response, "input_tokens", None) is not None:
            usage["input"] = getattr(response, "input_tokens")
        if getattr(response, "output_tokens", None) is not None:
            usage["output"] = getattr(response, "output_tokens")
        attrs: dict[str, Any] = {
            "langfuse.observation.type": "generation",
            "langfuse.observation.input": _bounded_messages(request_messages),
            "langfuse.observation.output": _bounded_text(output, MAX_OUTPUT_CHARS),
            "langfuse.observation.model.name": model,
            "langfuse.observation.metadata.finish_reason": output["finish_reason"],
            "langfuse.observation.metadata.request_attempts": getattr(response, "request_attempts", None),
            "langfuse.observation.metadata.incomplete": bool(getattr(response, "incomplete", False)),
        }
        if usage:
            attrs["langfuse.observation.usage_details"] = _json(usage)
        if metrics.get("ttft_seconds") is not None:
            attrs["langfuse.observation.metadata.ttft_seconds"] = metrics.get("ttft_seconds")
        start_ns = max(self.start_ns, min(self._last_boundary_ns, now))
        self._add_span(
            name="oi.model", span_id=uuid4().hex[:16], parent_id=self.root_span_id,
            start_ns=start_ns, end_ns=now, attrs=attrs,
            error="blocked model response" if getattr(response, "blocked", False) else "")
        self._last_boundary_ns = now

    def finish(self, *, status: str, output: str = "", error: str = "",
               metadata: Mapping[str, Any] | None = None) -> None:
        """Close the root span; safe to call once after the run thread exits."""
        if self._finished:
            return
        self._finished = True
        now = time.time_ns()
        failed = status != "completed" or bool(error)
        attrs: dict[str, Any] = {
            "langfuse.observation.type": "agent",
            "langfuse.trace.input": self._prompt,
            "langfuse.trace.output": _bounded_text(output or status, MAX_OUTPUT_CHARS),
            "langfuse.observation.input": self._prompt,
            "langfuse.observation.output": _bounded_text(output or status, MAX_OUTPUT_CHARS),
            "langfuse.trace.metadata.status": status,
            "langfuse.trace.metadata.model": self.model,
            "langfuse.trace.metadata.duration_seconds": round((now - self.start_ns) / 1e9, 3),
            "langfuse.observation.level": "ERROR" if failed else "DEFAULT",
        }
        for key, value in dict(metadata or {}).items():
            if value is not None:
                attrs[f"langfuse.trace.metadata.{key}"] = value
        if error:
            attrs["langfuse.observation.status_message"] = error[:500]
        merged = self._common_attrs()
        merged.update(attrs)
        self._root = {
            "traceId": self.trace_id,
            "spanId": self.root_span_id,
            "name": self.name,
            "kind": 1,
            "start": max(1, int(self.start_ns)),
            "end": max(int(self.start_ns), int(now)),
            "attrs": merged,
            "error": error[:500] if failed else "",
        }

    # -- export --------------------------------------------------------
    def payload(self) -> dict[str, Any]:
        """Build the OTLP/HTTP JSON ``ExportTraceServiceRequest`` body."""
        spans = ([self._root] if self._root is not None else []) + list(self._children)
        encoded = []
        for span in spans:
            item: dict[str, Any] = {
                "traceId": span["traceId"],
                "spanId": span["spanId"],
                "name": span["name"],
                "kind": span["kind"],
                "startTimeUnixNano": str(span["start"]),
                "endTimeUnixNano": str(span["end"]),
                "attributes": _attributes(span["attrs"]),
                "status": ({"code": 2, "message": span["error"] or "error"}
                           if span.get("error") else {"code": 1}),
            }
            if span.get("parentSpanId"):
                item["parentSpanId"] = span["parentSpanId"]
            encoded.append(item)
        return {
            "resourceSpans": [{
                "resource": {"attributes": _attributes({
                    "service.name": SERVICE_NAME,
                    "telemetry.sdk.name": SCOPE_NAME,
                })},
                "scopeSpans": [{
                    "scope": {"name": SCOPE_NAME},
                    "spans": encoded,
                }],
            }],
        }

    def export(self, timeout: float | None = None) -> tuple[bool, str]:
        """POST the buffered spans once; never raise to the interactive caller."""
        try:
            import httpx

            response = httpx.post(
                self.config.endpoint,
                json=self.payload(),
                headers=dict(self.config.headers),
                timeout=self.config.timeout if timeout is None else timeout,
            )
        except Exception as exc:  # pragma: no cover - network failure path
            return False, f"{type(exc).__name__}: {exc}"[:300]
        if response.status_code >= 400:
            return False, f"HTTP {response.status_code}: {response.text[:200]}"
        return True, f"HTTP {response.status_code}"
