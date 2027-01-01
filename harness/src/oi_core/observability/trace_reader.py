"""只读读取运行轨迹，并生成不含正文与工具载荷的诊断投影。"""
from __future__ import annotations

import json
import math
import os
import re
import stat
import unicodedata
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import unquote_plus

from oi_core.observability.diagnostics import safe_diagnostic_identifier
from oi_core.observability.trace_stream import runtime_trace_page


_PAGE_SIZE = 300
_MAX_EXPORT_PAGES = 100_000
_MAX_RUNTIME_DEADLINE_SECONDS = 1e12
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_KIND_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")
_ANSI_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\)|"
    r"P[^\x1b]*(?:\x1b\\)|[ -/]*[@-~])")
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?"
    r"(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)", re.IGNORECASE)
_ASSIGNMENT_SECRET_RE = re.compile(
    r"(?ix)(?<![A-Z0-9_])(?P<key_quote>[\"']?)"
    r"(?P<key>(?:[A-Z0-9]+[_-])*(?:api[_-]?key|access[_-]?"
    r"(?:token|key(?:[_-]?id)?)|refresh[_-]?token|client[_-]?secret|"
    r"secret[_-]?access[_-]?key|password|passwd|pwd|secret|token|"
    r"authorization|cookie))(?P=key_quote)"
    r"(?P<separator>\s*[:=]\s*)"
    r"(?P<value>\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;&\"']+)")
_SENSITIVE_HEADER_RE = re.compile(
    r"(?im)^(?P<prefix>[ \t]*(?:authorization|proxy-authorization|"
    r"cookie|set-cookie)\s*:\s*)[^\r\n]*")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_URL_QUERY_RE = re.compile(r"([?&])([^=&#\s]+)=([^&#\s]*)")
_URL_AUTH_RE = re.compile(
    r"(?i)(?P<scheme>[A-Z][A-Z0-9+.-]*://)[^/@\s]+:[^/@\s]+(?=@)")
_KNOWN_SECRET_RE = re.compile(
    r"(?i)(?:sk-(?:proj-)?[A-Za-z0-9_-]{12,}|"
    r"gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{16,}|"
    r"AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{12,}|"
    r"AIza[0-9A-Za-z_-]{30,})")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
                     r"\.[A-Za-z0-9_-]{8,}\b")

_INT_FIELDS = frozenset({
    "message_count", "message_chars", "chars", "tool_result_count",
    "estimated_request_tokens", "context_window_tokens", "compact_budget_tokens",
    "minimum_context_output_tokens",
    "output_token_limit", "tool_calls", "request_attempts", "total_request_attempts",
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_miss_tokens",
    "prompt_cache_hit_tokens", "prompt_cache_miss_tokens", "cached_tokens",
    "cache_read_input_tokens", "cache_creation_input_tokens", "original_message_count",
    "compacted_message_count", "original_chars", "compacted_chars",
    "cleared_tool_results", "original_estimated_request_tokens",
    "compacted_estimated_request_tokens", "micro_net_saved_tokens",
    "micro_net_saved_chars", "micro_saved_threshold_tokens", "remaining",
    "trigger_tokens", "trigger_estimated_tokens", "trigger_threshold_tokens",
    "limit", "used", "attempt", "next_attempt", "max_attempts", "request",
    "attempt_number", "attempts_remaining", "tokens_reserved", "token_reservation",
    "settled_tokens", "max_tokens",
    "max_request_attempts", "max_model_tokens", "accounted_model_tokens",
    "attempts_used", "tokens_used", "tokens_remaining", "model_calls",
    "compactions", "turns", "estimated_input_tokens", "max_turns", "turn",
    "max_parallel_tools", "max_output_continuations", "call_count",
    "dropped_events", "diagnostic_dropped_events", "journal_dropped_events",
    "tool_registry_count", "model_context_window_tokens", "model_max_output_tokens",
    "retries_remaining", "seconds_left", "finalize_lead_seconds",
    "generation", "checkpoint_version", "position", "pending_approvals",
    "unfinished_calls",
})
_INT_LIST_FIELDS = frozenset({"checkpoint_leads_seconds"})
_FLOAT_FIELDS = frozenset({
    "duration_seconds", "ttft_seconds", "delay_seconds",
    "deadline_remaining_seconds",
})
_FRACTION_FIELDS = frozenset({
    "cache_hit_rate", "warning_ratio", "blocking_ratio", "auto_compact_ratio",
})
_PERCENT_FIELDS = frozenset({"occupancy"})
_BOOL_FIELDS = frozenset({
    "blocked", "incomplete", "micro_compacted", "compacted", "history_replaced",
    "micro_rolled_back", "retryable", "usage_complete", "position_clamped",
    "model_supports_tools", "model_parallel_tool_calls",
    "model_supports_reasoning", "model_supports_streaming",
})
_IDENTIFIER_FIELDS = frozenset({
    "name", "task_id", "task_trace_id", "source_run_id",
})

