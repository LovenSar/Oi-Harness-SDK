"""Read-only projection of one CTF Router worker for the web console."""
from __future__ import annotations

import json
import math
import re
import time
from typing import Any

from .. import local_chat_router as router_console
from .worker_slots import project_worker_slots

ROUTER_PREFIX = "router:"
_WORKER_ID = re.compile(r"worker-(?:[1-9]|[1-5][0-9]|6[0-4])\Z")
_SAFE_TOKEN = re.compile(r"[A-Za-z0-9_.:/-]{1,64}\Z")
_MAX_NUMBER = 1_000_000_000_000
_CONTENT_LIMIT = 6000
_THINK_LIMIT = 3000
_TEXT_LIMIT = 4000
_ARGS_LIMIT = 400
_OUTPUT_LIMIT = 800
_ERROR_LIMIT = 500
_LOG_LIMIT = 80
_LOG_TEXT_LIMIT = 600
_LIVE_STATES = frozenset({"running", "scouting", "starting", "local", "leased"})
_DIAGNOSTIC_KINDS = frozenset({
    "runtime_error", "model_blocked", "empty_response", "context_window_exceeded",
    "budget_exceeded", "guard_stop", "turn_limit", "tool_hook_error",
})
_STAT_INT_FIELDS = (
    "attempts", "commands", "command_failures", "retries", "model_calls",
    "tool_calls", "input_tokens", "output_tokens", "compressions",
    "context_window_tokens", "context_peak_tokens", "estimated_request_tokens",
)
_METRIC_FIELDS = (
    "cache_read_tokens", "cache_write_tokens", "reasoning_tokens",
    "input_tokens", "output_tokens", "ttft_seconds",
)


def _number(value: Any, *, integer: bool = False) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or not 0 <= number <= _MAX_NUMBER:
        return None
    return int(number) if integer else round(number, 6)


def _text(value: Any, limit: int) -> str:
    if value is None:
        return ""
    return str(value)[:limit]


def _json_text(value: Any, limit: int) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value[:limit]
    try:
        return json.dumps(value, ensure_ascii=False, default=str)[:limit]
    except (TypeError, ValueError):
        return str(value)[:limit]


def _token(value: Any, default: str = "") -> str:
    text = str(value or "").strip()
    return text if _SAFE_TOKEN.fullmatch(text) else default


def is_router_target(selected: Any) -> bool:
    return str(selected or "").startswith(ROUTER_PREFIX)


def selection_worker_id(selected: Any) -> str | None:
    raw = str(selected or "")
    if not raw.startswith(ROUTER_PREFIX):
        return None
    worker_id = raw[len(ROUTER_PREFIX):]
    return worker_id if _WORKER_ID.fullmatch(worker_id) else None


def _project_slot(detail: dict[str, Any]) -> dict[str, Any] | None:
    worker = detail.get("worker")
    if not isinstance(worker, dict):
        return None
    view = project_worker_slots({"running": True, "workers": [worker]})
    workers = view.get("workers")
    return workers[0] if isinstance(workers, list) and workers else None


def _project_conversation(detail: dict[str, Any]) -> list[dict[str, Any]]:
    raw_rows = detail.get("conversation")
    if not isinstance(raw_rows, list):
        return []
    rows: list[dict[str, Any]] = []
    for raw in raw_rows[-160:]:
        if not isinstance(raw, dict):
            continue
        role = str(raw.get("role") or "unknown")
        if role not in {"user", "assistant", "system", "tool", "developer"}:
            role = "unknown"
        content = _text(raw.get("content"), _CONTENT_LIMIT)
        rows.append({
            "role": role,
            "content": content,
            "chars": len(content),
            "truncated": False,
            "thinking": "",
            "tools": [],
        })
    return rows


