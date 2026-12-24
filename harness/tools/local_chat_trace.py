"""Read-only session transcript and trajectory projections over the runtime journal.

The trajectory keeps a reserved ``agents`` list per turn. A future runtime can
emit these event kinds and the panel will show them without a UI change:

- ``subagent_started`` payload: ``{"agent_id", "name"}``
- ``subagent_note`` payload: ``{"agent_id", "text"}``
- ``subagent_completed`` payload: ``{"agent_id", "status", "summary"}``

Events are grouped by the runtime ``turn_id`` they carry.  The projection also
derives frontend-renderable ``diagnostics`` and ``metrics`` from the probe
events emitted by ``oi_core.observability.probes``.  Diagnostics are
advisory: they describe what the journal recorded and never stop a run.
"""
from __future__ import annotations

import json
import math
import time

from oi_core.observability.skill_projection import attach_skills

MAX_TRANSCRIPT_EVENTS = 4000
TRANSCRIPT_PAGE = 500
OUTPUT_PREVIEW = 400
ARGUMENTS_PREVIEW = 300
MAX_DIAGNOSTICS = 1000
NEAR_CONTEXT_RATIO = 0.8
COMPACTION_GROWTH_MESSAGES = 40
COMPACTION_GROWTH_FACTOR = 3

SUBAGENT_EVENTS = {"subagent_started", "subagent_note", "subagent_completed"}


def _preview(text: str, limit: int) -> str:
    text = str(text or "")
    if len(text) <= limit:
        return text
    return text[:limit] + f"… (+{len(text) - limit} chars)"


def _numeric(value):
    return value if type(value) in (int, float) else None


def _rounded(value, digits: int = 3):
    number = _numeric(value)
    return round(float(number), digits) if number is not None else None


def _mean(values):
    numbers = [float(item) for item in values if _numeric(item) is not None]
    return round(sum(numbers) / len(numbers), 3) if numbers else None


def _sum_present(values):
    numbers = []
    for item in values:
        number = _numeric(item)
        if number is not None:
            numbers.append(number)
    return sum(numbers) if numbers else None