_STATUS_VALUES = frozenset({
    "started", "running", "completed", "success", "failed", "error", "stopped",
    "cancelled", "interrupted", "blocked", "incomplete", "denied", "retrying",
    "partial", "abandoned", "budget_exceeded", "context_window_exceeded",
    "runtime_error", "persistence_error",
    "no_checkpoint", "resumable", "waiting_approval", "needs_reconciliation",
})
_TASK_STATUS_ZH = {
    "running": "运行中", "completed": "完成", "failed": "失败",
    "cancelled": "取消", "incomplete": "未完成",
    "waiting_approval": "待审批", "needs_reconciliation": "待对账",
}
_LIFECYCLE_STATES = frozenset({
    "queued", "preparing", "modelpending", "modelstreaming",
    "responsecommitted", "toolspending", "waitingapproval",
    "toolsrunning", "resultscommitted", "paused", "cancelling",
    "cancelled", "failed", "needsreconciliation", "completed",
})
_ENUMS: dict[str, frozenset[str]] = {
    "status": _STATUS_VALUES,
    "finish_reason": frozenset({
        "stop", "completed", "tool_calls", "tool-calls", "length", "max_tokens",
        "content_filter", "refusal", "eos", "unknown",
    }),
    "budget": frozenset({"model_tokens", "request_attempts", "deadline"}),
    "dimension": frozenset({"model_tokens", "request_attempts"}),
    "phase": frozenset({
        "initial", "settled", "request_prepared", "reserved", "attempt_rejected",
        "final", "started", "completed", "failed", "retrying", "rejected",
        "turn_prepare", "context_prepare", "context_window", "tool_execute",
    }),
    "scope": frozenset({"logical", "adapter", "kernel"}),
    "event": frozenset({"turn_boundary", "turn_limit", "tools_completed",
                       "model_protocol_error", "model_context_limit",
                       "model_connection_failure", "model_other_error"}),
    "purpose": frozenset({
        "response", "continuation", "tool_selection", "tool_call", "planning",
        "answer", "unknown", "primary", "compaction",
    }),
    "hint": frozenset({"suggest_compact", "defer_nonessential_tools"}),
    "trigger": frozenset({"auto", "micro", "overflow", "manual", "budget"}),
    "prompt": frozenset({"checkpoint", "deadline_wrapup", "budget_near_limit"}),
    "grade": frozenset({"warning", "danger"}),
    "provenance": frozenset({"context_window_grade", "auto_compact", "micro_compact"}),
    "category": frozenset({
        "budget", "hook", "provider", "transport", "context_window", "rate_limit",
        "timeout", "auth", "tool", "policy", "guard", "model", "protocol",
        "cancelled", "network", "unknown", "connection", "server",
        "invalid_request", "budget_exceeded", "deadline_exceeded",
    }),
    "error_kind": frozenset({
        "budget_exceeded", "context_window_exceeded", "runtime_error", "model_error",
        "tool_error", "cancelled", "timeout", "protocol_error", "persistence_error",
    }),
    "reason_code": frozenset({
        "budget", "model_tokens", "request_attempts", "deadline", "max_turns",
        "cancelled", "user_stop", "turn_limit", "context_window", "runtime_error",
        "completed", "guard", "empty_response", "compaction_failure",
    }),
    "action": frozenset({
        "allow", "allowed", "deny", "denied", "ask", "approve", "approved",
        "reject", "rejected", "stop", "continue", "retry", "blocked",
        "compact_retry", "switch_fallback", "created", "resumed", "existing",
    }),
    "decision": frozenset({
        "allow", "allowed", "deny", "denied", "ask", "approve", "approved",
        "reject", "rejected", "stop", "continue", "retry", "blocked",
    }),
    "outcome": frozenset({
        "committed", "taken_over", "cancelled", "waiting_approval",
        "needs_reconciliation", "finished",
    }),
    "stage": frozenset({
        "generation_renew", "resume_plan", "blocked_commit", "cancel_checkpoint",
        "cancel_commit", "build_runtime", "runtime_run", "handle_skip",
        "handle_result", "decision_validation", "checkpoint_save", "task_commit",
        "cancel_callback", "stale_callback",
    }),
    "model_capability_source": frozenset({"declared", "catalog", "probed", "assumed"}),
    "previous": _LIFECYCLE_STATES,
    "target": _LIFECYCLE_STATES,
}
_EVENT_FIELDS: dict[str, tuple[str, ...]] = {
    "runtime_config": (
        "max_turns", "max_request_attempts", "max_model_tokens",
        "context_window_tokens", "compact_budget_tokens",
        "minimum_context_output_tokens", "max_parallel_tools",
        "max_output_continuations", "tool_registry_count", "policy_version",
        "model_capability_source", "model_supports_tools", "model_parallel_tool_calls",
        "model_supports_reasoning", "model_supports_streaming",
        "model_context_window_tokens", "model_max_output_tokens",
        "deadline_remaining_seconds", "finalize_lead_seconds",
        "checkpoint_leads_seconds",
    ),
    "phase_timing": ("phase", "duration_seconds", "turn", "call_count", "compacted"),
    "lifecycle_transition": ("previous", "target"),
    "model_started": (
        "message_count", "message_chars", "tool_result_count",
        "estimated_request_tokens", "context_window_tokens", "output_token_limit",
        "micro_compacted", "compacted", "role_counts",
    ),
    "model_completed": (
        "tool_calls", "request_attempts", "total_request_attempts", "input_tokens",
        "output_tokens", "duration_seconds", "ttft_seconds", "blocked", "incomplete",
        "finish_reason", "cache_read_tokens", "cache_hit_rate", "metrics",
    ),
    "model_attempt": (
        "attempt", "request", "max_attempts", "phase", "purpose", "status", "scope",
        "category", "error_category",
    ),
    "model_retry": (
        "request", "attempt", "next_attempt", "max_attempts", "delay_seconds",
        "category", "error_category", "retryable", "status", "scope",
        "retries_remaining",
    ),
    "control_decision": ("event", "action", "decision", "status", "category", "facts"),
    "budget_snapshot": (
        "phase", "max_attempts", "attempts_used", "attempts_remaining", "max_tokens",
        "tokens_used", "tokens_reserved", "tokens_remaining", "attempt_number",
        "token_reservation", "settled_tokens", "max_request_attempts", "max_model_tokens",
        "accounted_model_tokens", "request_attempts", "input_tokens", "output_tokens",
        "usage_complete", "occupancy", "dimension",
    ),
    "diagnostics_summary": (
        "task_id", "task_trace_id", "generation", "dropped_events",
        "diagnostic_dropped_events", "journal_dropped_events",
    ),
    "task_generation_entered": (
        "task_id", "task_trace_id", "generation", "action",
    ),
    "task_resume_plan": (
        "task_id", "task_trace_id", "generation", "status", "checkpoint_version",
        "position", "message_count", "position_clamped", "pending_approvals",
        "unfinished_calls", "source_run_id",
    ),
    "task_work_unit": (
        "task_id", "task_trace_id", "generation", "outcome", "status",
    ),
    "task_driver_finished": (
        "task_id", "task_trace_id", "generation", "outcome", "status",
        "source_run_id",
    ),
    "task_driver_error": (
        "task_id", "task_trace_id", "generation", "stage", "source_run_id",
    ),
    "budget_warn": ("occupancy", "remaining", "dimension", "hint"),
    "budget_exceeded": ("budget", "limit", "used"),
    "context_compacted": (
        "trigger", "micro_compacted", "original_message_count", "compacted_message_count",
        "original_chars", "compacted_chars", "cleared_tool_results", "context_window_tokens",
        "compact_budget_tokens", "trigger_tokens", "trigger_estimated_tokens",
        "trigger_threshold_tokens", "auto_compact_ratio",
        "original_estimated_request_tokens", "compacted_estimated_request_tokens",
        "micro_net_saved_tokens", "micro_net_saved_chars", "micro_saved_threshold_tokens",
        "micro_rolled_back", "history_replaced",
    ),
    "context_window_pressure": (
        "grade", "estimated_input_tokens", "context_window_tokens", "compact_budget_tokens",
        "warning_ratio", "blocking_ratio", "provenance",
    ),
    "tool_started": ("name",),
    "tool_completed": ("name", "status", "duration_seconds"),
    "tool_hook_blocked": ("name",),
    "tool_authorization": ("action", "name"),
    "tool_authorization_rechecked": ("action", "name"),
    "run_started": ("status",),
    "run_finished": ("status",),
    "run_stopped": ("status", "reason_code"),
    "run_summary": (
        "status", "error_kind", "turns", "request_attempts", "max_request_attempts",
        "max_model_tokens", "accounted_model_tokens", "input_tokens", "output_tokens",
        "cache_read_tokens", "cache_hit_rate", "usage_complete", "duration_seconds",
        "model_calls", "compactions",
    ),
    "runtime_error": ("category", "error_kind"),
    "model_blocked": ("category", "error_kind"),
    "empty_response": ("category",),
    "context_window_exceeded": ("limit", "used"),
    "guard_observation": ("turns", "tool_calls"),
    "guard_reflection": ("turns", "tool_calls"),
    "guard_stop": ("category", "reason_code"),
    "steer_injected": ("chars",),
    "boundary_prompt_injected": ("prompt", "seconds_left"),
    "turn_limit": ("limit",),
}
_CACHE_FIELDS = frozenset({
    "cache_read_tokens", "cache_miss_tokens", "cache_hit_rate",
    "prompt_cache_hit_tokens", "prompt_cache_miss_tokens", "cached_tokens",
    "cache_read_input_tokens", "cache_creation_input_tokens",
})
_LEVEL_BY_KIND = {
    "runtime_error": "ERROR", "budget_exceeded": "ERROR",
    "context_window_exceeded": "ERROR", "persistence_error": "ERROR",
    "budget_warn": "WARN", "context_window_pressure": "WARN",
    "model_retry": "WARN", "model_blocked": "WARN", "guard_stop": "WARN",
    "empty_response": "WARN",
    "tool_hook_blocked": "WARN", "stop_hook_reinject": "WARN",
    "phase_timing": "DEBUG", "lifecycle_transition": "DEBUG",
    "budget_snapshot": "DEBUG",
    "control_decision": "DEBUG", "runtime_config": "DEBUG",
}
_LEVEL_NAMES = {
    "debug": "DEBUG", "调试": "DEBUG", "info": "INFO", "信息": "INFO",
    "warn": "WARN", "warning": "WARN", "警告": "WARN",
    "error": "ERROR", "错误": "ERROR",
}
_ACTION_ZH = {
    "allow": "允许", "allowed": "允许", "deny": "拒绝", "denied": "拒绝",
    "ask": "待审批", "approve": "批准", "approved": "批准", "reject": "拒绝",
    "rejected": "拒绝", "stop": "停止", "continue": "继续", "retry": "重试",
    "blocked": "阻止",
}
_STATUS_ZH = {
    "started": "已开始", "running": "进行中", "completed": "已完成",
    "success": "成功", "failed": "失败", "error": "异常", "stopped": "已停止",
    "cancelled": "已取消", "interrupted": "已中断", "blocked": "已阻止",
    "incomplete": "未完成", "denied": "已拒绝", "retrying": "重试中",
    "partial": "部分完成", "abandoned": "已放弃",
    "budget_exceeded": "预算耗尽", "context_window_exceeded": "上下文超限",
    "runtime_error": "运行异常", "persistence_error": "持久化异常",
}
_LIFECYCLE_STATE_ZH = {
    "queued": "排队", "preparing": "准备中", "modelpending": "等待模型",
    "modelstreaming": "模型流式输出", "responsecommitted": "响应已提交",
    "toolspending": "等待工具", "waitingapproval": "等待审批",
    "toolsrunning": "工具运行中", "resultscommitted": "结果已提交",
    "paused": "已暂停", "cancelling": "取消中", "cancelled": "已取消",
    "failed": "失败", "needsreconciliation": "待对账", "completed": "已完成",
}
_PHASE_TIMING_ZH = {
    "turn_prepare": "轮次准备", "context_prepare": "上下文准备",
    "context_window": "上下文窗口", "tool_execute": "工具执行",
}
_REASON_ZH = {
    "budget": "预算", "model_tokens": "模型 token 预算",
    "request_attempts": "请求次数预算", "deadline": "截止时间",
    "max_turns": "轮次上限", "cancelled": "已取消", "user_stop": "用户停止",
    "turn_limit": "轮次上限", "context_window": "上下文窗口",
    "runtime_error": "运行异常", "completed": "已完成", "guard": "安全检查",
    "empty_response": "空响应", "compaction_failure": "压缩失败",
}
_BUDGET_PHASE_ZH = {
    "initial": "初始", "settled": "结算", "request_prepared": "请求已准备",
    "reserved": "已预留", "attempt_rejected": "尝试被拒", "final": "最终",
    "started": "已开始", "completed": "已完成", "failed": "失败",
    "retrying": "重试中",
}


