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
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Any, Mapping

from oi_core.contracts import RuntimeEvent

if TYPE_CHECKING:
    from adapters.model.anthropic_messages import MessageDeltaCounts

_TOOL_KINDS = {
    "Read": "read", "read_file": "read", "read_files": "read",
    "Write": "write", "Edit": "write", "write_file": "write", "edit_text": "write",
    "Glob": "list", "list_dir": "list",
    "Grep": "search", "find_text": "search", "find_in_files": "search",
    "mcp__bench__run_python": "python", "run_python": "python",
    "bash": "other", "recycle_file": "other", "mcp__bench__recycle_file": "other",
}
_NAMES = set(_TOOL_KINDS)
_STATUSES = {
    "completed", "failed", "runtime_error", "protocol_error", "cancelled",
    "rejected", "timeout", "interrupted", "success", "error", "blocked",
    "allowed", "allowed_warning", "rate_limited", "end_turn", "tool_use", "max_tokens",
    "error_during_execution", "error_max_turns", "error_max_budget_usd", "stop_sequence",
}
_HOOKS = ("PreToolUse", "PostToolUse", "PostToolUseFailure", "PreCompact", "Stop")
_HEADER_PHASES = ("attempt_prepare_seconds", "attempt_send_seconds", "attempt_wait_headers_seconds")
_SDK_CLIENTS = ("cc", "cherry")
_DELIVERY = ("dispatch-started", "accepted", "queued", "placed")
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


def _delivery(counts: Any, first_delta_ms: int | None) -> dict[str, Any]:
    """Never turn absent summaries from older SDK bridges into zero counts."""
    if not isinstance(counts, Mapping):
        return {}
    checked = {}
    for kind in ("text", "tool"):
        chunks, chars = counts.get(kind + "_chunks"), counts.get(kind + "_chars")
        if (type(chunks) is not int or type(chars) is not int or not 0 <= chunks <= chars < 2**53
                or bool(chars) != bool(chunks) or (chunks and first_delta_ms is None)):
            return {}
        checked[kind + "_chunks"] = chunks
        checked[kind + "_chars"] = chars
    return {"delta_counts": checked}


