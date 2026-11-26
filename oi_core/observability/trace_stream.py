"""DSH-style trace stream over runtime journals and the router board.

The stream is read-only and append-only.  Every record carries a source-local
monotonic ``seq``, an epoch-seconds ``time``, a normalized ``type``, and the
original payload under ``data``.  The semantic ``rows`` view pairs model and
tool start/finish events into one measurable row each; the raw ``events`` view
keeps every recorded fact.

Two sources are supported:

- worker: one runtime journal (``runtime.sqlite3``) session
- router: the router board ``events`` table

Both return the same envelope so the CTF Mode UI can render either source
without a second code path.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Mapping

DEFAULT_LIMIT = 300
MAX_LIMIT = 1000

RUNTIME_TYPE = {
    "model_started": "step/start",
    "model_completed": "step/end",
    "tool_started": "tool/call",
    "tool_completed": "tool/result",
    "context_compacted": "context/compacted",
    "run_started": "run/start",
    "run_finished": "run/end",
    "run_summary": "run/summary",
    "run_stopped": "run/end",
    "session_reset": "run/reset",
    "answer": "assistant/message",
    "model_blocked": "model/blocked",
    "empty_response": "model/empty",
    "runtime_error": "runtime/error",
    "guard_observation": "guard/observation",
    "guard_reflection": "guard/reflection",
    "guard_stop": "guard/stop",
    "ctf_action": "ctf/action",
    "subagent_started": "subagent/start",
    "subagent_note": "subagent/note",
    "subagent_completed": "subagent/end",
    "needs_reconciliation": "tool/reconciliation",
}

RUNTIME_LANE = {
    "step/start": 1, "step/end": 1, "assistant/message": 1,
    "model/blocked": 1, "model/empty": 1,
    "tool/call": 2, "tool/result": 2, "tool/reconciliation": 2,
    "context/compacted": 0, "run/start": 0, "run/end": 0, "run/reset": 0,
    "run/summary": 0,
    "runtime/error": 0, "guard/observation": 0, "guard/reflection": 0,
    "guard/stop": 0, "ctf/action": 0,
    "subagent/start": 0, "subagent/note": 0, "subagent/end": 0,
}

ROUTER_ROW_KIND = {
    "router_decision": "decision",
    "router_directive": "decision",
    "router_directive_failed": "error",
    "router_worker_message": "report",
    "router_worker_message_failed": "error",
    "commander_requested": "commander_input",
    "router_commander": "commander_thought",
    "router_commander_merge": "commander_decision",
    "router_commander_failed": "error",
    "worker_started": "worker",
    "worker_report": "report",
    "worker_stopped": "worker",
    "worker_restart_limit": "error",
    "handoff": "handoff",
    "challenge_assigned": "assign",
    "platform_close": "platform",
    "platform_start": "platform",
    "flag_correct": "flag",
    "flag_candidate": "flag",
    "capacity_probed": "platform",
    "orphan_reaped": "platform",
    "attachments_downloaded": "files",
    "attachment_download_failed": "error",
    "median_result": "metric",
    "board_reaudit": "audit",
    "task_resumed": "platform",
    "task_finished": "platform",
    "context_compressed": "context",
}

ROUTER_LANE = {
    "decision": 0, "assign": 0, "handoff": 0, "worker": 0, "report": 0,
    "commander_input": 0,
    "flag": 1, "metric": 1, "commander_thought": 1,
    "platform": 2, "files": 2, "audit": 2, "context": 2,
    "commander_decision": 2,
    "error": 2, "event": 2,
}

ERROR_KINDS = frozenset({
    "runtime_error", "model_blocked", "empty_response", "context_window_exceeded",
    "budget_exceeded", "needs_reconciliation", "guard_stop", "turn_limit",
    "lifecycle_hook_error", "tool_hook_error", "tool_hook_blocked",
})

CONTEXT_KINDS = frozenset({
    "guard_observation", "guard_reflection", "steer_injected",
    "tool_authorization", "tool_authorization_rechecked",
    "subagent_started", "subagent_note", "subagent_completed",
    "run_stopped",
})


def _bounded_limit(value: Any) -> int:
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    return max(1, min(MAX_LIMIT, limit))


def _bounded_after(value: Any) -> int:
    try:
        after = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, after)


def _decode(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value) if isinstance(value, str) else default
    except (TypeError, ValueError):
        return default


def _connect(path: str | Path) -> sqlite3.Connection | None:
    candidate = Path(path)
    if not candidate.is_file():
        return None
    try:
        connection = sqlite3.connect(
            candidate.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0)
        connection.row_factory = sqlite3.Row
        return connection
    except sqlite3.Error:
        return None


def _preview(value: Any, limit: int) -> str:
    text = str(value or "")
    return text if len(text) <= limit else text[:limit] + "…"


def _seconds(value: Any) -> float | None:
    if type(value) not in (int, float):
        return None
    seconds = float(value)
    return round(max(0.0, seconds), 3)


def _runtime_summary(kind: str, payload: Mapping[str, Any]) -> str:
    if kind == "model_started":
        return (f"模型请求 · {payload.get('message_count') or 0} 条消息"
                f" · ~{payload.get('estimated_request_tokens') or '?'} tokens")
    if kind == "model_completed":
        parts = [f"模型回复 · {payload.get('input_tokens') or 0} → "
                 f"{payload.get('output_tokens') or 0} tokens"
                 f" · {payload.get('finish_reason') or 'completed'}"]
        if payload.get("reasoning"):
            parts.append("思考 " + _preview(payload.get("reasoning"), 80))
        elif payload.get("text"):
            parts.append(_preview(payload.get("text"), 80))
        return " · ".join(parts)
    if kind == "tool_started":
        name = str(payload.get("name") or "tool")
        arguments = str(payload.get("arguments") or "")
        return f"{name} · {arguments}" if arguments else name
    if kind == "tool_completed":
        name = str(payload.get("name") or "tool")
        status = str(payload.get("status") or "completed")
        parts = [name, status]
        arguments = str(payload.get("arguments") or "")
        if arguments:
            parts.append(_preview(arguments, 80))
        preview = str(payload.get("output_preview") or "")
        if preview:
            parts.append(_preview(preview, 80))
        return " · ".join(parts)
    if kind == "context_compacted":
        return f"上下文压缩 · {payload.get('trigger') or 'auto'}"
    if kind == "run_started":
        return "运行开始"
    if kind == "run_finished":
        return f"运行结束 · {payload.get('status') or 'finished'}"
    if kind == "session_reset":
        return "会话复位 · interrupted → idle"
    if kind == "run_summary":
        return f"运行结束 · {payload.get('status') or payload.get('stop_reason') or 'summary'}"
    if kind == "run_stopped":
        return f"运行停止 · {payload.get('reason') or 'stopped'}"
    if kind == "answer":
        return _preview(payload.get("text"), 160)
    if kind == "ctf_action":
        return (f"{payload.get('action') or 'action'} "
                f"{payload.get('challenge') or ''}").strip()
    if kind in {"guard_observation", "guard_reflection"}:
        return _preview(payload.get("reason") or payload.get("message")
                        or payload.get("notes") or kind, 160)
    if kind == "steer_injected":
        return f"中途引导 · {payload.get('chars') or 0} 字符"
    if kind in {"tool_authorization", "tool_authorization_rechecked"}:
        return (f"授权 {payload.get('action') or 'decision'}"
                f" · {payload.get('name') or payload.get('call_id') or ''}").strip()
    if kind == "subagent_started":
        return f"子智能体 · {payload.get('name') or payload.get('agent_id') or ''}".strip()
    if kind == "subagent_completed":
        return f"子智能体结束 · {payload.get('status') or 'completed'}"
    if kind == "run_stopped":
        return f"运行停止 · {payload.get('reason') or payload.get('phase') or 'stopped'}"
    if kind == "turn_limit":
        return f"轮次上限 · {payload.get('limit') or ''}".strip()
    if kind in ERROR_KINDS:
        return _preview(payload.get("error") or payload.get("reason") or kind, 160)
    return kind


def _runtime_type(kind: str) -> str:
    return RUNTIME_TYPE.get(kind, kind)


def _turn_numbers(connection: sqlite3.Connection,
                  session_id: str) -> dict[str, int]:
    """Map a runtime ``turn_id`` to the model-call counter carried by its start."""
    turns: dict[str, int] = {}
    for row in connection.execute(
            "SELECT turn_id, payload_json FROM events "
            "WHERE session_id=? AND kind='model_started' ORDER BY sequence",
            (session_id,)):
        payload = _decode(row["payload_json"], {})
        turn = payload.get("turn")
        if type(turn) is int:
            turns[str(row["turn_id"] or "")] = turn
    return turns


def _runtime_event(row: sqlite3.Row, turns: Mapping[str, int]) -> dict[str, Any]:
    kind = str(row["kind"] or "")
    payload = _decode(row["payload_json"], {})
    turn = payload.get("turn") if isinstance(payload, Mapping) else None
    if type(turn) is not int:
        turn = turns.get(str(row["turn_id"] or ""))
    event_type = _runtime_type(kind)
    return {
        "seq": row["sequence"],
        "time": row["created_at"],
        "type": event_type,
        "kind": kind,
        "turn": turn,
        "step": 1 if turn is not None else None,
        "turnId": str(row["turn_id"] or ""),
        "lane": RUNTIME_LANE.get(event_type, 0),
        "summary": _runtime_summary(kind, payload if isinstance(payload, Mapping) else {}),
        "data": payload,
    }


def runtime_trace_page(db_path: str | Path, session_id: str = "",
                       after: Any = 0, limit: Any = DEFAULT_LIMIT) -> dict[str, Any]:
    """Read one page of normalized runtime events for one session.

    ``session_id`` selects one session; an empty value picks the most recently
    updated session in the journal.
    """
    after_value = _bounded_after(after)
    limit_value = _bounded_limit(limit)
    has_older = False
    connection = _connect(db_path)
    if connection is None:
        return {"available": False, "source": "worker", "reason": "journal_missing",
                "events": [], "rows": [], "cursor": after_value,
                "has_more": False, "has_older": False}
    try:
        if not session_id:
            try:
                row = connection.execute(
                    "SELECT s.id FROM sessions s LEFT JOIN runs r "
                    "ON r.session_id=s.id "
                    "ORDER BY COALESCE(r.started_at, s.updated_at) DESC LIMIT 1"
                ).fetchone()
            except sqlite3.Error:
                row = connection.execute(
                    "SELECT id FROM sessions ORDER BY updated_at DESC LIMIT 1").fetchone()
            session_id = str(row["id"] or "") if row is not None else ""
        if (not session_id
                or connection.execute(
                    "SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone() is None):
            return {"available": False, "source": "worker", "reason": "session_missing",
                    "events": [], "rows": [], "cursor": after_value,
                    "has_more": False, "has_older": False}
        if after_value <= 0:
            rows = list(connection.execute(
                "SELECT sequence, run_id, turn_id, kind, payload_json, created_at "
                "FROM events WHERE session_id=? ORDER BY sequence DESC LIMIT ?",
                (session_id, limit_value + 1)))
            rows.reverse()
            has_older = len(rows) > limit_value
            if has_older:
                rows = rows[1:]
        else:
            has_older = False
            rows = list(connection.execute(
                "SELECT sequence, run_id, turn_id, kind, payload_json, created_at "
                "FROM events WHERE session_id=? AND sequence>? "
                "ORDER BY sequence LIMIT ?",
                (session_id, after_value, limit_value + 1)))
        turns = _turn_numbers(connection, session_id) if rows else {}
    except sqlite3.Error as exc:
        return {"available": False, "source": "worker", "reason": "journal_invalid",
                "error": str(exc)[:300], "events": [], "rows": [],
                "cursor": after_value, "has_more": False, "has_older": False}
    finally:
        connection.close()
    has_more = len(rows) > limit_value
    rows = rows[:limit_value]
    events = [_runtime_event(row, turns) for row in rows]
    cursor = events[-1]["seq"] if events else after_value
    return {
        "available": True, "source": "worker", "session_id": session_id,
        "events": events, "rows": runtime_trace_rows(events),
        "trace_ids": sorted({str((e.get("data") or {}).get("trace_id") or "")
                             for e in events} - {""}),
        "cursor": cursor, "has_more": has_more, "has_older": has_older,
    }


def events_for_trace(events: Iterable[Mapping[str, Any]],
                     trace_id: str) -> list[Mapping[str, Any]]:
    """D4：按 trace_id 过滤事件；旧数据无 trace_id 时不匹配（向后兼容）。"""
    return [e for e in events
            if str((e.get("data") or {}).get("trace_id") or "") == trace_id]


def runtime_trace_tree(events: Iterable[Mapping[str, Any]],
                       trace_id: str = "") -> dict[str, Any]:
    """D4：把同链路事件按 run_id 归组，parent_run_id 反向关联父子；无链路返回空树。"""
    members = (events_for_trace(events, trace_id) if trace_id
               else list(events))
    runs: dict[str, dict[str, Any]] = {}
    for event in members:
        data = event.get("data") or {}
        run_id = str(event.get("run_id") or "")
        node = runs.setdefault(run_id, {
            "run_id": run_id,
            "parent_run_id": data.get("parent_run_id"),
            "trace_id": data.get("trace_id"),
            "events": [],
        })
        node["events"].append(event)
    for node in runs.values():
        parent = node.get("parent_run_id")
        node["is_child"] = bool(parent) and parent in runs
    return {"trace_id": trace_id, "runs": runs}


def runtime_trace_rows(events: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Fold normalized runtime events into measurable semantic rows.

    职责：把同一次模型请求/响应、同一工具调用/结果各折成一条可度量行。
    输入契约：events 为归一化事件 Mapping 序列；条目本身不是 Mapping（None、
    整数等脏数据）时，按 probes.message_shape 同一口径跳过，不读取其字段。
    跳过规则：循环开头先判 Mapping，非 Mapping 直接 continue，不参与配对、
    不占用行号；行号只发给成功折叠的行。易误解点：时长绝不臆造，
    ``timeSeconds`` 在闭合事件记录前保持 ``None``。
    """
    rows: list[dict[str, Any]] = []
    by_call: dict[str, dict[str, Any]] = {}
    by_turn: dict[Any, dict[str, Any]] = {}
    index = 0

    def add(row: dict[str, Any]) -> dict[str, Any]:
        nonlocal index
        index += 1
        row["index"] = index
        rows.append(row)
        return row

    for event in events:
        if not isinstance(event, Mapping):
            continue
        kind = str(event.get("kind") or "")
        payload = event.get("data") if isinstance(event.get("data"), Mapping) else {}
        at = event.get("time") or 0.0
        turn = event.get("turn")
        step = event.get("step")
        turn_key = turn if turn is not None else event.get("turnId")
        if kind == "model_started":
            row = add({
                "rowId": f"model:{turn_key}", "kind": "message",
                "text": _runtime_summary(kind, payload), "phase": "start",
                "turn": turn, "step": step, "startedAt": at,
                "timeSeconds": None, "isError": False,
                "sourceSeq": event.get("seq"), "data": payload,
                "input": payload.get("estimated_request_tokens"),
            })
            by_turn[turn_key] = row
            continue
        if kind == "model_completed":
            row = by_turn.get(turn_key)
            if row is None:
                row = add({
                    "rowId": f"model:{turn_key}", "kind": "message",
                    "text": _runtime_summary(kind, payload), "phase": "end",
                    "turn": turn, "step": step, "startedAt": at,
                    "timeSeconds": None, "isError": False,
                    "sourceSeq": event.get("seq"), "data": payload,
                })
                by_turn[turn_key] = row
            row["text"] = _runtime_summary(kind, payload)
            row["phase"] = "end"
            row["timeSeconds"] = _seconds(payload.get("duration_seconds"))
            row["input"] = payload.get("input_tokens")
            row["output"] = payload.get("output_tokens")
            row["resultSeq"] = event.get("seq")
            row["isError"] = bool(payload.get("blocked"))
            row["data"] = payload
            continue
        if kind == "tool_started":
            call_id = str(payload.get("call_id") or "")
            row = add({
                "rowId": f"tool:{call_id or event.get('seq')}", "kind": "tool",
                "text": _runtime_summary(kind, payload), "phase": "start",
                "turn": turn, "step": step, "startedAt": at,
                "timeSeconds": None, "isError": False,
                "callId": call_id or None, "sourceSeq": event.get("seq"),
                "data": payload,
            })
            if call_id:
                by_call[call_id] = row
            continue
        if kind == "tool_completed":
            call_id = str(payload.get("call_id") or "")
            row = by_call.get(call_id)
            if row is None:
                row = add({
                    "rowId": f"tool:{call_id or event.get('seq')}", "kind": "tool",
                    "text": _runtime_summary(kind, payload), "phase": "end",
                    "turn": turn, "step": step, "startedAt": at,
                    "timeSeconds": None, "isError": False,
                    "callId": call_id or None, "sourceSeq": event.get("seq"),
                    "data": payload,
                })
                if call_id:
                    by_call[call_id] = row
            status = str(payload.get("status") or "")
            merged = dict(row.get("data") or {})
            merged.update(payload)
            row["text"] = _runtime_summary(kind, merged)
            row["phase"] = "end"
            row["timeSeconds"] = _seconds(payload.get("duration_seconds"))
            row["isError"] = status in {"failed", "unknown"} or bool(payload.get("error"))
            row["result"] = status or "completed"
            row["resultSeq"] = event.get("seq")
            row["outputChars"] = payload.get("output_chars")
            row["data"] = merged
            continue
        if kind == "context_compacted":
            add({"rowId": f"event:{event.get('seq')}", "kind": "compacted",
                 "text": _runtime_summary(kind, payload), "turn": turn, "step": step,
                 "startedAt": at, "timeSeconds": None, "isError": False,
                 "sourceSeq": event.get("seq"), "data": payload})
            continue
        if kind == "answer":
            add({"rowId": f"event:{event.get('seq')}", "kind": "message",
                 "text": _runtime_summary(kind, payload), "turn": turn, "step": step,
                 "startedAt": at, "timeSeconds": None, "isError": False,
                 "sourceSeq": event.get("seq"), "data": payload})
            continue
        if kind == "ctf_action":
            add({"rowId": f"event:{event.get('seq')}", "kind": "context",
                 "text": _runtime_summary(kind, payload), "turn": turn, "step": step,
                 "startedAt": at, "timeSeconds": None, "isError": False,
                 "sourceSeq": event.get("seq"), "data": payload})
            continue
        if kind == "run_started":
            add({"rowId": f"event:{event.get('seq')}", "kind": "system",
                 "text": _runtime_summary(kind, payload), "phase": "start",
                 "turn": turn, "step": step, "startedAt": at, "timeSeconds": None,
                 "isError": False, "sourceSeq": event.get("seq"), "data": payload})
            continue
        if kind == "run_finished":
            add({"rowId": f"event:{event.get('seq')}", "kind": "system",
                 "text": _runtime_summary(kind, payload), "phase": "end",
                 "turn": turn, "step": step, "startedAt": at, "timeSeconds": None,
                 "isError": str(payload.get("status") or "") not in {"", "completed"},
                 "sourceSeq": event.get("seq"), "data": payload})
            continue
        if kind == "session_reset":
            add({"rowId": f"event:{event.get('seq')}", "kind": "system",
                 "text": _runtime_summary(kind, payload), "turn": turn, "step": step,
                 "startedAt": at, "timeSeconds": None, "isError": False,
                 "sourceSeq": event.get("seq"), "data": payload})
            continue
        if kind == "run_summary":
            add({"rowId": f"event:{event.get('seq')}", "kind": "system",
                 "text": _runtime_summary(kind, payload), "turn": turn, "step": step,
                 "startedAt": at, "timeSeconds": None,
                 "isError": str(payload.get("status") or "") not in {"", "completed"},
                 "sourceSeq": event.get("seq"), "data": payload})
            continue
        if kind in CONTEXT_KINDS:
            add({"rowId": f"event:{event.get('seq')}", "kind": "context",
                 "text": _runtime_summary(kind, payload), "turn": turn, "step": step,
                 "startedAt": at, "timeSeconds": None,
                 "isError": kind == "run_stopped",
                 "sourceSeq": event.get("seq"), "data": payload})
            continue
        if kind in ERROR_KINDS:
            add({"rowId": f"event:{event.get('seq')}", "kind": "system",
                 "text": _runtime_summary(kind, payload), "turn": turn, "step": step,
                 "startedAt": at, "timeSeconds": None, "isError": True,
                 "sourceSeq": event.get("seq"), "data": payload})
    return rows


