"""Read-only projection of one web conversation and the workers it spawned.

控制台用同一套投影查看主会话与 worker：节点列表、对话、状态、日志都出自这里。
轮次级轨迹不在这里重复实现，走 journal 的 ``session_trajectory``，同一行为只有
一份实现。
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import re
import time
from typing import Any

ASSETS = {
    "/console.css": ("console.css", "text/css"),
}
CONVERSATION_TAIL = 60
CONVERSATION_CHARS = 4000
THINKING_CHARS = 3000
TOOL_ARGS_CHARS = 400
LOG_TAIL = 80
LOG_PAYLOAD_CHARS = 600
_STATES = frozenset({
    "idle", "running", "started", "pending", "waiting_approval", "queued",
    "completed", "done", "success", "ok", "answered", "failed", "error",
    "cancelled", "cancelling", "interrupted", "killed", "blocked", "rejected",
    "prepared", "unknown", "executed", "stopped", "timeout", "timed_out", "exception",
})


def asset(path: str) -> tuple[bytes, str]:
    name, mime = ASSETS[path]
    return Path(__file__).with_name(name).read_bytes(), mime + "; charset=utf-8"


def _key(*values: object) -> str:
    return hashlib.sha256("\0".join(map(str, values)).encode()).hexdigest()[:16]


def node_id(session_id: str) -> str:
    """The opaque node key of one session inside the process tree."""
    return _key(session_id)


def _number(value: Any) -> int | float | None:
    if type(value) in (int, float) and 0 <= value < 2**53 and math.isfinite(value):
        return value
    return None


def _label(value: Any, default: str) -> str:
    if isinstance(value, str) and re.fullmatch(r"[\w.-]{1,48}", value):
        return value
    return default


def _status(value: Any) -> str:
    return value if isinstance(value, str) and value in _STATES else "unknown"


def _project_messages(store: Any, session_id: str) -> list[dict]:
    """Project the recorded exchange of one session as chat rows.

    读取消息账本，按落盘顺序返回最近若干条消息。工具调用只投影工具名与截断后的
    参数预览；思考原文按段截断后随消息一起返回，页面无需再单独取一次。
    """
    try:
        rows = store.load_messages(session_id, last=CONVERSATION_TAIL)
    except Exception:
        return []
    messages: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        content = str(row.get("content") or "")
        reasoning = str(row.get("reasoning_content") or "").strip()
        calls = []
        for call in row.get("tool_calls") or ():
            if not isinstance(call, dict):
                continue
            function = call.get("function")
            function = function if isinstance(function, dict) else {}
            calls.append({
                "name": _label(function.get("name"), "tool"),
                "arguments": str(function.get("arguments") or "")[:TOOL_ARGS_CHARS],
            })
        messages.append({
            "role": str(row.get("role") or ""),
            "content": content[:CONVERSATION_CHARS],
            "chars": len(content),
            "truncated": len(content) > CONVERSATION_CHARS,
            "thinking": reasoning[:THINKING_CHARS],
            "thinking_chars": len(reasoning),
            "tools": calls,
        })
    return messages


def _project_state(store: Any, session_id: str,
                   messages: list[dict]) -> dict:
    """Summarize one session: identity, status, counters and timestamps."""
    record = store.get_session(session_id) or {}
    metadata = record.get("metadata") or {}
    return {
        "session_id": session_id,
        "kind": str(metadata.get("kind") or ""),
        "status": _status(record.get("status")),
        "child_id": str(metadata.get("child_id") or ""),
        "parent": str(metadata.get("parent") or ""),
        "created_at": _number(record.get("created_at")),
        "updated_at": _number(record.get("updated_at")),
        "messages": len(messages),
    }


def _project_logs(store: Any, session_id: str) -> list[dict]:
    """Project the tail of the durable event log of one session.

    只投影事件种类、时间、轮次与截断后的载荷预览，不投影完整载荷。
    """
    try:
        events = store.list_events(session_id)
    except Exception:
        return []
    rows: list[dict] = []
    for event in events[-LOG_TAIL:]:
        if not isinstance(event, dict):
            continue
        payload = event.get("payload")
        try:
            text = json.dumps(payload, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(payload)
        rows.append({
            "kind": str(event.get("kind") or ""),
            "at": _number(event.get("created_at")),
            "turn": str(event.get("turn_id") or ""),
            "payload": text[:LOG_PAYLOAD_CHARS],
        })
    return rows


def _runtime(store: Any, session_id: str) -> tuple[float | None, float | None]:
    """Return the (started_at, ended_at) span of the session's runs."""
    try:
        runs = store.list_runs(session_id)
    except Exception:
        return None, None
    started: float | None = None
    ended: float | None = None
    for run in runs:
        begin = _number(run.get("started_at"))
        finish = _number(run.get("ended_at"))
        if begin is not None and (started is None or begin < started):
            started = begin
        if finish is not None and (ended is None or finish > ended):
            ended = finish
    return started, ended