def clean_text(text: str, limit: int = 2000) -> str:
    """保留普通文本与换行，过滤控制符并脱敏常见凭据。"""
    if not isinstance(text, str):
        return ""
    bound = limit if type(limit) is int else 2000
    bound = min(100_000, max(0, bound))
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _ANSI_RE.sub("", text)
    text = "".join(
        char for char in text
        if char in "\n\t" or unicodedata.category(char) not in {"Cc", "Cf", "Cs"})
    text = _PRIVATE_KEY_RE.sub("[已脱敏私钥]", text)
    text = _SENSITIVE_HEADER_RE.sub(
        lambda match: match.group("prefix") + "[已脱敏]", text)

    def redact_assignment(match: re.Match[str]) -> str:
        value = match.group("value")
        if value.startswith(('"', "'")) and value[-1:] == value[:1]:
            value = value[0] + "[已脱敏]" + value[-1]
        else:
            value = "[已脱敏]"
        quote = match.group("key_quote")
        return (quote + match.group("key") + quote +
                match.group("separator") + value)

    text = _ASSIGNMENT_SECRET_RE.sub(redact_assignment, text)
    text = _BEARER_RE.sub("Bearer [已脱敏]", text)

    def redact_query(match: re.Match[str]) -> str:
        key = unquote_plus(match.group(2)).lower().replace("-", "_")
        if key in {"user", "username", "pass", "passwd", "pwd"} or any(
                word in key for word in (
                "token", "key", "secret", "password", "auth", "signature",
                "credential", "jwt", "session", "cookie")):
            return f"{match.group(1)}{match.group(2)}=[已脱敏]"
        return match.group(0)

    text = _URL_QUERY_RE.sub(redact_query, text)
    text = _URL_AUTH_RE.sub(
        lambda match: match.group("scheme") + "[已脱敏]", text)
    text = _KNOWN_SECRET_RE.sub("[已脱敏凭据]", text)
    text = _JWT_RE.sub("[已脱敏凭据]", text)
    if len(text) > bound:
        return text[:bound]
    return text


