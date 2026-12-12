"""Provider-neutral, bounded diagnostics for one runtime execution."""
from __future__ import annotations

from contextlib import contextmanager
import math
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from ..errors import ModelErrorKind


_EVENT_FIELDS = {
    "runtime_config": frozenset({
        "max_turns", "max_request_attempts", "max_model_tokens",
        "context_window_tokens", "compact_budget_tokens", "max_parallel_tools",
        "max_output_continuations",
    }),
    "phase_timing": frozenset({
        "phase", "duration_seconds", "turn", "call_count", "compacted",
    }),
    "control_decision": frozenset({"event", "action", "status", "facts"}),
    "budget_snapshot": frozenset({
        "phase", "max_attempts", "attempts_used", "attempts_remaining",
        "max_tokens", "tokens_used", "tokens_reserved", "tokens_remaining",
        "attempt_number", "token_reservation", "settled_tokens",
        "input_tokens", "output_tokens", "reason",
    }),
    "model_attempt": frozenset({
        "scope", "phase", "request", "attempt", "purpose", "error_category",
    }),
    "model_retry": frozenset({
        "scope", "request", "attempt", "next_attempt", "delay_seconds",
        "error_category",
    }),
    "diagnostics_summary": frozenset({
        "dropped_events", "diagnostic_dropped_events", "journal_dropped_events",
    }),
}

_FACT_FIELDS = frozenset({
    "journal_failed", "deadline_reached", "cancelled", "budget_exhausted",
    "budget_reason", "connection_streak", "fallback_threshold",
    "fallback_available", "targeted_recovery_used", "compaction_circuit_open",
    "side_effect_unknown", "approval_required", "approval_persist_failed",
    "turn", "max_turns", "needs_followup", "model_budget_exhausted",
    "retry_permitted", "repeated_failing_call",
})

_STRING_VALUES = {
    "phase": frozenset({
        "turn_prepare", "context_prepare", "context_window", "tool_execute",
        "initial", "request_prepared", "reserved", "attempt_rejected",
        "settled", "final", "started", "completed", "failed", "rejected",
    }),
    "event": frozenset({
        "turn_boundary", "turn_limit", "tools_completed", "model_protocol_error",
        "model_context_limit", "model_connection_failure", "model_other_error",
    }),
    "action": frozenset({
        "continue", "retry", "compact_retry", "switch_fallback", "stop",
    }),
    "status": frozenset({
        "completed", "max_turns", "budget_exceeded", "cancelled",
        "deadline_exceeded", "model_error", "protocol_error",
        "persistence_error", "needs_reconciliation", "waiting_approval",
        "runtime_error", "incomplete", "blocked", "empty",
        "stop_hook_prevented",
    }),
    "purpose": frozenset({"primary", "compaction"}),
    "scope": frozenset({"logical", "adapter", "kernel"}),
    "budget_reason": frozenset({
        "", "request_attempts", "model_tokens", "persistence", "parent_budget",
        "revoked", "revocation_pending",
    }),
    "reason": frozenset({
        "", "request_attempts", "model_tokens", "persistence", "parent_budget",
        "revoked", "revocation_pending", "cancelled", "deadline_exceeded",
        "budget_exceeded",
    }),
}

DIAGNOSTIC_EVENT_KINDS = frozenset(_EVENT_FIELDS)

_MAX_COUNT = (1 << 53) - 1
_MAX_SECONDS = 86_400.0
_MODEL_ERROR_CATEGORIES = frozenset(
    {kind.value for kind in ModelErrorKind}
    | {"protocol", "budget_exceeded", "ProtocolError", "ModelRequestError",
       "Exception", "TypeError", "ValueError", "RuntimeError", "TimeoutError",
       "KeyError", "IndexError", "AttributeError", "AssertionError",
       "OSError", "ConnectionError"}
)
_ENUM_FIELDS = {
    ("phase_timing", "phase"): frozenset({
        "turn_prepare", "context_prepare", "context_window", "tool_execute",
    }),
    ("control_decision", "event"): _STRING_VALUES["event"],
    ("control_decision", "action"): _STRING_VALUES["action"],
    ("control_decision", "status"): _STRING_VALUES["status"],
    ("budget_snapshot", "phase"): frozenset({
        "initial", "request_prepared", "reserved", "attempt_rejected",
        "settled", "final",
    }),
    ("budget_snapshot", "reason"): _STRING_VALUES["reason"],
    ("model_attempt", "scope"): frozenset({"logical", "adapter"}),
    ("model_attempt", "phase"): frozenset({
        "started", "completed", "failed", "rejected",
    }),
    ("model_attempt", "purpose"): _STRING_VALUES["purpose"],
    ("model_attempt", "error_category"): _MODEL_ERROR_CATEGORIES,
    ("model_retry", "scope"): frozenset({"adapter", "kernel"}),
    ("model_retry", "error_category"): _MODEL_ERROR_CATEGORIES,
}
_INTEGER_FIELDS = {
    "runtime_config": frozenset({
        "max_turns", "max_request_attempts", "max_model_tokens",
        "context_window_tokens", "compact_budget_tokens", "max_parallel_tools",
        "max_output_continuations",
    }),
    "phase_timing": frozenset({"turn", "call_count"}),
    "budget_snapshot": frozenset({
        "max_attempts", "attempts_used", "attempts_remaining", "max_tokens",
        "tokens_used", "tokens_reserved", "tokens_remaining", "attempt_number",
        "token_reservation", "settled_tokens", "input_tokens", "output_tokens",
    }),
    "model_attempt": frozenset({"request", "attempt"}),
    "model_retry": frozenset({"request", "attempt", "next_attempt"}),
    "diagnostics_summary": frozenset({
        "dropped_events", "diagnostic_dropped_events", "journal_dropped_events",
    }),
}
_NULLABLE_INTEGER_FIELDS = {
    "runtime_config": frozenset({
        "max_request_attempts", "max_model_tokens", "context_window_tokens",
        "compact_budget_tokens", "max_parallel_tools",
    }),
    "budget_snapshot": frozenset({
        "max_attempts", "attempts_remaining", "max_tokens", "tokens_remaining",
        "attempt_number", "input_tokens", "output_tokens",
    }),
}
_FACT_BOOLEAN_FIELDS = frozenset({
    "journal_failed", "deadline_reached", "cancelled", "budget_exhausted",
    "fallback_available", "targeted_recovery_used", "compaction_circuit_open",
    "side_effect_unknown", "approval_required", "approval_persist_failed",
    "needs_followup", "model_budget_exhausted", "retry_permitted",
    "repeated_failing_call",
})
_FACT_INTEGER_FIELDS = frozenset({
    "connection_streak", "fallback_threshold", "turn", "max_turns",
})


