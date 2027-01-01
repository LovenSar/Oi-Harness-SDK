"""Provider-neutral, bounded diagnostics for one runtime execution."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import math
import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from ..errors import ModelErrorKind


_EVENT_FIELDS = {
    "runtime_config": frozenset({
        "max_turns", "max_request_attempts", "max_model_tokens",
        "context_window_tokens", "compact_budget_tokens",
        "minimum_context_output_tokens", "max_parallel_tools",
        "max_output_continuations", "tool_registry_count", "policy_version",
        "model_capability_source", "model_supports_tools",
        "model_parallel_tool_calls", "model_supports_reasoning",
        "model_supports_streaming", "model_context_window_tokens",
        "model_max_output_tokens", "deadline_remaining_seconds",
        "finalize_lead_seconds", "checkpoint_leads_seconds",
        "prompt_profile_id", "prompt_profile_version",
        "prompt_profile_model_id", "prompt_profile_template_sha256",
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
        "error_category", "retries_remaining",
    }),
    "diagnostics_summary": frozenset({
        "dropped_events", "diagnostic_dropped_events", "journal_dropped_events",
    }),
    "task_generation_entered": frozenset({"action"}),
    "task_resume_plan": frozenset({
        "status", "checkpoint_version", "position", "message_count",
        "position_clamped", "pending_approvals", "unfinished_calls",
        "source_run_id", "run_status", "error_kind", "error",
    }),
    "task_work_unit": frozenset({"outcome", "status"}),
    "task_driver_finished": frozenset({"outcome", "status", "source_run_id"}),
    "task_driver_error": frozenset({"stage", "source_run_id"}),
}

TASK_DIAGNOSTIC_EVENT_KINDS = frozenset({
    "task_generation_entered", "task_resume_plan", "task_work_unit",
    "task_driver_finished", "task_driver_error", "diagnostics_summary",
})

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
    "task_generation_entered.action": frozenset({"created", "resumed", "existing"}),
    "task_resume_plan.status": frozenset({
        "no_checkpoint", "resumable", "needs_reconciliation", "waiting_approval",
    }),
    "task_work_unit.outcome": frozenset({
        "committed", "taken_over", "cancelled", "waiting_approval",
        "needs_reconciliation",
    }),
    "task_driver_finished.outcome": frozenset({
        "finished", "taken_over", "cancelled", "waiting_approval",
        "needs_reconciliation",
    }),
    "task_work_unit.status": frozenset({
        "running", "completed", "failed", "cancelled", "incomplete",
        "waiting_approval", "needs_reconciliation",
    }),
    "task_driver_finished.status": frozenset({
        "running", "completed", "failed", "cancelled", "incomplete",
        "waiting_approval", "needs_reconciliation",
    }),
    "task_driver_error.stage": frozenset({
        "generation_renew", "resume_plan", "blocked_commit", "cancel_checkpoint", "cancel_commit",
        "build_runtime", "runtime_run", "handle_skip", "handle_result",
        "decision_validation", "checkpoint_save", "task_commit",
        "cancel_callback", "stale_callback",
    }),
}

DIAGNOSTIC_EVENT_KINDS = frozenset(_EVENT_FIELDS)

_MAX_COUNT = (1 << 53) - 1
_MAX_SECONDS = 86_400.0
_MAX_RUNTIME_DEADLINE_SECONDS = 1e12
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
    ("runtime_config", "model_capability_source"): frozenset({
        "declared", "catalog", "probed", "assumed",
    }),
    ("task_generation_entered", "action"): _STRING_VALUES[
        "task_generation_entered.action"],
    ("task_resume_plan", "status"): _STRING_VALUES["task_resume_plan.status"],
    ("task_work_unit", "outcome"): _STRING_VALUES["task_work_unit.outcome"],
    ("task_work_unit", "status"): _STRING_VALUES["task_work_unit.status"],
    ("task_driver_finished", "outcome"): _STRING_VALUES[
        "task_driver_finished.outcome"],
    ("task_driver_finished", "status"): _STRING_VALUES[
        "task_driver_finished.status"],
    ("task_driver_error", "stage"): _STRING_VALUES["task_driver_error.stage"],
}
_INTEGER_FIELDS = {
    "runtime_config": frozenset({
        "max_turns", "max_request_attempts", "max_model_tokens",
        "context_window_tokens", "compact_budget_tokens",
        "minimum_context_output_tokens", "max_parallel_tools",
        "max_output_continuations", "tool_registry_count",
        "model_context_window_tokens", "model_max_output_tokens",
        "finalize_lead_seconds",
    }),
    "phase_timing": frozenset({"turn", "call_count"}),
    "budget_snapshot": frozenset({
        "max_attempts", "attempts_used", "attempts_remaining", "max_tokens",
        "tokens_used", "tokens_reserved", "tokens_remaining", "attempt_number",
        "token_reservation", "settled_tokens", "input_tokens", "output_tokens",
    }),
    "model_attempt": frozenset({"request", "attempt"}),
    "model_retry": frozenset({
        "request", "attempt", "next_attempt", "retries_remaining",
    }),
    "diagnostics_summary": frozenset({
        "dropped_events", "diagnostic_dropped_events", "journal_dropped_events",
    }),
    "task_resume_plan": frozenset({
        "checkpoint_version", "position", "message_count", "pending_approvals",
        "unfinished_calls",
    }),
}
_NULLABLE_INTEGER_FIELDS = {
    "runtime_config": frozenset({
        "max_request_attempts", "max_model_tokens", "context_window_tokens",
        "compact_budget_tokens", "minimum_context_output_tokens",
        "max_parallel_tools",
    }),
    "budget_snapshot": frozenset({
        "max_attempts", "attempts_remaining", "max_tokens", "tokens_remaining",
        "attempt_number", "input_tokens", "output_tokens",
    }),
    "task_resume_plan": frozenset({"checkpoint_version", "position", "message_count"}),
}
_BOOLEAN_FIELDS = {
    "runtime_config": frozenset({
        "model_supports_tools", "model_parallel_tool_calls",
        "model_supports_reasoning", "model_supports_streaming",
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

_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_CREDENTIAL_STYLE_RE = re.compile(
    r"(?i)(?:api[_-]?key|access[_-]?(?:token|key)|refresh[_-]?token|"
    r"client[_-]?secret|password|passwd|pwd|secret|token|credential|"
    r"authorization|cookie|bearer|"
    r"sk-(?:proj-)?[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{16,}|"
    r"github_pat_[A-Za-z0-9_]{16,}|AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}|"
    r"xox[baprs]-[A-Za-z0-9-]{12,}|AIza[0-9A-Za-z_-]{30,}|"
    r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})"
)
_PROFILE_CREDENTIAL_STYLE_RE = re.compile(
    r"(?i)(?:api[_-]?key|access[_-]?(?:token|key)|refresh[_-]?token|"
    r"client[_-]?secret|password|passwd|pwd|secret|bearer|"
    r"sk-(?:proj-)?[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{16,}|"
    r"github_pat_[A-Za-z0-9_]{16,}|AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}|"
    r"xox[baprs]-[A-Za-z0-9-]{12,}|AIza[A-Za-z0-9_-]{30,}|"
    r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})"
)


def safe_diagnostic_identifier(value: Any) -> str:
    """Return a bounded opaque identifier only when it cannot carry free text."""
    if type(value) is not str or not _IDENTIFIER_RE.fullmatch(value):
        return ""
    if _CREDENTIAL_STYLE_RE.search(value) or "://" in value:
        return ""
    return value


def _safe_prompt_profile_identifier(value: Any) -> str:
    """Allow validated profile names without rejecting ``authorization`` labels."""
    if type(value) is not str or not _IDENTIFIER_RE.fullmatch(value):
        return ""
    if _PROFILE_CREDENTIAL_STYLE_RE.search(value) or "://" in value:
        return ""
    return value


def task_diagnostic_identity(session_id: str, task_id: str) -> tuple[str, str]:
    """Build stable task trace and display ids without exposing unsafe task ids."""
    session_bytes = session_id.encode("utf-8", errors="surrogatepass")
    task_bytes = task_id.encode("utf-8", errors="surrogatepass")
    digest = hashlib.sha256(
        b"oi-core-task-trace-v1\0"
        + len(session_bytes).to_bytes(8, "big")
        + session_bytes
        + len(task_bytes).to_bytes(8, "big")
        + task_bytes
    ).hexdigest()
    public_task_id = safe_diagnostic_identifier(task_id) or f"opaque_{digest[:32]}"
    return f"tasktrace_{digest[:40]}", public_task_id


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


def _safe_seconds(value: Any, *, maximum: float = _MAX_SECONDS) -> int | float | object:
    if type(value) not in (int, float) or value < 0 or value > maximum:
        return _DROP
    try:
        return value if math.isfinite(value) else _DROP
    except (OverflowError, TypeError, ValueError):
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
    if kind == "runtime_config" and key == "policy_version":
        return safe_diagnostic_identifier(value) or _DROP
    if kind == "runtime_config" and key in {
            "prompt_profile_id", "prompt_profile_version",
            "prompt_profile_model_id", "prompt_profile_template_sha256"}:
        return _safe_prompt_profile_identifier(value) or _DROP
    if key in _BOOLEAN_FIELDS.get(kind, ()):
        return value if type(value) is bool else _DROP
    if kind == "runtime_config" and key == "deadline_remaining_seconds":
        return _safe_seconds(value, maximum=_MAX_RUNTIME_DEADLINE_SECONDS)
    if kind == "runtime_config" and key == "checkpoint_leads_seconds":
        if type(value) not in (list, tuple) or len(value) > 16:
            return _DROP
        leads = [_safe_integer(item) for item in value]
        return _DROP if any(item is _DROP for item in leads) else leads
    if kind == "model_retry" and key == "delay_seconds":
        return _safe_seconds(value)
    if kind == "phase_timing" and key == "duration_seconds":
        return _safe_seconds(value)
    if kind == "phase_timing" and key == "compacted":
        return value if type(value) is bool else _DROP
    if kind == "task_resume_plan" and key == "position_clamped":
        return value if type(value) is bool else _DROP
    if kind == "task_resume_plan" and key in {"run_status", "error_kind", "error"}:
        if type(value) is not str:
            return _DROP
        return value[:(128 if key == "error_kind" else 1000)]
    if kind == "control_decision" and key == "facts":
        return _safe_facts(value)
    if key == "source_run_id":
        return safe_diagnostic_identifier(value) or _DROP
    if key in _INTEGER_FIELDS.get(kind, ()):
        minimum = (1 if kind in {"model_attempt", "model_retry"}
                   and key in {"request", "attempt", "next_attempt"} else 0)
        if kind == "runtime_config" and key in {
                "model_context_window_tokens", "model_max_output_tokens"}:
            minimum = 1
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
    if kind == "model_retry" and safe.get("scope") != "kernel":
        safe.pop("retries_remaining", None)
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


__all__ = ["DIAGNOSTIC_EVENT_KINDS", "TASK_DIAGNOSTIC_EVENT_KINDS",
           "RuntimeDiagnostics", "is_diagnostic_event", "safe_diagnostic_identifier",
           "task_diagnostic_identity", "timed_phase"]