def _router_summary(kind: str, payload: Mapping[str, Any]) -> str:
    if kind == "commander_requested":
        codes = payload.get("challenge_codes") or []
        return (f"指挥官请求 · {len(codes)} 题"
                f" · {payload.get('model') or 'model'}")
    if kind == "router_commander":
        return _preview(payload.get("thought") or payload.get("reasoning")
                        or payload.get("content") or kind, 160)
    if kind == "router_commander_merge":
        return (f"决策合并 · 接受 {len(payload.get('accepted') or [])}"
                f" · 拒绝 {len(payload.get('rejected') or [])}")
    if kind == "worker_started":
        parts = [payload.get("challenge_code"), payload.get("worker_id")]
        task = payload.get("hypothesis") or payload.get("technique")
        if task:
            parts.append("任务 " + _preview(task, 80))
        return " · ".join(str(part) for part in parts if part) or kind
    parts = [
        payload.get("challenge_code") or payload.get("challenge"),
        payload.get("worker_id"),
        payload.get("action") or payload.get("status"),
        payload.get("reason") or payload.get("message"),
    ]
    label = " · ".join(str(part) for part in parts if part)
    return label or kind


def _router_event(row: sqlite3.Row) -> dict[str, Any]:
    kind = str(row["kind"] or "")
    payload = _decode(row["payload_json"], {})
    if not isinstance(payload, Mapping):
        payload = {}
    row_kind = ROUTER_ROW_KIND.get(kind, "event")
    return {
        "seq": row["seq"], "time": row["created_at"], "type": kind, "kind": kind,
        "turn": None, "step": None, "lane": ROUTER_LANE.get(row_kind, 2),
        "summary": _router_summary(kind, payload), "data": payload,
        "rowKind": row_kind,
    }


