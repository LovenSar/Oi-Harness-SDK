"""Local, append-only *metadata* for paired programming evaluations.

A receipt held separately from the log detects changes, including truncation.
It is not a signature. The caller owns the private, single-writer directory.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock
from typing import Any, Mapping

from oi_core.contracts import RuntimeEvent

_NAMES = {
    "Read", "Write", "Edit", "Glob", "Grep", "mcp__bench__run_python",
    "read_file", "read_files", "write_file", "list_dir", "find_text", "edit_text", "run_python", "bash",
}
_STATUSES = {
    "completed", "failed", "runtime_error", "protocol_error", "cancelled",
    "rejected", "timeout", "interrupted", "success", "error", "blocked",
    "allowed", "allowed_warning", "rate_limited", "end_turn", "tool_use", "max_tokens",
    "error_during_execution", "error_max_turns", "error_max_budget_usd", "stop_sequence",
}
_HOOKS = ("PreToolUse", "PostToolUse", "PostToolUseFailure", "PreCompact", "Stop")
_RUNTIME = {
    "run_started", "model_started", "model_completed", "tool_started", "tool_completed",
    "checkpoint_saved", "run_summary", "run_finished", "model_batch_rejected",
}
_NUMERIC = (
    "turn", "turns", "ttft_seconds", "duration_seconds", "request_attempts", "input_tokens",
    "output_tokens", "cache_read_tokens", "tool_calls", "model_calls", "model_seconds",
    "tool_seconds", "compactions", "context_window_tokens", "estimated_request_tokens",
    "output_chars", "cache_read_input_tokens", "cache_creation_input_tokens", "batch_size", "batch_limit",
)


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _tag(value: Any) -> str | None:
    return _hash(value.encode("utf-8", "replace")) if isinstance(value, str) and value else None


def _enum(value: Any, choices: set[str] = _STATUSES) -> str:
    return value if isinstance(value, str) and value in choices else "other"


def _number(value: Any) -> float | int | None:
    if type(value) is int and 0 <= value < 2**63:
        return value
    if type(value) is float and math.isfinite(value) and 0 <= value < 2**63:
        return value
    return None


def _metrics(source: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k in _NUMERIC if (v := _number(source.get(k))) is not None}


@dataclass(frozen=True)
class Receipt:
    records: int
    sha256: str
    terminal: bool
    dropped: int


_STREAM_TOKENS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
                  "output_tokens")
_DELTA_KINDS = {"text_delta", "thinking_delta", "input_json_delta", "signature_delta"}


@dataclass
class _MessageStream:
    """Only SDK arrival times and counters, never text or partial tool inputs."""

    started: float
    message: str | None
    usage: dict[str, int] = field(default_factory=dict)
    stop: str | None = None
    first_kind: str | None = None
    first_delta_ms: int | None = None

    def update_usage(self, values: Any, *, initial: bool = False) -> None:
        if not isinstance(values, Mapping):
            return
        for key in _STREAM_TOKENS:
            count = values.get(key)
            if initial and key == "output_tokens":
                continue  # message_start may contain a provisional count.
            if type(count) is int and 0 <= count < 2**63:
                self.usage[key] = count  # message_delta reports cumulative usage.


class Evidence:
    """Observe one run. SDK imports are lazy so the Oi adapter stays standalone."""

    def __init__(self, path: Path, client: str, start_sha256: str):
        if client not in {"oi", "cc"} or not re.fullmatch("[0-9a-f]{64}", start_sha256):
            raise ValueError("Invalid trace identity")
        self._client = client
        self._lock = RLock()
        self._seq = self._dropped = 0
        self._terminal = self._first_delta = False
        self._streams: dict[str | None, _MessageStream] = {}
        self._previous = start_sha256
        self._start = time.monotonic()
        self._file = Path(path).open("xb")

    def _emit(self, kind: str, **fields: Any) -> None:
        with self._lock:
            if self._file.closed:
                raise ValueError("Trace already sealed")
            record = dict(client=self._client, seq=self._seq + 1, prev=self._previous,
                          elapsed_ms=round((time.monotonic() - self._start) * 1000),
                          kind=kind, **{k: v for k, v in fields.items() if v is not None})
            line = (json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False)
                    + "\n").encode("utf8")
            try:
                self._file.write(line)
                self._file.flush()
            except OSError:
                self._dropped += 1
                return
            self._seq += 1
            self._previous = _hash(line)
            if kind in ("run_finished", "result"):
                self._terminal = True

    def finish(self) -> Receipt:
        with self._lock:
            self._flush_streams("finish")
            self._file.close()
            return Receipt(self._seq, self._previous, self._terminal, self._dropped)

    def on_event(self, event: RuntimeEvent) -> None:
        if self._client != "oi" or event.kind not in _RUNTIME:
            return
        data = event.payload
        extra = _metrics(data)
        if event.kind.startswith("tool_"):
            extra.update(tool=_enum(data.get("name"), _NAMES), call=_tag(data.get("call_id")))
        for name in ("compacted", "micro_compacted", "side_effect_unknown", "usage_complete", "retry_planned"):
            if type(data.get(name)) is bool:
                extra[name] = data[name]
        if "status" in data:
            extra["status"] = _enum(data["status"])
        self._emit(event.kind, source_seq=_number(event.sequence), run=_tag(event.run_id),
                   turn_id=_tag(event.turn_id), **extra)

    async def hook(self, data: Mapping[str, Any], tool_use_id: str | None, context: Any) -> dict:
        """Observe lifecycle boundaries only. Never authorize or change a call."""
        name = data.get("hook_event_name")
        if self._client == "cc" and isinstance(name, str) and name in _HOOKS:
            self._emit("hook", event=name, call=_tag(tool_use_id or data.get("tool_use_id")),
                       tool=_enum(data.get("tool_name"), _NAMES) if "tool_name" in data else None)
        return {}

    def sdk_hooks(self) -> dict:
        from claude_agent_sdk import HookMatcher

        return {name: [HookMatcher(hooks=[self.hook])] for name in _HOOKS}

    def _close_stream(self, parent: str | None, boundary: str, now: float) -> None:
        stream = self._streams.pop(parent, None)
        if stream is not None:
            self._emit("sdk_stream", message=stream.message, parent=parent, boundary=boundary,
                       complete=boundary == "stop" and stream.stop is not None,
                       stop=stream.stop, stream_ms=round((now - stream.started) * 1000),
                       first_kind=stream.first_kind, first_delta_ms=stream.first_delta_ms,
                       **stream.usage)

    def _flush_streams(self, boundary: str) -> None:
        now = time.monotonic()
        for parent in tuple(self._streams):
            self._close_stream(parent, boundary, now)

    def _stream_event(self, event: Any, parent_id: Any) -> None:
        if not isinstance(event, Mapping):
            return
        kind = event.get("type")
        if kind == "content_block_delta" and not self._first_delta:
            self._first_delta = True
            self._emit("first_delta")
        parent = _tag(parent_id)
        now = time.monotonic()
        if kind == "message_start":
            self._close_stream(parent, "replaced", now)
            msg = event.get("message")
            if isinstance(msg, Mapping):
                stream = _MessageStream(now, _tag(msg.get("id")))
                stream.update_usage(msg.get("usage"), initial=True)
                self._streams[parent] = stream
            return
        stream = self._streams.get(parent)
        if stream is None:
            return
        delta = event.get("delta")
        if kind == "content_block_delta" and stream.first_delta_ms is None:
            stream.first_delta_ms = round((now - stream.started) * 1000)
            stream.first_kind = _enum(delta.get("type") if isinstance(delta, Mapping) else None,
                                      _DELTA_KINDS)
        elif kind == "message_delta":
            stream.update_usage(event.get("usage"))
            stop = delta.get("stop_reason") if isinstance(delta, Mapping) else None
            if isinstance(stop, str) and stop.strip():
                stream.stop = _enum(stop)
        elif kind == "message_stop":
            self._close_stream(parent, "stop", now)

    def on_message(self, message: Any) -> None:
        from claude_agent_sdk import (
            AssistantMessage, RateLimitEvent, ResultMessage, StreamEvent, SystemMessage,
            ToolResultBlock, ToolUseBlock, UserMessage,
        )

        if self._client != "cc":
            return
        if isinstance(message, StreamEvent):
            self._stream_event(message.event, message.parent_tool_use_id)
        elif isinstance(message, SystemMessage) and message.subtype in ("init", "compact_boundary"):
            self._emit(message.subtype, session=_tag(message.data.get("session_id")))
        elif isinstance(message, RateLimitEvent):
            self._emit("rate_limit", status=_enum(message.rate_limit_info.status))
        elif isinstance(message, (AssistantMessage, UserMessage)):
            if not isinstance(message.content, list):
                return
            for block in message.content:
                if isinstance(block, ToolUseBlock):
                    self._emit("tool_started", call=_tag(block.id), tool=_enum(block.name, _NAMES))
                elif isinstance(block, ToolResultBlock):
                    self._emit("tool_completed", call=_tag(block.tool_use_id),
                               status="failed" if block.is_error else "completed")
        elif isinstance(message, ResultMessage):
            self._flush_streams("result")
            usage = {k: v for k, v in _metrics(message.usage or {}).items() if k.endswith("_tokens")}
            self._emit("result", session=_tag(message.session_id),
                       status="completed" if message.is_error is False and message.subtype == "success"
                       else "failed",
                       subtype=_enum(message.subtype), stop=_enum(message.stop_reason),
                       turns=_number(message.num_turns), duration_ms=_number(message.duration_ms),
                       api_ms=_number(message.duration_api_ms), denials=len(message.permission_denials or []),
                       api_status=_number(getattr(message, "api_error_status", None)),
                       **usage)


@dataclass(frozen=True)
class ToolAudit:
    requests: int
    results: int
    failures: int
    missing_results: int
    unexpected_results: int
    duplicate_requests: int
    pre_hooks: int | None
    post_hooks: int | None
    requests_without_pre_hook: int | None
    pre_without_post_hook: int | None
    unexpected_hooks: int | None

    @property
    def paired(self) -> bool:
        return not (self.missing_results or self.unexpected_results or self.duplicate_requests)


class _ToolLedger:
    """Join by opaque call identity. SDK messages and hooks need not arrive together."""

    def __init__(self) -> None:
        self.requests = Counter()
        self.results = Counter()
        self.pre = Counter()
        self.post = Counter()
        self.failures = 0

    def observe(self, record: dict) -> None:
        kind = record.get("kind")
        call = record.get("call")
        # Missing identities must never match one another.
        key = call or record["seq"]
        if kind == "tool_started":
            self.requests[key] += 1
        elif kind == "tool_completed":
            self.results[key] += 1
            self.failures += int(record.get("status") in ("failed", "rejected"))
        elif kind == "hook":
            if record.get("event") == "PreToolUse":
                self.pre[key] += 1
            elif record.get("event") in ("PostToolUse", "PostToolUseFailure"):
                self.post[key] += 1

    def summary(self, sdk: bool) -> ToolAudit:
        matched_pre = self.pre & self.requests
        return ToolAudit(
            self.requests.total(), self.results.total(), self.failures,
            (self.requests - self.results).total(), (self.results - self.requests).total(),
            self.requests.total() - len(self.requests),
            self.pre.total() if sdk else None, self.post.total() if sdk else None,
            (self.requests - self.pre).total() if sdk else None,
            (self.pre - self.post).total() if sdk else None,
            ((self.pre - self.requests).total() + (self.post - matched_pre).total()) if sdk else None,
        )


def audit_trace(path: Path, start_sha256: str, receipt: Receipt) -> ToolAudit | None:
    """Return tool coverage for an intact log. Missing hooks do not prove non-execution."""
    if receipt.dropped or not receipt.terminal or not re.fullmatch("[0-9a-f]{64}", start_sha256):
        return None
    tools = _ToolLedger()
    previous, count, terminal = start_sha256, 0, False
    client, identity, source_seq = None, None, -1
    try:
        with Path(path).open("rb") as stream:
            for line in stream:
                count += 1
                record = json.loads(line)
                if (terminal or not isinstance(record, dict) or record.get("seq") != count
                        or record.get("prev") != previous):
                    return None
                current = record.get("client")
                if current not in ("oi", "cc") or (client and current != client):
                    return None
                client = current
                key = record.get("run" if client == "oi" else "session")
                if key is not None:
                    if identity and key != identity:
                        return None
                    identity = key
                if client == "oi":
                    seq = record.get("source_seq")
                    if not key or type(seq) is not int or seq <= source_seq:
                        return None
                    source_seq = seq
                tools.observe(record)
                terminal = record.get("kind") == ("run_finished" if client == "oi" else "result")
                previous = _hash(line)
    except (OSError, TypeError, ValueError, RecursionError):
        return None
    if not (terminal and identity and count == receipt.records and previous == receipt.sha256):
        return None
    return tools.summary(client == "cc")


def verify_trace(path: Path, start_sha256: str, receipt: Receipt) -> bool:
    """Integrity is independent of whether all started calls eventually returned."""
    return audit_trace(path, start_sha256, receipt) is not None