def _safe_id(value: Any) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        return ""
    if (_KNOWN_SECRET_RE.search(value) or _JWT_RE.search(value)
            or clean_text(value) != value):
        return ""
    return value


def _safe_kind(value: Any) -> str:
    if (not isinstance(value, str) or not _KIND_RE.fullmatch(value)
            or _KNOWN_SECRET_RE.search(value) or _JWT_RE.search(value)
            or clean_text(value) != value):
        return "unknown"
    return value


def _number(value: Any, *, integer: bool = False, maximum: float = 1e12) -> int | float | None:
    if integer:
        return value if type(value) is int and 0 <= value <= maximum else None
    if type(value) not in {int, float}:
        return None
    if value < 0 or value > maximum:
        return None
    try:
        if not math.isfinite(float(value)):
            return None
    except (OverflowError, TypeError, ValueError):
        return None
    return value


def _safe_cache_metrics(value: Any) -> dict[str, int | float]:
    if not isinstance(value, Mapping):
        return {}
    result: dict[str, int | float] = {}
    for key in _CACHE_FIELDS:
        item = value.get(key)
        number = _number(item, integer=key not in {"cache_hit_rate"},
                         maximum=1 if key == "cache_hit_rate" else 1e12)
        if number is not None:
            result[key] = number
    details = value.get("input_tokens_details")
    if isinstance(details, Mapping):
        cached = _number(details.get("cached_tokens"), integer=True)
        if cached is not None:
            result.setdefault("cached_tokens", cached)
    return result


def _safe_role_counts(value: Any) -> dict[str, int]:
    """Keep counts only for fixed chat roles and reject negative/bool values."""
    if not isinstance(value, Mapping):
        return {}
    counts: dict[str, int] = {}
    for role in ("system", "developer", "user", "assistant", "tool"):
        number = _number(value.get(role), integer=True, maximum=1_000_000_000)
        if number is not None:
            counts[role] = number
    return counts


def _safe_facts(value: Any) -> dict[str, bool | int | str]:
    if not isinstance(value, Mapping):
        return {}
    boolean_fields = frozenset({
        "journal_failed", "deadline_reached", "cancelled", "budget_exhausted",
        "fallback_available", "targeted_recovery_used", "compaction_circuit_open",
        "side_effect_unknown", "approval_required", "approval_persist_failed",
        "needs_followup", "model_budget_exhausted", "retry_permitted",
        "repeated_failing_call",
    })
    integer_fields = frozenset({
        "connection_streak", "fallback_threshold", "turn", "max_turns",
    })
    result: dict[str, bool | int | str] = {}
    for field in boolean_fields:
        item = value.get(field)
        if type(item) is bool:
            result[field] = item
    for field in integer_fields:
        number = _number(value.get(field), integer=True, maximum=1_000_000_000)
        if number is not None:
            result[field] = number
    budget_reason = value.get("budget_reason")
    if isinstance(budget_reason, str) and budget_reason in _ENUMS["budget"]:
        result["budget_reason"] = budget_reason
    return result