def router_trace_page(db_path: str | Path, after: Any = 0,
                      limit: Any = DEFAULT_LIMIT) -> dict[str, Any]:
    """Read one page of router board events with the shared trace envelope."""
    after_value = _bounded_after(after)
    limit_value = _bounded_limit(limit)
    has_older = False
    connection = _connect(db_path)
    if connection is None:
        return {"available": False, "source": "router", "reason": "board_missing",
                "events": [], "rows": [], "cursor": after_value,
                "has_more": False, "has_older": False}
    try:
        if after_value <= 0:
            rows = list(connection.execute(
                "SELECT seq, kind, payload_json, created_at FROM events "
                "ORDER BY seq DESC LIMIT ?", (limit_value + 1,)))
            rows.reverse()
            has_older = len(rows) > limit_value
            if has_older:
                rows = rows[1:]
        else:
            rows = list(connection.execute(
                "SELECT seq, kind, payload_json, created_at FROM events "
                "WHERE seq>? ORDER BY seq LIMIT ?",
                (after_value, limit_value + 1)))
    except sqlite3.Error as exc:
        return {"available": False, "source": "router", "reason": "board_invalid",
                "error": str(exc)[:300], "events": [], "rows": [],
                "cursor": after_value, "has_more": False, "has_older": False}
    finally:
        connection.close()
    has_more = len(rows) > limit_value
    rows = rows[:limit_value]
    events = [_router_event(row) for row in rows]
    cursor = events[-1]["seq"] if events else after_value
    return {
        "available": True, "source": "router", "events": events,
        "rows": router_trace_rows(events), "cursor": cursor,
        "has_more": has_more, "has_older": has_older,
    }