def _stream_metrics(metrics: Mapping[str, Any]) -> dict[str, Any]:
    """Publish only complete intervals. Rounded millisecond components can differ by one."""
    if metrics.get("stream") is not True:
        return {}
    if metrics.get("stream_complete") is False:
        return {"stream_complete": False}
    if metrics.get("stream_complete") is not True:
        return {}
    elapsed = _number(metrics.get("elapsed_seconds"))
    start = _number(metrics.get("stream_start_ms"))
    duration = _number(metrics.get("stream_ms"))
    if (elapsed is None or type(start) is not int or type(duration) is not int
            or start + duration > round(elapsed * 1000) + 1):
        return {}
    fields = dict(stream_complete=True, stream_start_ms=start, stream_ms=duration)
    if "first_delta_ms" in metrics:
        first = _number(metrics["first_delta_ms"])
        if type(first) is not int or first > duration:
            return {}
        fields["first_delta_ms"] = first
    fields.update(_delivery(metrics.get("delta_counts"), fields.get("first_delta_ms")))
    return fields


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
    deltas: MessageDeltaCounts | None = None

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
        if client not in ("oi", *_SDK_CLIENTS) or not re.fullmatch("[0-9a-f]{64}", start_sha256):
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
        if event.kind == "model_started":
            tool_result_chars = _number(data.get("tool_result_chars"))
            if type(tool_result_chars) is int:
                extra["tool_result_chars"] = tool_result_chars
        metrics = data.get("metrics")
        if event.kind == "model_completed" and isinstance(metrics, Mapping):
            extra.update(_stream_metrics(metrics))
            seconds = _number(metrics.get("attempt_headers_seconds"))
            if seconds is not None:
                extra["attempt_headers_seconds"] = seconds
                phases = [_number(metrics.get(key)) for key in _HEADER_PHASES]
                # Each interval and the total are independently rounded to microseconds.
                if None not in phases and abs(sum(phases) - seconds) <= 2.1e-6:
                    extra.update(zip(_HEADER_PHASES, phases))
            size = _number(metrics.get("attempt_request_bytes"))
            if type(size) is int:
                extra["attempt_request_bytes"] = size
            hits, total = _number(metrics.get("cache_read_tokens")), extra.get("input_tokens")
            if type(hits) is int and type(total) is int and hits <= total:
                extra["cache_read_tokens"] = hits
        if event.kind.startswith("tool_"):
            extra.update(tool=_enum(data.get("name"), _NAMES), call=_tag(data.get("call_id")))
            if event.kind == "tool_completed" and data.get("side_effect_unknown") is False:
                from .tools import fixture_failure_reason

                extra["failure_reason"] = fixture_failure_reason(
                    extra["tool"], _enum(data.get("status")), data.get("error"))
        for name in ("compacted", "micro_compacted", "side_effect_unknown", "usage_complete", "retry_planned"):
            if type(data.get(name)) is bool:
                extra[name] = data[name]
        if "status" in data:
            extra["status"] = _enum(data["status"])
        self._emit(event.kind, source_seq=_number(event.sequence), run=_tag(event.run_id),
                   turn_id=_tag(event.turn_id), **extra)

    async def hook(self, data: Mapping[str, Any], tool_use_id: str | None, context: Any) -> dict:
        """Observe lifecycle boundaries only. Never authorize or change a call."""
        self._hook(data, tool_use_id)
        return {}

    def _hook(self, data: Mapping[str, Any], tool_use_id: str | None) -> None:
        name = data.get("hook_event_name")
        if self._client in _SDK_CLIENTS and isinstance(name, str) and name in _HOOKS:
            self._emit("hook", event=name, call=_tag(tool_use_id or data.get("tool_use_id")),
                       tool=_enum(data.get("tool_name"), _NAMES) if "tool_name" in data else None)

    def sdk_hooks(self) -> dict:
        from claude_agent_sdk import HookMatcher

        return {name: [HookMatcher(hooks=[self.hook])] for name in _HOOKS}

    def _close_stream(self, parent: str | None, boundary: str, now: float,
                      end: Mapping[str, Any] | None = None) -> None:
        stream = self._streams.pop(parent, None)
        if stream is not None:
            complete = boundary == "stop" and stream.stop is not None
            delivery = {}
            if complete and end is not None:
                if stream.deltas is not None:
                    delivery = _delivery(stream.deltas.snapshot(), stream.first_delta_ms)
                else:
                    delivery = _delivery(end.get("delta_counts"), stream.first_delta_ms)
                    observed = end.get("sdk_observer_ms")
                    if type(observed) is int and 0 <= observed < 2**53:
                        delivery["sdk_observer_ms"] = observed
                        first_output = end.get("sdk_first_output_ms")
                        if type(first_output) is int and 0 <= first_output <= observed:
                            delivery["sdk_first_output_ms"] = first_output
                    # 两个毫秒字段的计时起点不同，因此分别校验。
                    stream_start_ms = end.get("stream_start_ms")
                    if type(stream_start_ms) is int and 0 <= stream_start_ms < 2**53:
                        delivery["stream_start_ms"] = stream_start_ms
            self._emit("sdk_stream", message=stream.message, parent=parent, boundary=boundary,
                       complete=complete,
                       stop=stream.stop, stream_ms=round((now - stream.started) * 1000),
                       first_kind=stream.first_kind, first_delta_ms=stream.first_delta_ms,
                       **stream.usage, **delivery)

    def _flush_streams(self, boundary: str) -> None:
        now = time.monotonic()
        for parent in tuple(self._streams):
            self._close_stream(parent, boundary, now)

    def _stream_event(self, event: Any, parent_id: Any, *,
                      deltas: MessageDeltaCounts | None = None) -> None:
        if not isinstance(event, Mapping):
            return
        now = time.monotonic()  # Timestamp receipt before the synchronous first-delta write.
        kind = event.get("type")
        if kind == "content_block_delta" and not self._first_delta:
            self._first_delta = True
            self._emit("first_delta")
        parent = _tag(parent_id)
        if kind == "message_start":
            self._close_stream(parent, "replaced", now)
            msg = event.get("message")
            if isinstance(msg, Mapping):
                stream = _MessageStream(now, _tag(msg.get("id")), deltas=deltas)
                stream.update_usage(msg.get("usage"), initial=True)
                self._streams[parent] = stream
            return
        stream = self._streams.get(parent)
        if stream is None:
            return
        delta = event.get("delta")
        if kind == "content_block_delta":
            if stream.deltas is not None:
                stream.deltas.add(delta)
            if stream.first_delta_ms is None:
                stream.first_delta_ms = round((now - stream.started) * 1000)
                stream.first_kind = _enum(delta.get("type") if isinstance(delta, Mapping) else None,
                                          _DELTA_KINDS)
        elif kind == "message_delta":
            stream.update_usage(event.get("usage"))
            stop = delta.get("stop_reason") if isinstance(delta, Mapping) else None
            if isinstance(stop, str) and stop.strip():
                stream.stop = _enum(stop)
        elif kind == "message_stop":
            self._close_stream(parent, "stop", now, event)

    def on_sdk_record(self, record: Mapping[str, Any]) -> None:
        """Ingest a flattened live SDK event or a reconciled result from a runtime host."""
        if self._client not in _SDK_CLIENTS:
            return
        kind = record.get("type")
        if kind == "stream_event":
            self._stream_event(record.get("event"), record.get("parent_tool_use_id"))
        elif kind == "hook":
            self._hook(record, None)
        elif kind == "system" and record.get("subtype") in ("init", "compact_boundary"):
            self._emit(record["subtype"], session=_tag(record.get("session_id")))
        elif kind == "rate_limit_event":
            self._emit("rate_limit", status=_enum(record.get("status")))
        elif kind == "tool_use":
            self._emit("tool_started", call=_tag(record.get("id")), tool=_enum(record.get("name"), _NAMES))
        elif kind == "tool_result":
            self._emit("tool_completed", call=_tag(record.get("tool_use_id")),
                       status="failed" if record.get("is_error") else "completed")
        elif kind == "result":
            self._result(record, reconciled=True)

    def _result(self, record: Mapping[str, Any], *, reconciled: bool) -> None:
        self._flush_streams("result")
        data = record.get("usage")
        usage = _metrics(data) if isinstance(data, Mapping) else {}
        completed = (record.get("is_error") is False and record.get("subtype") == "success"
                     and record.get("api_error_status") is None)
        metadata = {}
        if reconciled:
            input_id = _tag(record.get("inputId"))
            outcome = _enum(record.get("outcome"), {"completed", "failed", "unknown", "aborted", "unanswered"})
            metadata.update(input_id=input_id, outcome=outcome)
            completed = (completed and input_id is not None and _tag(record.get("session_id")) is not None
                         and outcome == "completed"
                         and record.get("stop_reason") in ("end_turn", None)
                         and record.get("terminal_reason") in ("completed", None)
                         and (record.get("stop_reason") == "end_turn"
                              or record.get("terminal_reason") == "completed"))
            if self._client == "cherry":
                raw = record.get("facts")
                facts = [f for f in _DELIVERY if isinstance(raw, list) and f in raw]
                metadata["facts"] = facts
                completed = completed and "placed" in facts
        self._emit("result", session=_tag(record.get("session_id")),
                   status="completed" if completed else "failed", **metadata,
                   subtype=_enum(record.get("subtype")), stop=_enum(record.get("stop_reason")),
                   turns=_number(record.get("num_turns")), duration_ms=_number(record.get("duration_ms")),
                   api_ms=_number(record.get("duration_api_ms")), denials=_number(record.get("denials")),
                   api_status=_number(record.get("api_error_status")),
                   **{k: v for k, v in usage.items() if k.endswith("_tokens")})

    def on_message(self, message: Any) -> None:
        from claude_agent_sdk import (
            AssistantMessage, RateLimitEvent, ResultMessage, StreamEvent, SystemMessage,
            ToolResultBlock, ToolUseBlock, UserMessage,
        )

        if self._client != "cc":
            return
        if isinstance(message, StreamEvent):
            counts = None
            if isinstance(message.event, Mapping) and message.event.get("type") == "message_start":
                from adapters.model.anthropic_messages import MessageDeltaCounts
                counts = MessageDeltaCounts()
            self._stream_event(message.event, message.parent_tool_use_id, deltas=counts)
        elif isinstance(message, SystemMessage) and message.subtype in ("init", "compact_boundary"):
            self.on_sdk_record(dict(type="system", subtype=message.subtype, session_id=message.data.get("session_id")))
        elif isinstance(message, RateLimitEvent):
            self.on_sdk_record(dict(type="rate_limit_event", status=message.rate_limit_info.status))
        elif isinstance(message, (AssistantMessage, UserMessage)):
            if not isinstance(message.content, list):
                return
            for block in message.content:
                if isinstance(block, ToolUseBlock):
                    self.on_sdk_record(dict(type="tool_use", id=block.id, name=block.name))
                elif isinstance(block, ToolResultBlock):
                    self.on_sdk_record(dict(type="tool_result", tool_use_id=block.tool_use_id, is_error=block.is_error))
        elif isinstance(message, ResultMessage):
            self._result(dict(session_id=message.session_id, is_error=message.is_error,
                              subtype=message.subtype, stop_reason=message.stop_reason,
                              num_turns=message.num_turns, duration_ms=message.duration_ms,
                              duration_api_ms=message.duration_api_ms, usage=message.usage,
                              denials=len(message.permission_denials or []),
                              api_error_status=getattr(message, "api_error_status", None)), reconciled=False)