def _safe_data(kind: str, payload: Any) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        return {}
    result: dict[str, Any] = {}
    for field in ("trace_id", "parent_run_id", "call_id"):
        identifier = _safe_id(payload.get(field))
        if identifier:
            result[field] = identifier
    for field in _EVENT_FIELDS.get(kind, ()):
        value = payload.get(field)
        if value is None:
            continue
        if field == "facts":
            facts = _safe_facts(value)
            if facts:
                result[field] = facts
        elif field == "metrics":
            metrics = _safe_cache_metrics(value)
            if metrics:
                result[field] = metrics
        elif field == "role_counts":
            role_counts = _safe_role_counts(value)
            if role_counts:
                result[field] = role_counts
        elif field in _INT_LIST_FIELDS:
            if isinstance(value, (list, tuple)) and len(value) <= 16:
                items = [_number(item, integer=True) for item in value]
                if all(item is not None for item in items):
                    result[field] = items
        elif field in _INT_FIELDS:
            number = _number(value, integer=True)
            if number is not None:
                result[field] = number
        elif field in _FLOAT_FIELDS:
            maximum = (_MAX_RUNTIME_DEADLINE_SECONDS
                       if field == "deadline_remaining_seconds" else 1e12)
            number = _number(value, maximum=maximum)
            if number is not None:
                result[field] = float(number)
        elif field in _FRACTION_FIELDS:
            number = _number(value, maximum=1)
            if number is not None:
                result[field] = number
        elif field in _PERCENT_FIELDS:
            number = _number(value, maximum=100)
            if number is not None:
                result[field] = number
        elif field in _BOOL_FIELDS and type(value) is bool:
            result[field] = value
        elif field == "policy_version":
            identifier = safe_diagnostic_identifier(value)
            if identifier:
                result[field] = identifier
        elif field in _IDENTIFIER_FIELDS:
            identifier = _safe_id(value)
            if identifier:
                result[field] = identifier
        elif kind == "phase_timing" and field == "phase":
            if isinstance(value, str) and value.lower() in _PHASE_TIMING_ZH:
                result[field] = value.lower()
        elif field in _ENUMS:
            if isinstance(value, str):
                normalized = value.lower()
                if normalized in _ENUMS[field]:
                    result[field] = normalized
        elif field == "error_category":
            if isinstance(value, str):
                normalized = value.lower()
                if normalized in _ENUMS["category"]:
                    result[field] = normalized
    if kind == "model_retry" and result.get("scope") != "kernel":
        result.pop("retries_remaining", None)
    return result


def _event_level(kind: str, data: Mapping[str, Any]) -> str:
    if kind == "diagnostics_summary" and data.get("dropped_events", 0):
        return "WARN"
    if kind == "task_driver_error":
        return "ERROR"
    if (kind in {"task_work_unit", "task_driver_finished"}
            and data.get("status") == "failed"):
        return "ERROR"
    if kind == "task_resume_plan" and data.get("status") in {
            "waiting_approval", "needs_reconciliation"}:
        return "WARN"
    if kind in {"task_work_unit", "task_driver_finished"} and data.get("outcome") == "taken_over":
        return "WARN"
    if kind == "tool_authorization" or kind == "tool_authorization_rechecked":
        if data.get("action") in {"deny", "denied", "reject", "rejected"}:
            return "WARN"
    return _LEVEL_BY_KIND.get(kind, "INFO")


