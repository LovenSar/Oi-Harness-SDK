"""Read-only view of the active web conversation and its own child sessions."""
from __future__ import annotations

import hashlib
import math
from pathlib import Path
import re
from typing import Any

from harness.tools.local_chat_trace import session_trajectory

ASSETS = {
    "/processes": ("processes.html", "text/html"),
    "/processes.css": ("processes.css", "text/css"),
    "/processes.js": ("processes.js", "text/javascript"),
    "/console.css": ("console.css", "text/css"),
}
TURN_LIMIT = 120
THINKING_TAIL = 400
THINKING_BLOCKS = 12
THINKING_BLOCK_CHARS = 3000
THINKING_TOTAL_CHARS = 12000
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


def _project_turn(turn: dict, run_id: str, index: int) -> dict:
    """Use observable events. Never send tool bodies or tool arguments."""
    metrics = turn.get("model_metrics") or {}
    tools = [{
        "name": _label(tool.get("name"), "tool"),
        "status": _status(tool.get("state") if tool.get("state") in
                          ("prepared", "started", "running", "pending", "queued")
                          else tool.get("status") or tool.get("state")),
        "seconds": _number(tool.get("duration_seconds")),
        "at": _number(tool.get("started_at")),
    } for tool in turn.get("tools", ())]
    return {
        "id": _key(run_id, turn.get("turn_id") or index),
        "at": _number(turn.get("started_at")),
        "status": _status(turn.get("model_status")),
        "seconds": _number(turn.get("model_duration_seconds")),
        "ttft": _number(turn.get("ttft_seconds")),
        "input": _number(turn.get("input_tokens")),
        "output": _number(turn.get("output_tokens")),
        "cached": _number(metrics.get("cache_read_tokens")),
        "attempts": _number(turn.get("request_attempts")),
        "tools": tools,
    }


def _project_thinking(store: Any, session_id: str) -> list[dict]:
    """Project the recent model thinking of one session as bounded text blocks.

    读取消息账本里 assistant 消息的 reasoning_content，按最新在前返回。
    只投影思考文本：工具参数与工具输出仍然不投影。每段与总量都有上限，
    避免把整段会话读进内存或撑爆页面。
    """
    try:
        rows = store.load_messages(session_id, last=THINKING_TAIL)
    except Exception:
        return []
    blocks: list[dict] = []
    total = 0
    for row in reversed(rows):
        if not isinstance(row, dict):
            continue
        text = str(row.get("reasoning_content") or "").strip()
        if not text:
            continue
        clipped = text[:THINKING_BLOCK_CHARS]
        if total + len(clipped) > THINKING_TOTAL_CHARS:
            break
        total += len(clipped)
        blocks.append({"text": clipped, "chars": len(text),
                       "truncated": len(text) > len(clipped)})
        if len(blocks) >= THINKING_BLOCKS:
            break
    return blocks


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


def snapshot(session: Any, selected: str = "") -> dict:
    """Resolve an opaque node key inside this web session, never as a filesystem path."""
    root = session.session_id
    store = session.store
    if store is None:
        return {"state": "disabled", "nodes": []}
    record = store.get_session(root)
    if not record or record.get("metadata", {}).get("kind") != "web-chat":
        return {"state": "unavailable", "nodes": []}
    root_key = _key(root)
    nodes = [{"id": root_key, "name": "主会话", "role": "root", "parent": "",
              "status": _status(session.status)}]
    selected_id = root
    for sid, name, status in _children(session, root):
        ident = _key(sid)
        if selected == ident:
            selected_id = sid
        nodes.append({"id": ident, "parent": root_key, "role": "child",
                      "name": _label(name, "worker " + ident[:5]), "status": _status(status)})
    item = session_trajectory(store, selected_id)
    turns = [(run.get("run_id"), index, turn) for run in item.get("runs", ())
             for index, turn in enumerate(run.get("turns", ()))]
    if root != session.session_id:
        return {"state": "changed", "nodes": []}
    return {"state": "ok", "nodes": nodes, "selected": _key(selected_id),
            "total": len(turns), "turns": [_project_turn(turn, run_id, index)
                                          for run_id, index, turn in turns[-TURN_LIMIT:]],
            "thinking": _project_thinking(store, selected_id)}