def _percentile(values, fraction: float):
    """Linear-interpolation percentile; an empty sample returns ``None``."""
    numbers = sorted(float(item) for item in values if _numeric(item) is not None)
    if not numbers:
        return None
    if len(numbers) == 1:
        return round(numbers[0], 3)
    position = (len(numbers) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return round(numbers[lower], 3)
    weight = position - lower
    return round(numbers[lower] * (1 - weight) + numbers[upper] * weight, 3)


def session_summary(store, session_id: str) -> dict | None:
    for item in store.list_sessions(1000):
        if item["session_id"] == session_id:
            return item
    return None


def session_transcript(store, session_id: str,
                       max_events: int = MAX_TRANSCRIPT_EVENTS) -> dict:
    """Return the persisted UI transcript for one session, read-only."""
    if store.get_session(session_id) is None:
        raise KeyError(session_id)
    events: list[dict] = []
    cursor = 0
    truncated = False
    while True:
        remaining = max_events - len(events)
        if remaining <= 0:
            truncated = True
            break
        page = store.ui_events_after(
            session_id, cursor, limit=min(TRANSCRIPT_PAGE, remaining))
        events.extend(page["events"])
        cursor = page["cursor"]
        if not page["has_more"]:
            break
    payload = {"session_id": session_id, "events": events, "truncated": truncated,
               "runtime_events": len(store.list_events(session_id))}
    if not events:
        payload["messages"] = store.load_messages(session_id)
    return payload


def _new_turn(run_id: str, turn_id: str, turn, started_at) -> dict:
    return {"run_id": run_id, "turn_id": turn_id, "turn": turn,
            "started_at": started_at, "ended_at": None,
            "input_tokens": None, "output_tokens": None,
            "request_attempts": None, "tool_calls": 0,
            "model_status": "running", "tools": [], "agents": [],
            "model_duration_seconds": None, "ttft_seconds": None,
            "finish_reason": "", "estimated_request_tokens": None,
            "context_window_tokens": None, "message_count": None,
            "message_chars": None, "tool_result_count": None,
            "system_sha256": "", "compacted": False, "compaction": {},
            "model_metrics": {}, "tool_duration_seconds": 0.0}


def _turn_key(event: dict) -> tuple[str, str]:
    return str(event.get("run_id") or ""), str(event.get("turn_id") or "")


def _detail(payload: dict, keys=None, limit: int = 600) -> str:
    data = ({key: payload.get(key) for key in keys if key in payload}
            if keys is not None else dict(payload))
    try:
        text = json.dumps(data, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(data)
    return _preview(text, limit)


def _diagnostic(event: dict, severity: str, category: str, title: str,
                detail: str = "") -> dict:
    payload = event.get("payload") or {}
    return {"sequence": event.get("sequence"),
            "run_id": str(event.get("run_id") or ""),
            "turn_id": str(event.get("turn_id") or ""),
            "call_id": str(payload.get("call_id") or ""),
            "at": event.get("created_at"),
            "severity": severity,
            "category": category,
            "title": str(title or "")[:200],
            "detail": str(detail or "")[:1000]}


def _compaction_diagnostics(event: dict, payload: dict) -> list[dict]:
    trigger = str(payload.get("trigger") or "")
    tokens = _numeric(payload.get("original_estimated_request_tokens"))
    window = _numeric(payload.get("context_window_tokens"))
    original_chars = _numeric(payload.get("original_chars"))
    compacted_chars = _numeric(payload.get("compacted_chars"))
    original_count = _numeric(payload.get("original_message_count"))
    compacted_count = _numeric(payload.get("compacted_message_count"))
    near_limit = (tokens is not None and window is not None and window > 0
                  and tokens >= window * NEAR_CONTEXT_RATIO)
    big_reduction = (original_chars is not None and compacted_chars is not None
                     and original_chars > 0
                     and compacted_chars < original_chars * 0.5)
    big_growth = (original_count is not None
                  and original_count >= COMPACTION_GROWTH_MESSAGES
                  and (compacted_count is None or original_count >=
                       COMPACTION_GROWTH_FACTOR * max(1, compacted_count)))
    # Micro compaction clears a few old tool results on most turns.  It stays
    # visible in turn.compaction, but only a heavy fold earns a diagnostic.
    if trigger == "micro" and not (near_limit or big_reduction):
        return []
    severity = "warn" if (near_limit or big_reduction or big_growth) else "info"
    return [_diagnostic(event, severity, "context",
                        f"context compacted ({trigger or 'unknown'})",
                        _detail(payload))]


def _tool_completed_diagnostics(event: dict, payload: dict) -> list[dict]:
    result = []
    label = str(payload.get("name") or payload.get("call_id") or "")
    status = str(payload.get("status") or "")
    if payload.get("side_effect_unknown"):
        result.append(_diagnostic(event, "error", "tool",
                                  f"tool side effect unknown: {label}",
                                  _detail(payload)))
    elif status in {"failed", "unknown"}:
        result.append(_diagnostic(event, "warn", "tool",
                                  f"tool {status}: {label}", _detail(payload)))
    if str(payload.get("artifact_uri") or ""):
        result.append(_diagnostic(
            event, "warn", "tool", "工具输出已落盘，模型只看到截断预览",
            _detail(payload, ("artifact_uri", "output_chars"))))
    return result


def _model_completed_diagnostics(event: dict, payload: dict) -> list[dict]:
    result = []
    attempts = _numeric(payload.get("request_attempts"))
    if attempts is not None and attempts > 1:
        result.append(_diagnostic(
            event, "warn", "model", f"model request retried ({int(attempts)} attempts)",
            _detail(payload, ("request_attempts", "total_request_attempts"))))
    if str(payload.get("finish_reason") or "") == "length":
        result.append(_diagnostic(
            event, "warn", "model", "model response truncated (finish_reason=length)",
            _detail(payload, ("finish_reason", "output_tokens"))))
    metrics = payload.get("metrics")
    parse = metrics.get("parse") if isinstance(metrics, dict) else None
    if isinstance(parse, dict):
        if parse.get("repaired") is True:
            result.append(_diagnostic(event, "warn", "parse",
                                      "工具 JSON 经过修复才解析成功",
                                      _detail(parse)))
        if (type(parse.get("tool_calls")) is int and parse.get("tool_calls") == 0
                and str(parse.get("mode") or "") == "none"):
            result.append(_diagnostic(event, "warn", "parse",
                                      "模型回复未解析出工具调用", _detail(parse)))
    return result


def _ctf_action_diagnostics(event: dict, payload: dict) -> list[dict]:
    action = str(payload.get("action") or "")
    challenge = str(payload.get("challenge") or "")
    label = f"{action} {challenge}".strip() or "action"
    detail = _detail(payload, ("action", "challenge", "ok", "response_code",
                               "message", "duplicate", "invalid_state",
                               "submitted_flag", "score"))
    if payload.get("invalid_state"):
        return [_diagnostic(event, "error", "ctf",
                            f"CTF action reached an invalid state: {label}", detail)]
    if payload.get("duplicate"):
        return [_diagnostic(event, "warn", "ctf",
                            f"CTF action was duplicated: {label}", detail)]
    if action == "submit" and payload.get("ok") is True:
        return [_diagnostic(event, "info", "ctf",
                            f"CTF flag submitted: {challenge or 'challenge'}", detail)]
    return []


def _authorization_diagnostics(event: dict, payload: dict) -> list[dict]:
    action = str(payload.get("action") or "")
    detail = _detail(payload, ("rule_id", "reason", "name", "call_id",
                               "policy_version", "required_capabilities"))
    if action == "deny":
        return [_diagnostic(event, "error", "policy",
                            "工具调用被策略拒绝", detail)]
    if action == "require_approval":
        return [_diagnostic(event, "warn", "policy",
                            "工具调用需要人工批准", detail)]
    return []


def _event_diagnostics(event: dict, payload: dict) -> list[dict]:
    kind = str(event.get("kind") or "")
    if kind == "guard_reflection":
        title = (payload.get("reason") or payload.get("message")
                 or "guard requested a reflection")
        return [_diagnostic(event, "warn", "guard", title, _detail(payload))]
    if kind == "guard_stop":
        title = (payload.get("reason") or payload.get("stop_reason")
                 or "guard stopped the run")
        return [_diagnostic(event, "error", "guard", title, _detail(payload))]
    if kind == "guard_observation":
        reason = str(payload.get("reason") or "").strip()
        no_progress = _numeric(payload.get("no_progress"))
        if reason:
            return [_diagnostic(event, "info", "guard", reason, _detail(payload))]
        if no_progress is not None and no_progress >= 10:
            return [_diagnostic(event, "info", "guard",
                                f"no progress for {int(no_progress)} tool steps",
                                _detail(payload))]
        return []
    if kind == "runtime_error":
        error = str(payload.get("error") or "")
        return [_diagnostic(event, "error", str(payload.get("category") or "runtime"),
                            error[:120] or "runtime error", error or _detail(payload))]
    if kind == "context_window_exceeded":
        return [_diagnostic(event, "error", "context",
                            "context window exceeded", _detail(payload))]
    if kind == "context_compacted":
        return _compaction_diagnostics(event, payload)
    if kind == "budget_exceeded":
        return [_diagnostic(event, "error", "budget",
                            f"budget exceeded: {payload.get('budget') or 'unknown'}",
                            _detail(payload))]
    if kind == "needs_reconciliation":
        return [_diagnostic(event, "error", "tool",
                            "tool side effect needs reconciliation", _detail(payload))]
    if kind == "run_stopped":
        return [_diagnostic(event, "warn", "run",
                            f"run stopped: {payload.get('reason') or 'unknown'}",
                            _detail(payload))]
    if kind == "turn_limit":
        return [_diagnostic(event, "warn", "run",
                            f"model turn limit reached ({payload.get('limit')})",
                            _detail(payload))]
    if kind == "tool_completed":
        return _tool_completed_diagnostics(event, payload)
    if kind == "model_completed":
        return _model_completed_diagnostics(event, payload)
    if kind in {"model_blocked", "empty_response"}:
        title = ("model provider blocked the response" if kind == "model_blocked"
                 else "model returned an empty response")
        return [_diagnostic(event, "error", "model", title, _detail(payload))]
    if kind == "ctf_action":
        return _ctf_action_diagnostics(event, payload)
    if kind in {"tool_authorization", "tool_authorization_rechecked"}:
        return _authorization_diagnostics(event, payload)
    if kind == "run_summary":
        status = str(payload.get("status") or "")
        if status and status != "completed":
            return [_diagnostic(event, "warn", "run",
                                f"run ended with status {status}", _detail(payload))]
    return []


def _metrics_payload(values: dict, samples: dict) -> dict:
    ttft_samples = samples.get("ttft") or []
    average = _numeric(values.get("ttft_seconds_avg"))
    if average is None:
        average = _mean(ttft_samples)
    p50 = _percentile(ttft_samples, 0.5)
    if p50 is None and average is not None:
        p50 = _rounded(average)

    def count(key):
        value = _numeric(values.get(key))
        return int(value) if value is not None else 0

    def optional_count(key):
        value = _numeric(values.get(key))
        return int(value) if value is not None else None

    return {
        "duration_seconds": _rounded(values.get("duration_seconds")),
        "model_seconds": _rounded(values.get("model_seconds")),
        "tool_seconds": _rounded(values.get("tool_seconds")),
        "ttft_seconds_avg": _rounded(average),
        "ttft_seconds_p50": p50,
        "model_seconds_p50": _percentile(samples.get("model") or [], 0.5),
        "model_seconds_p95": _percentile(samples.get("model") or [], 0.95),
        "tool_seconds_p50": _percentile(samples.get("tool") or [], 0.5),
        "tool_seconds_p95": _percentile(samples.get("tool") or [], 0.95),
        "input_tokens": optional_count("input_tokens"),
        "output_tokens": optional_count("output_tokens"),
        "request_attempts": count("request_attempts"),
        "tool_calls": count("tool_calls"),
        "turns": count("turns"),
        "compactions": count("compactions"),
        "errors": count("errors"),
        "diagnostics": count("diagnostics"),
    }


def _run_metrics(summary: dict, run_record: dict, run_turns: list[dict],
                 compaction_events: int, diagnostics: list[dict],
                 samples: dict, completed_tools: int) -> dict:
    def summarized(key):
        value = summary.get(key)
        return value if type(value) in (int, float) else None

    duration = summarized("duration_seconds")
    if duration is None:
        started = _numeric(run_record.get("started_at"))
        ended = _numeric(run_record.get("ended_at"))
        if started is not None and ended is not None:
            duration = max(0.0, ended - started)
    model_seconds = summarized("model_seconds")
    if model_seconds is None:
        model_seconds = _sum_present(turn["model_duration_seconds"]
                                     for turn in run_turns)
    tool_seconds = summarized("tool_seconds")
    if tool_seconds is None:
        tool_seconds = _sum_present(turn["tool_duration_seconds"]
                                    for turn in run_turns)
    input_tokens = summarized("input_tokens")
    if input_tokens is None:
        input_tokens = _sum_present(turn["input_tokens"] for turn in run_turns)
    output_tokens = summarized("output_tokens")
    if output_tokens is None:
        output_tokens = _sum_present(turn["output_tokens"] for turn in run_turns)
    request_attempts = summarized("request_attempts")
    if request_attempts is None:
        request_attempts = _sum_present(turn["request_attempts"] for turn in run_turns)
    tool_calls = summarized("tool_calls")
    if tool_calls is None:
        tool_calls = sum(len(turn["tools"]) for turn in run_turns) or completed_tools
    turns = summarized("turns")
    if turns is None:
        turns = len(run_turns)
    compactions = summarized("compactions")
    if compactions is None:
        compactions = compaction_events
    return _metrics_payload({
        "duration_seconds": duration,
        "model_seconds": model_seconds,
        "tool_seconds": tool_seconds,
        "ttft_seconds_avg": summarized("ttft_seconds_avg"),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "request_attempts": request_attempts,
        "tool_calls": tool_calls,
        "turns": turns,
        "compactions": compactions,
        "errors": sum(1 for item in diagnostics if item["severity"] == "error"),
        "diagnostics": len(diagnostics),
    }, samples)


def _session_metrics(run_metrics: list[dict], samples: dict,
                     diagnostics: list[dict]) -> dict:
    def total(key):
        return _sum_present(item.get(key) for item in run_metrics)

    def count(key):
        return sum(int(_numeric(item.get(key)) or 0) for item in run_metrics)

    average = (_mean(samples.get("ttft") or [])
               if samples.get("ttft")
               else _mean(item.get("ttft_seconds_avg") for item in run_metrics))
    return _metrics_payload({
        "duration_seconds": total("duration_seconds"),
        "model_seconds": total("model_seconds"),
        "tool_seconds": total("tool_seconds"),
        "ttft_seconds_avg": average,
        "input_tokens": total("input_tokens"),
        "output_tokens": total("output_tokens"),
        "request_attempts": count("request_attempts"),
        "tool_calls": count("tool_calls"),
        "turns": count("turns"),
        "compactions": count("compactions"),
        "errors": sum(1 for item in diagnostics if item["severity"] == "error"),
        "diagnostics": len(diagnostics),
    }, samples)


def session_trajectory(store, session_id: str) -> dict:
    """Build model turns, tool calls, diagnostics, and metrics for one session."""
    if store.get_session(session_id) is None:
        raise KeyError(session_id)
    runs = store.list_runs(session_id)
    events = store.list_events(session_id)
    turns: dict[tuple[str, str], dict] = {}
    order: list[tuple[str, str]] = []
    tool_events: dict[tuple[str, str], dict] = {}
    diagnostics: list[dict] = []
    run_summaries: dict[str, dict] = {}
    run_samples: dict[str, dict] = {}
    run_tool_completed: dict[str, int] = {}
    run_compactions: dict[str, int] = {}
    run_last_system: dict[str, str] = {}
    run_system_warned: set[str] = set()
    model_turns: set[tuple[str, str]] = set()

    def samples_for(run_id: str) -> dict:
        return run_samples.setdefault(run_id, {"ttft": [], "model": [], "tool": []})

    def turn_for(event: dict, payload: dict) -> dict:
        key = _turn_key(event)
        turn = turns.get(key)
        if turn is None:
            turn = _new_turn(key[0], key[1], payload.get("turn"), event["created_at"])
            turns[key] = turn
            order.append(key)
        return turn

    for event in events:
        kind = event["kind"]
        payload = event.get("payload") or {}
        run_id = str(event.get("run_id") or "")
        diagnostics.extend(_event_diagnostics(event, payload))
        if kind == "model_started":
            turn = turn_for(event, payload)
            model_turns.add(_turn_key(event))
            digest = str(payload.get("system_sha256") or "")
            if digest:
                previous = run_last_system.get(run_id)
                if previous and digest != previous and run_id not in run_system_warned:
                    diagnostics.append(_diagnostic(
                        event, "warn", "context",
                        "系统提示词在同一 run 内发生变化",
                        f"before={previous} after={digest}"))
                    run_system_warned.add(run_id)
                run_last_system[run_id] = digest
            turn["system_sha256"] = digest or turn["system_sha256"]
            turn["estimated_request_tokens"] = payload.get("estimated_request_tokens")
            turn["context_window_tokens"] = payload.get("context_window_tokens")
            turn["message_count"] = payload.get("message_count")
            turn["message_chars"] = payload.get("message_chars")
            turn["tool_result_count"] = payload.get("tool_result_count")
            turn["compacted"] = bool(payload.get("compacted"))
        elif kind == "model_completed":
            turn = turn_for(event, payload)
            turn["ended_at"] = event["created_at"]
            turn["input_tokens"] = payload.get("input_tokens")
            turn["output_tokens"] = payload.get("output_tokens")
            turn["request_attempts"] = payload.get("request_attempts")
            turn["tool_calls"] = payload.get("tool_calls") or 0
            turn["model_status"] = "completed"
            turn["model_duration_seconds"] = _rounded(payload.get("duration_seconds"))
            turn["ttft_seconds"] = _rounded(payload.get("ttft_seconds"))
            turn["finish_reason"] = str(payload.get("finish_reason") or "")
            metrics = payload.get("metrics")
            turn["model_metrics"] = dict(metrics) if isinstance(metrics, dict) else {}
            duration = _numeric(payload.get("duration_seconds"))
            if duration is not None:
                samples_for(run_id)["model"].append(duration)
            ttft = _numeric(payload.get("ttft_seconds"))
            if ttft is not None and ttft >= 0:
                samples_for(run_id)["ttft"].append(ttft)
        elif kind == "context_compacted":
            turn = turns.get(_turn_key(event))
            if turn is not None:
                turn["compaction"] = {**(turn.get("compaction") or {}), **payload}
                turn["compacted"] = True
            run_compactions[run_id] = run_compactions.get(run_id, 0) + 1
        elif kind in {"tool_started", "tool_completed"}:
            call_id = str(payload.get("call_id") or "")
            info = tool_events.setdefault((run_id, call_id), {})
            info["name"] = payload.get("name") or info.get("name", "")
            if kind == "tool_started":
                info["started_at"] = event["created_at"]
            else:
                info["ended_at"] = event["created_at"]
                info["status"] = payload.get("status") or "failed"
                info["side_effect_unknown"] = bool(payload.get("side_effect_unknown"))
                run_tool_completed[run_id] = run_tool_completed.get(run_id, 0) + 1
                duration = _numeric(payload.get("duration_seconds"))
                if duration is not None:
                    samples_for(run_id)["tool"].append(duration)
                    turn = turns.get(_turn_key(event))
                    if turn is not None:
                        current = _numeric(turn["tool_duration_seconds"]) or 0.0
                        turn["tool_duration_seconds"] = round(current + duration, 3)
        elif kind == "run_summary":
            run_summaries[run_id] = dict(payload)
            for key, turn in turns.items():
                if (key[0] == run_id and key in model_turns
                        and turn["model_status"] == "running"):
                    turn["model_status"] = "failed"
        elif kind == "run_stopped":
            key = _turn_key(event)
            turn = turns.get(key)
            if (turn is not None and key in model_turns
                    and turn["model_status"] == "running"):
                turn["model_status"] = "failed"
        elif kind in SUBAGENT_EVENTS:
            turn = turn_for(event, payload)
            agent_id = str(payload.get("agent_id") or payload.get("call_id") or "")
            agent = next((item for item in turn["agents"]
                          if item["agent_id"] == agent_id), None)
            if agent is None:
                agent = {"agent_id": agent_id, "name": payload.get("name") or agent_id,
                         "status": "running", "started_at": event["created_at"],
                         "ended_at": None, "summary": ""}
                turn["agents"].append(agent)
            if kind == "subagent_note" and payload.get("text"):
                agent["summary"] = (agent["summary"] + "\n"
                                    + str(payload["text"]))[-2000:].strip()
            elif kind == "subagent_completed":
                agent["status"] = payload.get("status") or "completed"
                agent["ended_at"] = event["created_at"]
                if payload.get("summary"):
                    agent["summary"] = str(payload["summary"])[:2000]

    for run in runs:
        for invocation in store.list_tool_invocations(run["run_id"]):
            key = (run["run_id"], str(invocation.get("turn_id") or ""))
            turn = turns.get(key)
            if turn is None:
                turn = _new_turn(key[0], key[1], None, invocation.get("started_at"))
                turns[key] = turn
                order.append(key)
            result = invocation.get("result") or {}
            info = tool_events.get((run["run_id"], invocation["call_id"])) or {}
            status = result.get("status") or "completed"
            if result.get("side_effect_unknown"):
                status = "unknown"
            started = invocation.get("started_at") or info.get("started_at")
            ended = invocation.get("completed_at") or info.get("ended_at")
            try:
                duration = round(ended - started, 3) if started and ended else None
            except TypeError:
                duration = None
            arguments = invocation.get("arguments") or {}
            turn["tools"].append({
                "call_id": invocation["call_id"],
                "name": invocation.get("name") or info.get("name") or "",
                "ordinal": invocation.get("ordinal"),
                "state": invocation.get("state") or "",
                "status": status,
                "error": str(result.get("error") or "")[:500],
                "side_effect_unknown": bool(result.get("side_effect_unknown")),
                "arguments_preview": _preview(
                    json.dumps(arguments, ensure_ascii=False), ARGUMENTS_PREVIEW),
                "output_preview": _preview(str(result.get("output") or ""), OUTPUT_PREVIEW),
                "artifact_uri": str(result.get("artifact_uri") or ""),
                "started_at": started, "completed_at": ended,
                "duration_seconds": duration,
            })

    for key in order:
        turn = turns[key]
        if not turn["tool_duration_seconds"] and turn["tools"]:
            # Invocation-only journals carry durations in the tool rows.
            turn["tool_duration_seconds"] = _rounded(
                _sum_present(item.get("duration_seconds") for item in turn["tools"])) or 0.0

    diagnostics.sort(key=lambda item: (item.get("sequence") or 0))
    if len(diagnostics) > MAX_DIAGNOSTICS:
        diagnostics = diagnostics[-MAX_DIAGNOSTICS:]
    diagnostics_by_run: dict[str, list[dict]] = {}
    for item in diagnostics:
        diagnostics_by_run.setdefault(item["run_id"], []).append(item)

    run_map = {}
    for run in runs:
        run_map[run["run_id"]] = {
            "run_id": run["run_id"], "status": run["status"],
            "started_at": run.get("started_at"), "ended_at": run.get("ended_at"),
            "stop_reason": "", "summary": {}, "metrics": {}, "turns": []}
    for key in order:
        turn = turns[key]
        bucket = run_map.get(key[0])
        if bucket is None:
            bucket = {"run_id": key[0], "status": "unknown",
                      "started_at": turn["started_at"], "ended_at": None,
                      "stop_reason": "", "summary": {}, "metrics": {}, "turns": []}
            run_map[key[0]] = bucket
        bucket["turns"].append(turn)
    for run_id, summary in run_summaries.items():
        bucket = run_map.get(run_id)
        if bucket is None:
            bucket = {"run_id": run_id, "status": "unknown", "started_at": None,
                      "ended_at": None, "stop_reason": "", "summary": {},
                      "metrics": {}, "turns": []}
            run_map[run_id] = bucket
        bucket["summary"] = summary
        bucket["stop_reason"] = str(summary.get("stop_reason") or "")

    ordered = sorted(run_map.values(),
                     key=lambda item: (item.get("started_at") or 0))
    session_samples = {"ttft": [], "model": [], "tool": []}
    run_metrics = []
    for bucket in ordered:
        run_id = bucket["run_id"]
        samples = run_samples.get(run_id) or {"ttft": [], "model": [], "tool": []}
        for name, values in samples.items():
            session_samples[name].extend(values or [])
        bucket["metrics"] = _run_metrics(
            bucket["summary"],
            {"started_at": bucket.get("started_at"), "ended_at": bucket.get("ended_at")},
            bucket["turns"], run_compactions.get(run_id, 0),
            diagnostics_by_run.get(run_id, []), samples,
            run_tool_completed.get(run_id, 0))
        run_metrics.append(bucket["metrics"])
    attach_skills(ordered, events)
    return {"session_id": session_id, "generated_at": time.time(),
            "runs": ordered, "reserved_agent_event_kinds": sorted(SUBAGENT_EVENTS),
            "diagnostics": diagnostics,
            "metrics": _session_metrics(run_metrics, session_samples, diagnostics)}


def tool_detail(store, run_id: str, call_id: str) -> dict | None:
    invocation = store.get_tool_invocation(run_id, call_id)
    if invocation is None:
        return None
    result = invocation.get("result") or {}
    return {"run_id": run_id, "call_id": call_id,
            "name": invocation.get("name"), "state": invocation.get("state"),
            "arguments": invocation.get("arguments") or {},
            "result": result,
            "started_at": invocation.get("started_at"),
            "completed_at": invocation.get("completed_at")}