def _children(session: Any, root: str) -> list[tuple[str, str, str]]:
    """Recover web children after reopening a conversation. Match parent metadata exactly."""
    prefix = root + "-sub-"
    current = {row["child_id"]: row.get("status")
               for row in session.subagent_bridge.snapshot() if row.get("child_id")}
    candidates = {prefix + child for child in current}
    candidates.update(row["session_id"] for row in session.store.list_sessions(limit=1000)
                      if row["session_id"].startswith(prefix))
    children = []
    for sid in sorted(candidates):
        record = session.store.get_session(sid)
        if record is None:
            continue
        meta = record.get("metadata") or {}
        child = sid[len(prefix):]
        if (meta.get("kind") == "web-subagent" and meta.get("parent") == root
                and meta.get("child_id") == child):
            children.append((sid, child, current.get(child) or record.get("status")))
    return children


def _node(store: Any, session_id: str, name: str, role: str, parent: str,
          status: Any, child_id: str = "") -> dict:
    """Project one process node: identity, live status and runtime length.

    只有 worker 才有"运行时长"：主会话跨越多天多轮，把首轮至今算成运行时长
    会误导，所以根节点不投影时长。
    """
    started, ended = (None, None) if role == "root" else _runtime(store, session_id)
    seconds = None
    if started is not None:
        seconds = round((ended if ended is not None else time.time()) - started, 3)
    return {"id": node_id(session_id), "name": name, "role": role, "parent": parent,
            "status": _status(status), "child_id": child_id,
            "started_at": started, "ended_at": ended, "seconds": seconds}


def _nodes(session: Any, root: str) -> list[dict]:
    """Project the root node and every worker it spawned."""
    store = session.store
    nodes = [_node(store, root, "主会话", "root", "", session.status)]
    for sid, child, status in _children(session, root):
        nodes.append(_node(store, sid, _label(child, "worker " + node_id(sid)[:5]),
                           "child", node_id(root), status, child))
    return nodes


def resolve(session: Any, selected: str = "") -> dict:
    """Resolve the selected node into the session it stands for.

    ``selected`` 可以是节点标识，也可以是 ``child:<child_id>``；后者让控制台按
    worker 标识跳转过来，不必知道节点标识。匹配不上时回落到主会话。
    """
    root = session.session_id
    store = session.store
    if store is None:
        return {"state": "disabled", "session_id": root, "node_id": "", "role": ""}
    record = store.get_session(root)
    if not record or record.get("metadata", {}).get("kind") != "web-chat":
        return {"state": "unavailable", "session_id": root, "node_id": "", "role": ""}
    nodes = _nodes(session, root)
    for node in nodes:
        if node["id"] == selected or (node["child_id"]
                                      and selected == f"child:{node['child_id']}"):
            chosen = root if node["role"] == "root" else root + "-sub-" + node["child_id"]
            return {"state": "ok", "session_id": chosen, "node_id": node["id"],
                    "role": node["role"], "child_id": node["child_id"],
                    "name": node["name"], "status": node["status"],
                    "seconds": node["seconds"], "nodes": nodes}
    return {"state": "ok", "session_id": root, "node_id": node_id(root),
            "role": "root", "child_id": "", "name": "主会话",
            "status": nodes[0]["status"], "seconds": nodes[0]["seconds"],
            "nodes": nodes}


def snapshot(session: Any, selected: str = "") -> dict:
    """Project the selected target: worker list, conversation, state and logs."""
    target = resolve(session, selected)
    if target["state"] != "ok":
        return {"state": target["state"], "nodes": []}
    store = session.store
    session_id = target["session_id"]
    messages = _project_messages(store, session_id)
    return {
        "state": "ok",
        "nodes": target["nodes"],
        "selected": target["node_id"],
        "target": {"name": target["name"], "role": target["role"],
                   "child_id": target["child_id"], "status": target["status"],
                   "seconds": target["seconds"]},
        "conversation": messages,
        "session": _project_state(store, session_id, messages),
        "logs": _project_logs(store, session_id),
    }