def _project_logs(events: list[Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for event in events[-_LOG_LIMIT:]:
        if not isinstance(event, dict):
            continue
        rows.append({
            "kind": _token(event.get("kind"), "event"),
            "at": _number(event.get("time")),
            "turn": _number(event.get("turn"), integer=True),
            "payload": _text(event.get("summary"), _LOG_TEXT_LIMIT),
        })
    return rows


def _project_stats(raw_stats: Any) -> dict[str, int | float]:
    if not isinstance(raw_stats, dict):
        return {}
    stats: dict[str, int | float] = {}
    for field in _STAT_INT_FIELDS:
        value = _number(raw_stats.get(field), integer=True)
        if value is not None:
            stats[field] = value
    ttft = _number(raw_stats.get("ttft_seconds"))
    if ttft is not None:
        stats["ttft_seconds"] = ttft
    return stats


def _session_state(slot: dict[str, Any], detail: dict[str, Any],
                   conversation: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "session_id": slot["worker_id"],
        "kind": "router-worker",
        "status": slot["state"],
        "child_id": slot["worker_id"],
        "parent": "router",
        "created_at": None,
        "updated_at": None,
        "messages": len(conversation),
        "router_worker": {
            "worker_id": slot["worker_id"],
            "state": slot["state"],
            "role": slot["role"],
            "challenge_code": slot["challenge_code"],
            "intent_id": slot["intent_id"],
            "alive": slot["alive"],
            "pid": slot["pid"],
            "elapsed_seconds": slot["elapsed_seconds"],
            "work_seconds": slot["work_seconds"],
            "context_tokens": slot["context_tokens"],
            "summary": slot["summary"],
        },
        "stats": _project_stats(detail.get("stats")),
    }


def _target(slot: dict[str, Any]) -> dict[str, Any]:
    seconds = slot["elapsed_seconds"]
    if not seconds:
        seconds = slot["work_seconds"]
    return {
        "name": slot["worker_id"],
        "role": "router-worker",
        "child_id": "",
        "status": slot["state"],
        "seconds": seconds,
    }


def snapshot(selected: Any, *, web_nodes: list[dict[str, Any]] | None = None
             ) -> dict[str, Any]:
    """Return the same target/view shape used by native web workers."""
    nodes = [dict(node) for node in (web_nodes or []) if isinstance(node, dict)]
    worker_id = selection_worker_id(selected)
    if worker_id is None:
        return {"state": "not_found", "reason": "invalid_worker_id", "nodes": nodes}
    try:
        detail = router_console.worker_detail(worker_id, limit=120)
    except Exception:
        return {"state": "unavailable", "reason": "worker_read_failed", "nodes": nodes}
    if not isinstance(detail, dict) or not detail.get("available"):
        reason = _token(detail.get("reason") if isinstance(detail, dict) else "",
                        "worker_unavailable")
        state = "not_found" if reason == "worker_not_found" else "unavailable"
        return {"state": state, "reason": reason, "nodes": nodes}
    slot = _project_slot(detail)
    if slot is None:
        return {"state": "unavailable", "reason": "worker_invalid", "nodes": nodes}
    try:
        trace = router_console.worker_trace_page(worker_id, 0, 500)
    except Exception:
        trace = {}
    events = trace.get("events") if isinstance(trace, dict) else []
    if not isinstance(events, list):
        events = []
    conversation = _project_conversation(detail)
    return {
        "state": "ok",
        "nodes": nodes,
        "selected": ROUTER_PREFIX + worker_id,
        "target": _target(slot),
        "conversation": conversation,
        "session": _session_state(slot, detail, conversation),
        "logs": _project_logs(events),
    }


def _new_run(run_id: str) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "status": "unknown",
        "started_at": None,
        "ended_at": None,
        "stop_reason": "",
        "summary": {},
        "metrics": {},
        "turns": [],
        "_turns": {},
    }


def _new_turn(turn_number: int) -> dict[str, Any]:
    return {
        "turn": turn_number,
        "model_status": "unknown",
        "model_duration_seconds": None,
        "input_tokens": None,
        "output_tokens": None,
        "ttft_seconds": None,
        "finish_reason": "",
        "estimated_request_tokens": None,
        "request_attempts": None,
        "model_metrics": {},
        "model_reasoning": "",
        "model_text": "",
        "tools": [],
        "agents": [],
    }


def _turn_for(run: dict[str, Any], raw_turn: Any) -> dict[str, Any]:
    turn_number = _number(raw_turn, integer=True)
    if turn_number is None or turn_number > 1_000_000:
        turn_number = 0
    key = str(turn_number)
    turn = run["_turns"].get(key)
    if turn is None:
        turn = _new_turn(turn_number)
        run["_turns"][key] = turn
    return turn


def _bounded_metrics(raw: Any) -> dict[str, int | float]:
    if not isinstance(raw, dict):
        return {}
    result: dict[str, int | float] = {}
    for field in _METRIC_FIELDS:
        value = _number(raw.get(field))
        if value is not None:
            result[field] = value
    return result


def _apply_tool_started(run: dict[str, Any], turn: dict[str, Any],
                        data: dict[str, Any], at: float | None,
                        calls: dict[tuple[str, str], dict[str, Any]]) -> None:
    call_id = _text(data.get("call_id") or data.get("name") or "tool", 80)
    tool = {
        "call_id": call_id,
        "name": _token(data.get("name"), "tool"),
        "state": "running",
        "status": "running",
        "error": "",
        "side_effect_unknown": False,
        "arguments_preview": _json_text(data.get("arguments"), _ARGS_LIMIT),
        "output_preview": "",
        "duration_seconds": None,
        "started_at": at,
        "completed_at": None,
        "_started_at": at,
    }
    calls[(run["run_id"], call_id)] = tool
    turn["tools"].append(tool)


def _apply_tool_completed(run: dict[str, Any], turn: dict[str, Any],
                          data: dict[str, Any], at: float | None,
                          calls: dict[tuple[str, str], dict[str, Any]]) -> None:
    call_id = _text(data.get("call_id") or data.get("name") or "tool", 80)
    tool = calls.get((run["run_id"], call_id))
    if tool is None:
        _apply_tool_started(run, turn, {**data, "call_id": call_id}, at, calls)
        tool = turn["tools"][-1]
    status = _token(data.get("status"), "completed")
    tool["state"] = status
    tool["status"] = status
    tool["name"] = _token(data.get("name"), tool["name"])
    tool["error"] = _text(data.get("error"), _ERROR_LIMIT)
    tool["side_effect_unknown"] = bool(data.get("side_effect_unknown"))
    tool["output_preview"] = _text(
        data.get("output_preview") or data.get("output"), _OUTPUT_LIMIT)
    if data.get("arguments") is not None:
        tool["arguments_preview"] = _json_text(data.get("arguments"), _ARGS_LIMIT)
    duration = _number(data.get("duration_seconds"))
    started = tool.get("_started_at")
    if duration is None and at is not None and started is not None:
        duration = round(max(0.0, at - started), 6)
    tool["duration_seconds"] = duration
    tool["completed_at"] = at


def _trajectory_from_trace(worker_id: str, trace: dict[str, Any]) -> dict[str, Any]:
    events = trace.get("events")
    events = [item for item in events if isinstance(item, dict)] if isinstance(events, list) else []
    runs: dict[str, dict[str, Any]] = {}
    calls: dict[tuple[str, str], dict[str, Any]] = {}
    diagnostics: list[dict[str, Any]] = []
    for event in events:
        kind = str(event.get("kind") or "")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        run_id = _text(event.get("run_id") or worker_id, 80)
        run = runs.setdefault(run_id, _new_run(run_id))
        at = _number(event.get("time"))
        if at is not None:
            if run["started_at"] is None or at < run["started_at"]:
                run["started_at"] = at
        if kind in {"run_finished", "run_summary"}:
            status = _token(data.get("status"))
            if status:
                run["status"] = status
            if at is not None:
                run["ended_at"] = max(run["ended_at"] or at, at)
            if data.get("stop_reason"):
                run["stop_reason"] = _text(data.get("stop_reason"), 120)
            integer_fields = {"input_tokens", "output_tokens", "turns", "tool_calls"}
            for field in ("duration_seconds", *integer_fields):
                value = _number(data.get(field), integer=field in integer_fields)
                if value is not None:
                    run["summary"][field] = value
            continue
        if kind in _DIAGNOSTIC_KINDS:
            severity = ("error" if kind in {
                "runtime_error", "model_blocked", "turn_limit",
            } else "warn")
            diagnostics.append({
                "severity": severity,
                "category": _token(kind, "event"),
                "title": _text(event.get("summary"), 300),
            })
            continue
        if kind not in {"model_started", "model_completed", "tool_started", "tool_completed"}:
            continue
        turn = _turn_for(run, event.get("turn"))
        if kind == "model_started":
            turn["model_status"] = "running"
            estimated = _number(data.get("estimated_request_tokens"), integer=True)
            if estimated is not None:
                turn["estimated_request_tokens"] = estimated
        elif kind == "model_completed":
            blocked = bool(data.get("blocked")) or bool(data.get("error"))
            turn["model_status"] = "failed" if blocked else "completed"
            duration = _number(data.get("duration_seconds"))
            if duration is not None:
                turn["model_duration_seconds"] = duration
            input_tokens = _number(data.get("input_tokens"), integer=True)
            output_tokens = _number(data.get("output_tokens"), integer=True)
            if input_tokens is not None:
                turn["input_tokens"] = input_tokens
            if output_tokens is not None:
                turn["output_tokens"] = output_tokens
            metrics = _bounded_metrics(data.get("metrics"))
            turn["model_metrics"] = metrics
            ttft = _number(data.get("ttft_seconds"))
            if ttft is None:
                ttft = metrics.get("ttft_seconds")
            if ttft is not None:
                turn["ttft_seconds"] = ttft
            if data.get("finish_reason"):
                turn["finish_reason"] = _token(data.get("finish_reason"))
            turn["request_attempts"] = _number(
                data.get("request_attempts"), integer=True)
            turn["model_reasoning"] = _text(data.get("reasoning"), _THINK_LIMIT)
            turn["model_text"] = _text(data.get("text"), _TEXT_LIMIT)
        elif kind == "tool_started":
            _apply_tool_started(run, turn, data, at, calls)
        else:
            _apply_tool_completed(run, turn, data, at, calls)

    output_runs: list[dict[str, Any]] = []
    worker_state = _token(trace.get("worker_state"), "unknown")
    active = worker_state in _LIVE_STATES
    for run in sorted(runs.values(), key=lambda item: item.get("started_at") or 0):
        turn_map = run.pop("_turns")
        turns = sorted(turn_map.values(), key=lambda item: item.get("turn", 0))
        for turn in turns:
            for tool in turn["tools"]:
                tool.pop("_started_at", None)
        run["turns"] = turns
        started = run.get("started_at")
        ended = run.get("ended_at")
        if started is not None and ("duration_seconds" not in run["summary"]):
            finish = ended if ended is not None else (time.time() if active else None)
            if finish is not None:
                run["summary"]["duration_seconds"] = round(
                    max(0.0, finish - started), 3)
        if run["status"] == "unknown" and worker_state != "unknown":
            run["status"] = worker_state
        output_runs.append(run)
    return {
        "available": True,
        "worker_id": worker_id,
        "worker_state": worker_state,
        "session_id": _text(trace.get("session_id"), 120),
        "generated_at": time.time(),
        "active": active,
        "runs": output_runs,
        "diagnostics": diagnostics[-30:],
    }


def trajectory(selected: Any) -> dict[str, Any]:
    worker_id = selection_worker_id(selected)
    if worker_id is None:
        return {"available": False, "reason": "invalid_worker_id", "runs": []}
    try:
        trace = router_console.worker_trace_page(worker_id, 0, 1000)
    except Exception:
        return {"available": False, "reason": "worker_trace_failed", "runs": []}
    if not isinstance(trace, dict) or not trace.get("available"):
        reason = _token(trace.get("reason") if isinstance(trace, dict) else "",
                        "worker_trace_unavailable")
        return {"available": False, "reason": reason, "runs": []}
    return _trajectory_from_trace(worker_id, trace)


__all__ = [
    "is_router_target",
    "selection_worker_id",
    "snapshot",
    "trajectory",
]