def _summary(kind: str, data: Mapping[str, Any]) -> str:
    task_label = f"任务 {data.get('task_id')} · " if data.get("task_id") else ""
    if kind == "task_generation_entered":
        action = {"created": "新建", "resumed": "续跑", "existing": "继续"}.get(
            data.get("action"), "已进入")
        return f"{task_label}第 {data.get('generation', '未知')} 代 · {action}"
    if kind == "task_resume_plan":
        status = {
            "no_checkpoint": "无检查点", "resumable": "可续跑",
            "waiting_approval": "待审批", "needs_reconciliation": "待对账",
        }.get(data.get("status"), "状态未知")
        position = data.get("position")
        count = data.get("message_count")
        location = (f" · 位置 {position}/{count}"
                    if position is not None and count is not None else "")
        return f"{task_label}续跑计划 · {status}{location}"
    if kind == "task_work_unit":
        outcome = {
            "committed": "CAS 已提交", "taken_over": "已被新代次接管",
            "cancelled": "已取消", "waiting_approval": "等待审批",
            "needs_reconciliation": "需要对账",
        }.get(data.get("outcome"), "结果已记录")
        status = _TASK_STATUS_ZH.get(data.get("status"))
        status_label = f" · 任务状态 {status}" if status else ""
        return f"{task_label}工作单元 · {outcome}{status_label}"
    if kind == "task_driver_finished":
        outcome = {
            "finished": "驱动已返回", "taken_over": "已被新代次接管",
            "cancelled": "已取消", "waiting_approval": "等待审批",
            "needs_reconciliation": "需要对账",
        }.get(data.get("outcome"), "已结束")
        status = _TASK_STATUS_ZH.get(data.get("status"))
        status_label = f" · 任务状态 {status}" if status else ""
        return f"{task_label}驱动终止 · {outcome}{status_label}"
    if kind == "task_driver_error":
        return f"{task_label}驱动异常 · 阶段 {data.get('stage', '未知')} · 详情已隐藏"
    if kind == "diagnostics_summary" and data.get("dropped_events", 0):
        return f"{task_label}诊断事件丢失 · {data.get('dropped_events')} 条"
    if kind == "model_started":
        estimate = data.get("estimated_request_tokens")
        return f"模型请求已开始 · 估算 {estimate if estimate is not None else '未知'} tokens"
    if kind == "model_completed":
        source = data.get("input_tokens")
        output = data.get("output_tokens")
        return (f"模型响应完成 · 输入 {source if source is not None else '未知'}"
                f" / 输出 {output if output is not None else '未知'} tokens")
    if kind == "model_attempt":
        attempt = data.get("attempt", data.get("request", "未知"))
        return f"模型请求尝试 · 第 {attempt} 次"
    if kind == "model_retry":
        return f"模型请求重试 · 下一次 {data.get('next_attempt', '未知')}"
    if kind == "control_decision":
        action = data.get("decision") or data.get("action")
        return f"控制决策 · {_ACTION_ZH.get(action, '已记录')}"
    if kind == "budget_snapshot":
        used = data.get("accounted_model_tokens", data.get("tokens_used"))
        limit = data.get("max_model_tokens", data.get("max_tokens"))
        phase = _BUDGET_PHASE_ZH.get(data.get("phase"), "状态未知")
        return (f"预算快照 · {phase} · 模型 token {used if used is not None else '未知'}"
                f" / {limit if limit is not None else '未知'}")
    if kind == "budget_warn":
        return f"预算预警 · 占用 {data.get('occupancy', '未知')}%"
    if kind == "budget_exceeded":
        return "预算已耗尽"
    if kind == "context_compacted":
        trigger = data.get("trigger")
        label = {"auto": "自动", "micro": "微压缩", "overflow": "窗口溢出",
                 "manual": "手动", "budget": "预算"}.get(trigger, "已记录")
        return f"上下文已压缩 · {label}"
    if kind == "context_window_pressure":
        grade = {"warning": "警告", "danger": "危险"}.get(data.get("grade"), "未知")
        return f"上下文窗口压力 · {grade}"
    if kind == "lifecycle_transition":
        previous = _LIFECYCLE_STATE_ZH.get(data.get("previous"), "状态未知")
        target = _LIFECYCLE_STATE_ZH.get(data.get("target"), "状态未知")
        return f"生命周期转换 · {previous} → {target}"
    if kind == "phase_timing":
        phase = _PHASE_TIMING_ZH.get(data.get("phase"), "阶段未知")
        duration = data.get("duration_seconds")
        duration_label = (f"{duration:.3f} 秒"
                          if type(duration) in {int, float} else "耗时未知")
        return f"阶段耗时 · {phase} · {duration_label}"
    if kind == "tool_started":
        return f"工具调用已开始 · {data.get('name', '未知工具')}"
    if kind == "tool_completed":
        status = data.get("status")
        return (f"工具调用已结束 · {data.get('name', '未知工具')} · "
                f"{_STATUS_ZH.get(status, '状态未知')}")
    if kind == "tool_hook_blocked":
        return f"工具钩子拦截 · {data.get('name', '未知工具')}"
    if kind == "stop_hook_reinject":
        return "停止钩子阻止结束 · 已重新注入提示"
    if kind in {"tool_authorization", "tool_authorization_rechecked"}:
        action = data.get("action")
        return f"工具权限决策 · {_ACTION_ZH.get(action, '已记录')}"
    if kind == "run_started":
        return "运行已开始"
    if kind in {"run_finished", "run_summary"}:
        return f"运行已结束 · {_STATUS_ZH.get(data.get('status'), '状态未知')}"
    if kind == "run_stopped":
        reason = data.get("reason_code")
        return f"运行已停止 · {_REASON_ZH.get(reason, '原因未知')}"
    if kind in {"runtime_error", "model_blocked", "empty_response",
                "context_window_exceeded", "guard_stop"}:
        return "运行遇到异常 · 详情已隐藏"
    if kind == "steer_injected":
        return f"收到中途引导 · {data.get('chars', '未知')} 字符"
    if kind == "boundary_prompt_injected":
        label = {"checkpoint": "检查点", "deadline_wrapup": "收尾",
                 "budget_near_limit": "预算临近"}.get(
                     data.get("prompt"), "已记录")
        return f"已注入边界提示 · {label}"
    if kind == "runtime_config":
        parts: list[str] = []
        finalize = data.get("finalize_lead_seconds")
        if finalize is not None:
            parts.append(f"收尾提示 {finalize} 秒")
        leads = data.get("checkpoint_leads_seconds")
        if leads is not None:
            parts.append(f"检查点 {len(leads)} 个")
        return ("运行配置 · " + " · ".join(parts)) if parts else "运行配置 · 已记录"
    if kind == "turn_limit":
        return f"达到轮次上限 · {data.get('limit', '未知')}"
    if kind == "answer":
        return "模型回答已完成"
    if kind.startswith("guard_"):
        return "安全检查阶段 · 已记录"
    return "未知事件 · 仅保留安全元数据"


def _project_event(event: Any) -> dict[str, Any] | None:
    if not isinstance(event, Mapping):
        return None
    seq = _number(event.get("seq"), integer=True)
    timestamp = event.get("time")
    if seq is None or type(timestamp) not in {int, float} or not math.isfinite(float(timestamp)):
        return None
    if timestamp < 0:
        return None
    kind = _safe_kind(event.get("kind"))
    data = _safe_data(kind, event.get("data"))
    turn = _number(event.get("turn"), integer=True, maximum=1_000_000_000)
    turn_id = _safe_id(event.get("turn_id", event.get("turnId")))
    task_id = _safe_id(data.get("task_id"))
    task_trace_id = _safe_id(data.get("task_trace_id"))
    generation = _number(data.get("generation"), integer=True,
                         maximum=1_000_000_000)
    return {
        "seq": seq,
        "time": float(timestamp),
        "run_id": _safe_id(event.get("run_id")),
        "turn_id": turn_id,
        "turn": turn,
        "kind": kind,
        "task_id": task_id,
        "task_trace_id": task_trace_id,
        "generation": generation,
        "level": _event_level(kind, data),
        "summary": _summary(kind, data),
        "data": data,
    }


def _no_links(path: Path) -> bool:
    """拒绝路径中可见的符号链接/目录联接；不存在的尾部由调用方判断。"""
    try:
        absolute = Path(os.path.abspath(path))
        current = Path(absolute.anchor)
        for part in absolute.parts[1:]:
            current = current / part
            if current.is_symlink():
                return False
            junction_check = getattr(current, "is_junction", None)
            if callable(junction_check) and junction_check():
                return False
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def _database_path(path: Path) -> Path | None:
    if not _no_links(path):
        return None
    try:
        resolved = path.resolve(strict=True)
        info = resolved.stat()
    except (OSError, RuntimeError, ValueError):
        return None
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_nlink", 1) > 1:
        return None
    return resolved