@dataclass(frozen=True)
class ToolGroup:
    """Number of complete responses requesting exactly this set of tool kinds."""
    kinds: tuple[str, ...]
    messages: int


@dataclass(frozen=True)
class MessageCounts:
    """Comparable root message boundaries, independent of backend turn accounting."""
    total: int
    with_tools: int
    multiple_tools: int
    reported_turns: int | None
    tool_groups: tuple[ToolGroup, ...] | None = None


class _MessageTally:
    """Match OI requests after a model response, SDK requests before message_stop."""

    def __init__(self) -> None:
        self.valid = True
        self.seen: set[str] = set()
        self.current: str | None = None
        self.pending = self.with_tools = self.multiple = 0
        self.ended = self.finished = False
        self.reported: int | None = None
        self.kinds: set[str] = set()
        self.groups: Counter[tuple[str, ...]] | None = Counter()

    def _record_group(self) -> None:
        # Six fixed categories bound the histogram to 63 nonempty combinations.
        if self.groups is not None:
            self.groups[tuple(sorted(self.kinds))] += 1
        self.kinds.clear()

    def observe(self, row: dict, calls: int) -> None:
        if not self.valid:
            return
        kind, sdk = row.get("kind"), row["client"] in _SDK_CLIENTS
        identity = row.get("message" if sdk else "turn_id")
        if kind == "model_started":
            self.valid = not (sdk or self.current or self.pending or self.ended) and bool(identity)
            self.current = identity
        elif kind == "tool_started":
            name = row.get("tool")
            if isinstance(name, str) and name in _TOOL_KINDS:
                self.kinds.add(_TOOL_KINDS[name])
            else:
                self.groups = None
            if sdk:
                self.valid = not self.ended
                self.pending += 1
            else:
                self.valid = self.pending > 0 and identity == self.current
                self.pending -= 1
                if not self.pending:
                    self._record_group()
                    self.current = None
        elif kind in ("sdk_stream", "model_completed"):
            if (self.ended or sdk != (kind == "sdk_stream") or not isinstance(identity, str)
                    or not identity or identity in self.seen):
                self.valid = False
                return
            if sdk:
                n = self.pending
                self.pending = 0
                if n:
                    self._record_group()
                self.valid = (row.get("parent") is None and row.get("complete") is True
                              and row.get("boundary") == "stop"
                              and row.get("stop") == ("tool_use" if n else "end_turn"))
            else:
                n = row.get("tool_calls")
                if (identity != self.current or self.pending or row.get("stream_complete") is not True
                        or type(n) is not int or n < 0):
                    self.valid = False
                    return
                self.pending = n
                if not n:
                    self.current = None
            self.seen.add(identity)
            self.with_tools += int(n > 0)
            self.multiple += int(n > 1)
            self.ended = n == 0
        elif kind in ("result", "run_summary"):
            self.valid = (sdk == (kind == "result") and self.ended and not self.finished
                          and row.get("status") == "completed")
            if sdk:
                self.valid = self.valid and row.get("stop") == "end_turn"
            else:
                self.valid &= (type(row.get("model_calls")) is int and row["model_calls"] == len(self.seen)
                               and type(row.get("tool_calls")) is int and row["tool_calls"] == calls)
            turns = row.get("turns")
            if type(turns) is int and 0 <= turns < 2**53:
                self.reported = turns
            self.finished = True
        elif kind == "run_finished":
            self.valid = not sdk and self.finished and row.get("status") == "completed"
        elif kind == "model_batch_rejected":
            self.valid = False

    def counts(self) -> MessageCounts | None:
        if not self.valid or not self.finished or self.pending or self.current:
            return None
        groups = None if self.groups is None else tuple(
            ToolGroup(kinds, count) for kinds, count in sorted(self.groups.items())
        )
        return MessageCounts(len(self.seen), self.with_tools, self.multiple, self.reported, groups)