def is_diagnostic_event(kind: str) -> bool:
    return type(kind) is str and kind in DIAGNOSTIC_EVENT_KINDS


_DROP = object()


def _safe_integer(value: Any, *, nullable: bool = False,
                  minimum: int = 0) -> int | None | object:
    if value is None and nullable:
        return None
    if type(value) is not int or not minimum <= value <= _MAX_COUNT:
        return _DROP
    return value


def _safe_seconds(value: Any) -> int | float | object:
    if (type(value) not in (int, float) or value < 0
            or value > _MAX_SECONDS):
        return _DROP
    try:
        return value if math.isfinite(value) else _DROP
    except (OverflowError, TypeError):
        return _DROP


def _safe_facts(value: Any) -> dict[str, Any] | object:
    if not isinstance(value, Mapping):
        return _DROP
    facts: dict[str, Any] = {}
    for name, raw in value.items():
        if type(name) is not str or name not in _FACT_FIELDS:
            continue
        if name in _FACT_BOOLEAN_FIELDS:
            clean = raw if type(raw) is bool else _DROP
        elif name in _FACT_INTEGER_FIELDS:
            clean = _safe_integer(raw)
        elif name == "budget_reason":
            clean = (raw if type(raw) is str
                     and raw in _STRING_VALUES["budget_reason"] else _DROP)
        else:
            clean = _DROP
        if clean is not _DROP:
            facts[name] = clean
    return facts


def _safe_field(kind: str, key: str, value: Any) -> Any:
    enum_values = _ENUM_FIELDS.get((kind, key))
    if enum_values is not None:
        return value if type(value) is str and value in enum_values else _DROP
    if kind == "model_retry" and key == "delay_seconds":
        return _safe_seconds(value)
    if kind == "phase_timing" and key == "duration_seconds":
        return _safe_seconds(value)
    if kind == "phase_timing" and key == "compacted":
        return value if type(value) is bool else _DROP
    if kind == "control_decision" and key == "facts":
        return _safe_facts(value)
    if key in _INTEGER_FIELDS.get(kind, ()):
        minimum = (1 if kind in {"model_attempt", "model_retry"}
                   and key in {"request", "attempt", "next_attempt"} else 0)
        return _safe_integer(
            value,
            nullable=key in _NULLABLE_INTEGER_FIELDS.get(kind, ()),
            minimum=minimum,
        )
    return _DROP


def _safe_payload(kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    if type(kind) is not str or kind not in _EVENT_FIELDS:
        raise ValueError("unsupported diagnostic event")
    if not isinstance(payload, Mapping):
        raise TypeError("diagnostic payload must be a mapping")
    allowed = _EVENT_FIELDS[kind]
    safe: dict[str, Any] = {}
    for key, value in payload.items():
        if type(key) is not str or key not in allowed:
            continue
        clean = _safe_field(kind, key, value)
        if clean is not _DROP:
            safe[key] = clean
    return safe


class RuntimeDiagnostics:
    """Send allowlisted diagnostic events without affecting runtime decisions."""

    def __init__(self, sink: Callable[..., None]) -> None:
        self._sink = sink
        self._lock = threading.Lock()
        self._dropped_events = 0

    def emit(self, kind: str, **payload: Any) -> None:
        try:
            if type(kind) is not str or kind not in _EVENT_FIELDS or not callable(self._sink):
                raise ValueError("unsupported diagnostic event")
            self._sink(kind, **_safe_payload(kind, payload))
        except Exception:
            self.note_drop()

    def note_drop(self) -> None:
        with self._lock:
            self._dropped_events += 1

    @property
    def dropped_events(self) -> int:
        with self._lock:
            return self._dropped_events


@contextmanager
def timed_phase(runtime: Any, phase: str, **fields: Any) -> Iterator[None]:
    """Emit one bounded duration when diagnostics are enabled."""
    if not getattr(runtime, "_diagnostics_enabled", False):
        yield
        return
    started = time.monotonic()
    try:
        yield
    finally:
        emit = getattr(runtime, "_emit_diagnostic", None)
        if callable(emit):
            emit("phase_timing", phase=phase,
                 duration_seconds=max(0.0, time.monotonic() - started), **fields)


__all__ = ["DIAGNOSTIC_EVENT_KINDS", "RuntimeDiagnostics", "is_diagnostic_event",
           "timed_phase"]