def _page_error(page: Mapping[str, Any]) -> str:
    reason = page.get("reason")
    if not isinstance(reason, str):
        return "运行数据库不可用"
    return {
        "journal_missing": "运行数据库不存在或尚不可用",
        "session_missing": "指定会话不存在",
        "journal_invalid": "运行数据库暂不可读",
    }.get(reason, "运行数据库不可用")


class TraceReader:
    """从运行事件账本增量读取安全投影；数据库访问通过内核只读接口完成。"""

    def __init__(self, db_path: Path, session_id: str = "", run_id: str = "") -> None:
        self.db_path = Path(db_path)
        self.session_id = session_id if isinstance(session_id, str) else ""
        self._run_id = run_id if isinstance(run_id, str) else ""
        self._cursor = 0
        self._first_page = True
        self.error = ""
        self.has_more = False

    def _request(self, *, after: int, from_start: bool,
                 run_id: str = "") -> Mapping[str, Any] | None:
        if self.session_id and not _safe_id(self.session_id):
            self.error = "会话标识格式无效"
            return None
        if run_id and not _safe_id(run_id):
            self.error = "运行标识格式无效"
            return None
        resolved = _database_path(self.db_path)
        if resolved is None:
            self.error = "运行数据库不存在、链接不受支持或不是普通文件"
            return None
        try:
            page = runtime_trace_page(
                resolved, self.session_id, after=after, limit=_PAGE_SIZE,
                run_id=run_id, from_start=from_start)
        except Exception:
            self.error = "读取运行事件失败"
            return None
        if not isinstance(page, Mapping):
            self.error = "运行数据库返回了无效页面"
            return None
        if page.get("available") is not True:
            self.error = _page_error(page)
            return page
        selected_session = page.get("session_id")
        if not self.session_id and _safe_id(selected_session):
            self.session_id = selected_session
        self.error = ""
        return page

    @staticmethod
    def _project_page(page: Mapping[str, Any], run_id: str = "") -> list[dict[str, Any]]:
        raw_events = page.get("events")
        if not isinstance(raw_events, Sequence) or isinstance(raw_events, (str, bytes)):
            return []
        projected: list[dict[str, Any]] = []
        for raw in raw_events:
            event = _project_event(raw)
            if event is None:
                continue
            if run_id and event["run_id"] != run_id:
                continue
            projected.append(event)
        projected.sort(key=lambda item: item["seq"])
        return projected

    @staticmethod
    def _page_cursor(page: Mapping[str, Any], current: int) -> int:
        value = page.get("cursor")
        cursor = _number(value, integer=True)
        return max(current, cursor) if cursor is not None else current

    def poll(self) -> list[dict[str, Any]]:
        """拉取一页新事件；失败可在数据库恢复後再次调用。"""
        selected_run = self._run_id
        page = self._request(after=self._cursor, from_start=self._first_page,
                             run_id=selected_run)
        if page is None or page.get("available") is not True:
            self.has_more = False
            return []
        events = [event for event in self._project_page(page, selected_run)
                  if event["seq"] > self._cursor]
        next_cursor = self._page_cursor(page, self._cursor)
        if page.get("has_more") is True and next_cursor <= self._cursor:
            self.error = "事件分页游标未前进，已暂停本次读取"
            self.has_more = False
            return []
        self._cursor = next_cursor
        self._first_page = self._cursor == 0
        self.has_more = page.get("has_more") is True
        return events

    def _read_all(self, *, run_id: str = "") -> list[dict[str, Any]] | None:
        after = 0
        from_start = True
        events: list[dict[str, Any]] = []
        for _ in range(_MAX_EXPORT_PAGES):
            page = self._request(after=after, from_start=from_start, run_id=run_id)
            if page is None or page.get("available") is not True:
                return None
            events.extend(self._project_page(page, run_id))
            cursor = self._page_cursor(page, after)
            if page.get("has_more") is not True:
                return events
            if cursor <= after:
                self.error = "事件分页游标未前进，已暂停本次读取"
                return None
            after = cursor
            from_start = False
        self.error = "事件数量超过单次导出的安全上限"
        return None

    def runs(self) -> list[str]:
        """返回当前会话中按首次出现顺序排列的运行标识。"""
        events = self._read_all()
        if events is None:
            return []
        result: list[str] = []
        seen: set[str] = set()
        for event in events:
            run_id = event["run_id"]
            if run_id and run_id not in seen:
                seen.add(run_id)
                result.append(run_id)
        self.error = ""
        return result

    def export(self, path: Path) -> int:
        """从首条事件导出脱敏 JSONL，只创建新普通文件，不覆盖现有目标。"""
        events = self._read_all(run_id=self._run_id)
        if events is None:
            return 0
        target = Path(path)
        if not _no_links(target):
            self.error = "导出目标路径包含链接，已拒绝写入"
            return 0
        try:
            if target.exists() or target.is_symlink():
                self.error = "导出目标已存在，未覆盖"
                return 0
            if not target.parent.is_dir():
                self.error = "导出目标必须位于现有目录"
                return 0
            lines = [json.dumps(event, ensure_ascii=False, allow_nan=False,
                                separators=(",", ":")) for event in events]
            content = "\n".join(lines) + ("\n" if lines else "")
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
            flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
            descriptor = os.open(target, flags, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(content)
        except FileExistsError:
            self.error = "导出目标已存在，未覆盖"
            return 0
        except (OSError, UnicodeError, ValueError):
            self.error = "导出文件写入失败"
            return 0
        self.error = ""
        return len(events)


def filter_events(events: Sequence[Mapping[str, Any]], query: str) -> list[dict[str, Any]]:
    """按级别、事件种类、轮次、运行、任务、代次及关键词过滤安全事件。"""
    if not isinstance(query, str) or not query.strip():
        return [dict(event) for event in events if isinstance(event, Mapping)]
    filters: dict[str, str] = {}
    terms: list[str] = []
    for token in query.split():
        if ":" not in token:
            terms.append(token.casefold())
            continue
        key, value = token.split(":", 1)
        key = key.casefold()
        if key == "level":
            normalized = _LEVEL_NAMES.get(value.casefold())
            filters["level"] = normalized or "__invalid__"
        elif key in {"kind", "turn", "run", "task", "generation"} and value:
            filters[key] = value.casefold() if key == "kind" else value
        else:
            terms.append(token.casefold())

    def task_scope_matches(event: Mapping[str, Any]) -> bool:
        if "task" in filters:
            task_prefix = filters["task"]
            if not (str(event.get("task_id", "")).startswith(task_prefix)
                    or str(event.get("task_trace_id", "")).startswith(task_prefix)):
                return False
        if ("generation" in filters
                and str(event.get("generation")) != filters["generation"]):
            return False
        return True

    linked_runs: set[str] = set()
    if "task" in filters or "generation" in filters:
        for event in events:
            if not isinstance(event, Mapping) or not task_scope_matches(event):
                continue
            run_id = str(event.get("run_id", ""))
            if run_id:
                linked_runs.add(run_id)
            data = event.get("data")
            source_run_id = _safe_id(data.get("source_run_id")) if isinstance(
                data, Mapping) else ""
            if source_run_id:
                linked_runs.add(source_run_id)

    result: list[dict[str, Any]] = []
    for event in events:
        if not isinstance(event, Mapping):
            continue
        if (("task" in filters or "generation" in filters)
                and not task_scope_matches(event)
                and str(event.get("run_id", "")) not in linked_runs):
            continue
        if "level" in filters and str(event.get("level", "")).upper() != filters["level"]:
            continue
        if "kind" in filters and filters["kind"] not in str(event.get("kind", "")).casefold():
            continue
        if "turn" in filters and str(event.get("turn")) != filters["turn"]:
            continue
        if "run" in filters and not str(event.get("run_id", "")).startswith(filters["run"]):
            continue
        searchable = " ".join((
            str(event.get("kind", "")), str(event.get("level", "")),
            str(event.get("summary", "")), str(event.get("run_id", "")),
            str(event.get("turn", "")), str(event.get("task_id", "")),
            str(event.get("task_trace_id", "")), str(event.get("generation", "")),
            json.dumps(event.get("data", {}),
                                                     ensure_ascii=False, default=str),
        )).casefold()
        if all(term in searchable for term in terms):
            result.append(dict(event))
    return result


def _last_data(events: Sequence[Mapping[str, Any]], kinds: set[str]) -> Mapping[str, Any]:
    for event in reversed(events):
        if isinstance(event, Mapping) and event.get("kind") in kinds:
            data = event.get("data")
            if isinstance(data, Mapping):
                return data
    return {}


def _display(value: Any) -> str:
    if type(value) not in {int, float} or not math.isfinite(float(value)):
        return "未知"
    return str(value)


def panel_text(events: Sequence[Mapping[str, Any]], panel: str) -> str:
    """汇总当前事件页的上下文或预算实测值，缺失指标显示“未知”。"""
    safe_events = [event for event in events if isinstance(event, Mapping)]
    if panel == "context":
        request = _last_data(safe_events, {"model_started"})
        compact = _last_data(safe_events, {"context_compacted"})
        completed = _last_data(safe_events, {"model_completed", "run_summary"})
        metrics = completed.get("metrics") if isinstance(completed.get("metrics"), Mapping) else {}
        cache_read = completed.get("cache_read_tokens", metrics.get("cache_read_tokens"))
        cache_rate = completed.get("cache_hit_rate", metrics.get("cache_hit_rate"))
        trigger = compact.get("trigger")
        trigger_zh = {"auto": "自动", "micro": "微压缩", "overflow": "窗口溢出",
                      "manual": "手动", "budget": "预算"}.get(trigger, "未知")
        return "\n".join((
            "上下文",
            f"最近请求估算：{_display(request.get('estimated_request_tokens'))} tokens",
            f"上下文窗口：{_display(request.get('context_window_tokens', compact.get('context_window_tokens')))} tokens",
            f"最近压缩：{trigger_zh}；消息数 {_display(compact.get('original_message_count'))} → {_display(compact.get('compacted_message_count'))}",
            f"缓存读取：{_display(cache_read)} tokens；命中率 {_display(cache_rate)}",
        ))
    if panel == "budget":
        snapshot = _last_data(safe_events, {"budget_snapshot"})
        summary = _last_data(safe_events, {"run_summary"})
        warning = _last_data(safe_events, {"budget_warn"})

        used = snapshot.get("accounted_model_tokens", snapshot.get("tokens_used",
                              summary.get("accounted_model_tokens")))
        attempts = snapshot.get("attempts_used", snapshot.get(
            "request_attempts", summary.get("request_attempts")))
        attempt_limit = snapshot.get("max_request_attempts", snapshot.get(
            "max_attempts", summary.get("max_request_attempts")))
        token_limit = snapshot.get("max_model_tokens", snapshot.get(
            "max_tokens", summary.get("max_model_tokens")))
        phase = _BUDGET_PHASE_ZH.get(snapshot.get("phase"), "未知")
        input_tokens = summary.get("input_tokens", snapshot.get("input_tokens"))
        output_tokens = summary.get("output_tokens", snapshot.get("output_tokens"))
        return "\n".join((
            "预算",
            f"快照阶段：{phase}",
            f"模型 token：{_display(used)} / {_display(token_limit)}",
            f"请求次数：{_display(attempts)} / {_display(attempt_limit)}",
            f"剩余请求次数：{_display(snapshot.get('attempts_remaining'))}",
            f"token 剩余：{_display(snapshot.get('tokens_remaining'))}",
            f"预留 token：{_display(snapshot.get('tokens_reserved'))}",
            f"输入/输出累计：{_display(input_tokens)} / {_display(output_tokens)} tokens",
            f"最近预警占用：{_display(warning.get('occupancy'))}%",
        ))
    return "未知面板"


__all__ = ["TraceReader", "clean_text", "filter_events", "panel_text"]