@dataclass(frozen=True)
class ToolOutcomes:
    """Observed result records, independent of execution and call-ID pairing."""
    completed: int = 0
    failed: int = 0
    rejected: int = 0
    cancelled: int = 0
    other: int = 0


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
    post_failure_hooks: int | None = None
    hook_confirmed_results: int | None = None
    hook_outcome_conflicts: int | None = None
    messages: MessageCounts | None = None
    outcomes: ToolOutcomes | None = None
    sdk_tool_receipt_sha: str | None = None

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
        self.failure_hooks = Counter()
        self.sdk_outcomes: dict[str | int, bool] = {}
        self.sdk_receipt_valid = True
        self.sdk_tool_names: dict[str | int, str] = {}
        self.sdk_request_sequences: dict[str | int, int] = {}
        self.sdk_result_states: dict[str | int, int] = {}
        self.outcomes = Counter()

    def observe(self, record: dict) -> None:
        kind = record.get("kind")
        call = record.get("call")
        # Missing identities must never match one another.
        key = call or record["seq"]
        if kind == "tool_started":
            self.requests[key] += 1
            if record.get("client") in _SDK_CLIENTS:
                name = record.get("tool")
                seq = record.get("seq")
                if (self.requests[key] != 1 or not isinstance(call, str)
                        or not re.fullmatch("[0-9a-f]{64}", call)
                        or not isinstance(name, str) or name not in _NAMES
                        or type(seq) is not int or seq < 1):
                    self.sdk_receipt_valid = False
                else:
                    self.sdk_tool_names[key] = _hash(name.encode("utf-8", "replace"))
                    self.sdk_request_sequences[key] = seq
        elif kind == "tool_completed":
            self.results[key] += 1
            status = record.get("status")
            category = status if status in ("completed", "failed", "rejected", "cancelled") else "other"
            self.outcomes[category] += 1
            if record.get("client") in _SDK_CLIENTS:
                seq = record.get("seq")
                request_seq = self.sdk_request_sequences.get(key)
                if (self.results[key] != 1 or not isinstance(call, str)
                        or not re.fullmatch("[0-9a-f]{64}", call)
                        or self.requests[key] != 1 or request_seq is None
                        or type(seq) is not int or seq <= request_seq
                        or status not in ("completed", "failed")):
                    self.sdk_receipt_valid = False
                elif key not in self.sdk_result_states:
                    self.sdk_result_states[key] = int(status == "failed")
                if status in ("completed", "failed"):
                    self.sdk_outcomes[key] = status == "failed"
        elif kind == "hook":
            if record.get("event") == "PreToolUse":
                self.pre[key] += 1
            elif record.get("event") in ("PostToolUse", "PostToolUseFailure"):
                self.post[key] += 1
                if record["event"] == "PostToolUseFailure":
                    self.failure_hooks[key] += 1

    def _hook_outcomes(self) -> tuple[int, int]:
        """A missing hook is inconclusive. Count conflicting results once per unambiguous call."""
        confirmed = conflicts = 0
        for key, failed in self.sdk_outcomes.items():
            if self.requests[key] != 1 or self.results[key] != 1:
                continue
            failures = self.failure_hooks[key]
            successes = self.post[key] - failures
            if (failed and successes) or (not failed and failures):
                conflicts += 1
            elif self.pre[key] == self.post[key] == 1:
                confirmed += 1
        return confirmed, conflicts

    def summary(self, sdk: bool) -> ToolAudit:
        matched_pre = self.pre & self.requests
        confirmed, conflicts = self._hook_outcomes() if sdk else (None, None)
        outcomes = ToolOutcomes(**self.outcomes)
        receipt_sha = self._sdk_tool_receipt_sha() if sdk else None
        return ToolAudit(
            self.requests.total(), self.results.total(), outcomes.failed + outcomes.rejected,
            (self.requests - self.results).total(), (self.results - self.requests).total(),
            self.requests.total() - len(self.requests),
            self.pre.total() if sdk else None, self.post.total() if sdk else None,
            (self.requests - self.pre).total() if sdk else None,
            (self.pre - self.post).total() if sdk else None,
            ((self.pre - self.requests).total() + (self.post - matched_pre).total()) if sdk else None,
            post_failure_hooks=self.failure_hooks.total() if sdk else None,
            hook_confirmed_results=confirmed, hook_outcome_conflicts=conflicts,
            outcomes=outcomes, sdk_tool_receipt_sha=receipt_sha,
        )

    def _sdk_tool_receipt_sha(self) -> str | None:
        if (not self.sdk_receipt_valid or self.requests.total() != self.results.total()
                or any(count != 1 for count in self.requests.values())
                or any(count != 1 for count in self.results.values())
                or set(self.sdk_tool_names) != set(self.requests)
                or set(self.sdk_result_states) != set(self.requests)):
            return None
        digest = hashlib.sha256()
        for call_sha in sorted(self.requests):
            if not isinstance(call_sha, str) or not re.fullmatch("[0-9a-f]{64}", call_sha):
                return None
            digest.update(f"{call_sha}:{self.sdk_tool_names[call_sha]}:{self.sdk_result_states[call_sha]}\n".encode("ascii"))
        return digest.hexdigest()