def router_trace_rows(events: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One semantic row per router decision, with its payload retained.

    职责：每条 router 事件折成一行并保留载荷。输入契约：events 为事件
    Mapping 序列；条目本身不是 Mapping（None、整数等脏数据）时，按
    probes.message_shape 同一口径跳过。跳过规则：循环开头先判 Mapping，
    非 Mapping 直接 continue；行号只发给成行的事件，被跳过的脏条目不消耗
    序号，有效事件的 index 仍从 1 连续编号。
    """
    rows: list[dict[str, Any]] = []
    index = 0
    for event in events:
        if not isinstance(event, Mapping):
            continue
        index += 1
        payload = event.get("data") if isinstance(event.get("data"), Mapping) else {}
        row_kind = str(event.get("rowKind") or "event")
        rows.append({
            "rowId": f"router:{event.get('seq')}",
            "index": index,
            "kind": row_kind,
            "text": event.get("summary") or str(event.get("kind") or ""),
            "turn": None, "step": None,
            "startedAt": event.get("time") or 0.0,
            "timeSeconds": _seconds(payload.get("duration_seconds")),
            "isError": row_kind == "error",
            "sourceSeq": event.get("seq"),
            "data": payload,
        })
    return rows


__all__ = [
    "DEFAULT_LIMIT", "MAX_LIMIT", "RUNTIME_TYPE", "router_trace_page",
    "router_trace_rows", "runtime_trace_page", "runtime_trace_rows",
]