def audit_trace(path: Path, start_sha256: str, receipt: Receipt, *,
                expected_client: str | None = None, expected_input: str | None = None) -> ToolAudit | None:
    """Return tool coverage for an intact log. Missing hooks do not prove non-execution."""
    if receipt.dropped or not receipt.terminal or not re.fullmatch("[0-9a-f]{64}", start_sha256):
        return None
    tools = _ToolLedger()
    messages = _MessageTally()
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
                if (current not in ("oi", *_SDK_CLIENTS) or (client and current != client)
                        or (expected_client is not None and current != expected_client)):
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
                messages.observe(record, len(tools.requests))
                terminal = record.get("kind") == ("run_finished" if client == "oi" else "result")
                if terminal and expected_input is not None and record.get("input_id") != expected_input:
                    return None
                if (terminal and (client == "cherry" or "outcome" in record)
                        and not (key and record.get("input_id"))):
                    return None
                previous = _hash(line)
    except (OSError, TypeError, ValueError, RecursionError):
        return None
    if not (terminal and identity and count == receipt.records and previous == receipt.sha256):
        return None
    audit = tools.summary(client in _SDK_CLIENTS)
    return replace(audit, messages=messages.counts()) if audit.paired else audit


def verify_trace(path: Path, start_sha256: str, receipt: Receipt) -> bool:
    """Integrity is independent of whether all started calls eventually returned."""
    return audit_trace(path, start_sha256, receipt) is not None
