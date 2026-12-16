#!/usr/bin/env python3
"""Read-only projection of the CTF router for the local web console.

The router process owns the SQLite board and writes a small status JSON each
tick. The console must never open the board writable or start/stop the router;
it only reads these two files.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SOURCE_ROOT = ROOT / "harness" / "src"
if SOURCE_ROOT.is_dir() and str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from oi_core.observability import trace_stream  # noqa: E402
from adapters.ctf.ctf_router.watchdog import (  # noqa: E402
    DEFAULT_STOP_FILE as WATCHDOG_STOP_FILE,
    pid_alive,
    terminate_tree,
)

DEFAULT_STATUS = ROOT / "_temp" / "live" / "router_status.json"
DEFAULT_DB = ROOT / "_temp" / "live" / "ctf_router.sqlite3"
STALE_SECONDS = 60.0
# The commander is a synchronous model call with its own 60s timeout, and a
# tick can also install a tunnel before that. Give the router enough room to
# finish the call instead of treating a slow model as a dead process.
WATCHDOG_STALE_SECONDS = 180.0
WATCHDOG_POLL_SECONDS = 5.0
WATCHDOG_STARTUP_GRACE_SECONDS = 45.0
WATCHDOG_STOP_TIMEOUT_SECONDS = 40.0
# Retained in the spec for compatibility; restarts have no fixed limit.
WATCHDOG_MAX_RESTARTS = 0


def status_path() -> Path:
    configured = os.environ.get("CTF_ROUTER_STATUS", "").strip()
    return Path(configured).expanduser() if configured else DEFAULT_STATUS


def db_path() -> Path:
    configured = os.environ.get("CTF_ROUTER_DB", "").strip()
    return Path(configured).expanduser() if configured else DEFAULT_DB


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _watchdog_info(path: Path) -> dict[str, Any]:
    state = _read_json(path.with_name("router_watchdog_state.json"))
    pid = state.get("pid")
    alive = bool(pid and pid_alive(pid))
    return {
        "pid": pid,
        "alive": alive,
        "healthy": bool(state.get("healthy")),
        "restarts": int(state.get("restarts") or 0),
        "last_action": str(state.get("last_action") or ""),
        "updated_ts": state.get("updated_ts"),
    }


def read_status() -> dict[str, Any]:
    path = status_path()
    value = _read_json(path)
    watchdog = _watchdog_info(path)
    if not value:
        return {
            "running": False,
            "reason": ("watchdog_starting" if watchdog["alive"]
                       else "router_status_missing"),
            "status_path": str(path),
            "db_path": str(db_path()),
            "workers": [],
            "challenges": [],
            "watchdog": watchdog,
        }
    updated = value.get("updated_ts")
    age = max(0.0, time.time() - float(updated)) if isinstance(updated, (int, float)) else None
    running = (age is not None and age <= STALE_SECONDS
               and not value.get("stopped") and not value.get("halted"))
    value = dict(value)
    value["running"] = bool(running)
    value["age_seconds"] = round(age, 3) if age is not None else None
    if not running:
        value["reason"] = ("router_halted" if value.get("halted") else
                           "router_stopped" if value.get("stopped") else
                           "watchdog_recovering" if watchdog["alive"] else
                           "router_status_stale")
    value["watchdog"] = watchdog
    value["status_path"] = str(path)
    value["db_path"] = str(db_path())
    return value


def _connect_readonly(path: Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    try:
        connection = sqlite3.connect(
            f"{path.as_uri()}?mode=ro", uri=True, timeout=2.0)
        connection.row_factory = sqlite3.Row
        return connection
    except sqlite3.Error:
        return None


def _decode(value: Any, default: Any) -> Any:
    try:
        return json.loads(value) if isinstance(value, str) else default
    except (TypeError, ValueError):
        return default


def read_board(limit_events: int = 200) -> dict[str, Any]:
    path = db_path()
    connection = _connect_readonly(path)
    if connection is None:
        return {"db_path": str(path), "available": False,
                "challenges": [], "leases": [], "events": []}
    try:
        challenges = [{
            "code": row["code"],
            "difficulty": row["difficulty"],
            "points": row["points"],
            "flag_count": row["flag_count"],
            "correct_flags": row["correct_flags"],
            "status": row["status"],
            "container_status": row["container_status"],
            "container_addr": _decode(row["container_addr_json"], None),
            "assigned_worker": row["assigned_worker"],
            "lease_id": row["lease_id"],
            "updated_at": row["updated_at"],
        } for row in connection.execute(
            "SELECT code, difficulty, points, flag_count, correct_flags, "
            "status, container_status, container_addr_json, assigned_worker, "
            "lease_id, updated_at FROM challenges ORDER BY code")]
        leases = [{
            "lease_id": row["lease_id"],
            "challenge_code": row["challenge_code"],
            "worker_id": row["worker_id"],
            "acquired_at": row["acquired_at"],
            "expires_at": row["expires_at"],
            "status": row["status"],
        } for row in connection.execute(
            "SELECT lease_id, challenge_code, worker_id, acquired_at, "
            "expires_at, status FROM leases WHERE status='active' "
            "ORDER BY acquired_at")]
        events = [{
            "seq": row["seq"],
            "kind": row["kind"],
            "payload": _decode(row["payload_json"], {}),
            "created_at": row["created_at"],
        } for row in connection.execute(
            "SELECT seq, kind, payload_json, created_at FROM events "
            "ORDER BY seq DESC LIMIT ?", (max(1, min(1000, int(limit_events))),))]
        events.reverse()
        return {
            "db_path": str(path), "available": True,
            "challenges": challenges, "leases": leases, "events": events,
        }
    except sqlite3.Error as exc:
        return {"db_path": str(path), "available": False,
                "error": str(exc)[:300], "challenges": [], "leases": [],
                "events": []}
    finally:
        connection.close()


def snapshot(limit_events: int = 200) -> dict[str, Any]:
    status = read_status()
    board = read_board(limit_events)
    return {"status": status, "board": board}


def _tail_text(path: Path, max_chars: int = 24_000) -> str:
    try:
        if not path.is_file():
            return ""
        data = path.read_bytes()
        return data[-max_chars:].decode("utf-8", "replace")
    except OSError:
        return ""


def _message_text(message: Any) -> str:
    if not isinstance(message, dict):
        return str(message or "")
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text") or part.get("content") or "")
            for part in content if isinstance(part, dict))
    if content is not None:
        return str(content)
    calls = message.get("tool_calls")
    if isinstance(calls, list):
        return json.dumps(calls, ensure_ascii=False)
    return ""


def _worker_messages(work_dir: Path, limit: int = 120) -> list[dict[str, Any]]:
    path = work_dir / "runtime.sqlite3"
    if not path.is_file():
        return []
    try:
        connection = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0)
        connection.row_factory = sqlite3.Row
    except sqlite3.Error:
        return []
    try:
        rows = list(connection.execute(
            "SELECT ordinal, source, message_json FROM messages "
            "ORDER BY ordinal DESC LIMIT ?", (max(1, min(400, int(limit))),)))
        rows.reverse()
        result = []
        for row in rows:
            try:
                message = json.loads(row["message_json"] or "{}")
            except (TypeError, ValueError):
                continue
            text = _message_text(message)[:6000]
            if not text.strip():
                continue
            role = str(message.get("role") or "")
            source = str(row["source"] or "")
            if role in {"system", "developer"} or source == "initial":
                phase = "题目理解"
            elif role == "assistant":
                phase = "思路与计划"
            elif source == "tool_result" or role == "tool":
                phase = "执行与观察"
            else:
                phase = "补充检查"
            result.append({
                "ordinal": row["ordinal"],
                "source": source,
                "role": role,
                "phase": phase,
                "content": text,
            })
        return result
    except sqlite3.Error:
        return []
    finally:
        connection.close()


# A rule-level continue carries no action and no directive. It repeats every
# tick while the worker is healthy, so the worker's linkage panel hides it.
_RULE_NOOP_DECISION = (
    "NOT (kind = 'router_decision' "
    "AND json_valid(payload_json) "
    "AND json_extract(payload_json, '$.action') = 'continue' "
    "AND COALESCE(json_extract(payload_json, '$.source'), 'rules') = 'rules')")


def _related_events(challenge: str, worker_id: str,
                    limit: int = 80) -> list[dict[str, Any]]:
    connection = _connect_readonly(db_path())
    if connection is None:
        return []
    conditions, params = [], []
    if challenge:
        conditions.append("payload_json LIKE ?")
        params.append(f'%"{challenge}"%')
    if worker_id:
        conditions.append("payload_json LIKE ?")
        params.append(f'%"{worker_id}"%')
    if not conditions:
        connection.close()
        return []
    params.append(max(1, min(300, int(limit))))
    try:
        rows = connection.execute(
            "SELECT seq, kind, payload_json, created_at FROM events "
            "WHERE (" + " OR ".join(conditions) + ") AND " +
            _RULE_NOOP_DECISION + " ORDER BY seq DESC LIMIT ?", params)
        events = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            events.append({
                "seq": row["seq"], "kind": row["kind"],
                "payload": payload, "created_at": row["created_at"],
            })
        events.reverse()
        return events
    except sqlite3.Error:
        return []
    finally:
        connection.close()


def _worker_stats(work_dir: Path) -> dict[str, Any]:
    """Aggregate tool, token, latency, and compaction metrics for one worker."""
    stats: dict[str, Any] = {
        "attempts": 0, "commands": 0, "command_failures": 0,
        "retries": 0, "model_calls": 0, "tool_calls": 0,
        "input_tokens": 0, "output_tokens": 0, "compressions": 0,
        "ttft_seconds": None, "context_window_tokens": None,
        "context_peak_tokens": 0, "estimated_request_tokens": None,
    }
    result = _read_json(work_dir / "result.json")
    if isinstance(result, dict):
        stats["input_tokens"] = int(result.get("input_tokens") or 0)
        stats["output_tokens"] = int(result.get("output_tokens") or 0)
        stats["model_calls"] = int(result.get("model_calls") or 0)
        stats["tool_calls"] = int(result.get("tool_calls_made") or 0)
        stats["compressions"] = int(result.get("compressions") or 0)
    path = work_dir / "runtime.sqlite3"
    if not path.is_file():
        return stats
    try:
        connection = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0)
        connection.row_factory = sqlite3.Row
    except sqlite3.Error:
        return stats
    try:
        runs = list(connection.execute("SELECT outcome_json FROM runs"))
        if runs:
            stats["model_calls"] = 0
            stats["tool_calls"] = 0
            stats["input_tokens"] = 0
            stats["output_tokens"] = 0
            stats["compressions"] = 0
        for row in runs:
            try:
                outcome = json.loads(row["outcome_json"] or "{}")
            except (TypeError, ValueError):
                continue
            stats["model_calls"] += int(outcome.get("model_calls") or 0)
            stats["tool_calls"] += int(outcome.get("tool_calls") or 0)
            stats["input_tokens"] += int(outcome.get("input_tokens") or 0)
            stats["output_tokens"] += int(outcome.get("output_tokens") or 0)
            stats["compressions"] += int(outcome.get("compactions") or 0)
        tools = list(connection.execute(
            "SELECT name, arguments_json, result_json FROM tool_invocations"))
        stats["attempts"] = len(tools)
        seen: set[str] = set()
        for row in tools:
            name = str(row["name"] or "")
            arguments = str(row["arguments_json"] or "")
            if name in {"bash", "bash_batch", "read_file", "read_files"}:
                stats["commands"] += 1
            if arguments in seen:
                stats["retries"] += 1
            seen.add(arguments)
            try:
                result_value = json.loads(row["result_json"] or "{}")
            except (TypeError, ValueError):
                result_value = {}
            error = str(result_value.get("error") or "")
            output = str(result_value.get("output") or "")
            if error or output.startswith("Error:") or result_value.get("state") == "failed":
                if name in {"bash", "bash_batch", "read_file", "read_files"}:
                    stats["command_failures"] += 1
        events = list(connection.execute(
            "SELECT kind, payload_json FROM events ORDER BY rowid"))
        ttft = []
        for row in events:
            if row["kind"] != "model_completed":
                continue
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except (TypeError, ValueError):
                continue
            value = (payload.get("metrics") or {}).get("ttft_seconds")
            if type(value) in (int, float) and value >= 0:
                ttft.append(float(value))
        if ttft:
            ttft.sort()
            stats["ttft_seconds"] = round(ttft[len(ttft) // 2], 3)
        for row in events:
            if row["kind"] != "model_started":
                continue
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except (TypeError, ValueError):
                continue
            value = payload.get("estimated_request_tokens")
            if type(value) is int and value > stats["context_peak_tokens"]:
                stats["context_peak_tokens"] = value
            stats["context_window_tokens"] = payload.get("context_window_tokens")
            stats["estimated_request_tokens"] = value
    except sqlite3.Error:
        pass
    finally:
        connection.close()
    return stats


def external_context(limit: int = 12000) -> dict[str, Any]:
    """Return the durable notes and tool ledgers outside any conversation."""
    status = read_status()
    sections: list[dict[str, Any]] = []
    seen: set[str] = set()
    for worker in status.get("workers", []):
        challenge = str(worker.get("challenge_code") or "").strip()
        work_value = str(worker.get("work_dir") or "").strip()
        if not challenge or challenge in seen or not work_value:
            continue
        work_dir = Path(work_value).expanduser().resolve()
        try:
            inside = work_dir.is_relative_to(ROOT.resolve())
        except AttributeError:
            inside = str(work_dir).lower().startswith(str(ROOT.resolve()).lower())
        if not inside:
            continue
        seen.add(challenge)
        notes_path = work_dir / "notes" / f"{challenge}.md"
        if not notes_path.is_file():
            notes_path = work_dir / "notes.md"
        sections.append({
            "challenge_code": challenge,
            "worker_id": str(worker.get("worker_id") or ""),
            "mode": str(worker.get("mode") or ""),
            "work_dir": str(work_dir),
            "notes_path": str(notes_path),
            "notes": _tail_text(notes_path, limit),
            "ledger_path": str(work_dir / "ledger.md"),
            "ledger": _tail_text(work_dir / "ledger.md", limit),
        })
    return {"available": bool(sections), "sections": sections,
            "count": len(sections)}


def _worker_location(worker_id: str) -> tuple[dict[str, Any] | None, Path | None]:
    """Resolve one live worker and its repository-scoped work directory."""
    status = read_status()
    worker = next((item for item in status.get("workers", [])
                   if str(item.get("worker_id") or "") == worker_id), None)
    if worker is None:
        return None, None
    work_value = str(worker.get("work_dir") or "").strip()
    work_dir = Path(work_value).expanduser().resolve() if work_value else None
    if work_dir is not None:
        try:
            inside = work_dir.is_relative_to(ROOT.resolve())
        except AttributeError:
            inside = str(work_dir).lower().startswith(str(ROOT.resolve()).lower())
        if not inside:
            work_dir = None
    return worker, work_dir


def worker_detail(worker_id: str, challenge: str = "",
                  limit: int = 120) -> dict[str, Any]:
    """Project one worker's conversation, logs, notes, and related router events."""
    worker_id = str(worker_id or "").strip()
    challenge = str(challenge or "").strip()
    worker, work_dir = _worker_location(worker_id)
    if worker is None:
        return {"available": False, "reason": "worker_not_found",
                "worker_id": worker_id, "challenge_code": challenge}
    if work_dir is None:
        return {"available": False, "reason": "work_dir_missing",
                "worker_id": worker_id, "challenge_code": challenge}
    return {
        "available": True,
        "worker": worker,
        "conversation": _worker_messages(work_dir, limit),
        "stats": _worker_stats(work_dir),
        "worker_log": _tail_text(work_dir / "worker.log"),
        "notes": _tail_text(work_dir / "notes.md", 12_000),
        "ledger": _tail_text(work_dir / "ledger.md", 12_000),
        "related_events": _related_events(challenge, worker_id),
    }


def trace_page(after: Any = 0, limit: Any = 300) -> dict[str, Any]:
    """Read one page of router board events in the shared trace envelope."""
    return trace_stream.router_trace_page(db_path(), after, limit)


def worker_trace_page(worker_id: str, after: Any = 0,
                      limit: Any = 300) -> dict[str, Any]:
    """Read one page of a worker's runtime journal trace."""
    worker_id = str(worker_id or "").strip()
    worker, work_dir = _worker_location(worker_id)
    if worker is None:
        return {"available": False, "source": "worker", "reason": "worker_not_found",
                "worker_id": worker_id, "events": [], "rows": [],
                "cursor": 0, "has_more": False}
    if work_dir is None:
        return {"available": False, "source": "worker", "reason": "work_dir_missing",
                "worker_id": worker_id, "events": [], "rows": [],
                "cursor": 0, "has_more": False}
    payload = trace_stream.runtime_trace_page(
        work_dir / "runtime.sqlite3", "", after, limit)
    payload["worker_id"] = worker_id
    payload["challenge_code"] = str(worker.get("challenge_code") or "")
    payload["worker_state"] = str(worker.get("state") or "")
    return payload


_THINK_EVENT_KINDS = (
    "commander_requested",
    "router_commander",
    "router_commander_failed",
    "router_commander_merge",
    "router_directive",
    "router_operator_directive",
    "router_worker_message",
)


def _bounded_int(value: Any, default: int, low: int, high: int) -> int:
    """Coerce a query value into an integer inside the allowed range."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _think_text(kind: str, payload: dict[str, Any]) -> tuple[str, str, str]:
    """Summarise one board event as label, headline, and body."""
    if kind == "commander_requested":
        codes = payload.get("challenge_codes") or []
        model = str(payload.get("model") or "").strip()
        return ("指挥官提问",
                "准备思考 · " + str(len(codes)) + " 题",
                "模型 " + (model or "未指定"))
    if kind == "router_commander":
        thought = str(payload.get("thought") or "").strip()
        reasoning = str(payload.get("reasoning") or "").strip()
        content = str(payload.get("content") or "").strip()
        body = reasoning if reasoning and reasoning != thought else content
        lines = []
        for item in payload.get("decisions") or []:
            if not isinstance(item, dict):
                continue
            lines.append(" ".join(
                str(item.get(key) or "") for key in
                ("challenge_code", "action", "reason") if item.get(key)))
        if lines:
            body = (body + "\n\n" if body else "") + "决策：\n" + "\n".join(lines)
        return ("模型思考", thought or "（无结论）", body)
    if kind == "router_commander_failed":
        return ("指挥官失败", str(payload.get("error") or "未知错误"), "")
    if kind == "router_commander_merge":
        accepted = payload.get("accepted") or []
        rejected = payload.get("rejected") or []
        return ("合并结果",
                "接受 " + str(len(accepted)) + " · 拒绝 " + str(len(rejected)), "")
    if kind == "router_decision":
        source = str(payload.get("source") or "rules")
        label = "判定 · 模型" if source == "model" else "判定 · 规则"
        head = " ".join(str(payload.get(key) or "") for key in
                        ("challenge_code", "worker_id", "action")
                        if payload.get(key))
        return (label, head or "—", str(payload.get("reason") or ""))
    if kind == "router_directive":
        head = " ".join(str(payload.get(key) or "") for key in
                        ("action", "challenge_code", "worker_id")
                        if payload.get(key))
        return ("投递指令", head or "—", str(payload.get("reason") or ""))
    if kind == "router_worker_message":
        head = str(payload.get("challenge_code")
                   or payload.get("worker_id") or "Worker")
        return ("Worker 来信", head, _worker_update_text(payload))
    if kind == "router_operator_directive":
        text = str(payload.get("text") or "")
        return ("操作员指令", text[:60] or "—", text)
    return (kind, "", "")


_WORKER_STATUS_WORDS = {
    "completed": "已完成",
    "max_turns": "已到轮次上限",
    "incomplete": "未完成",
    "cancelled": "已取消",
    "timeout": "已超时",
    "llm_error": "模型报错",
    "running": "进行中",
}


def _worker_update_text(payload: dict[str, Any]) -> str:
    """Turn a worker's telemetry line into something an operator can read.

    The worker posts "turn=7 tools=5 status=max_turns last=bash,bash_batch";
    the panel used to print it verbatim next to real prose.
    """
    raw = str(payload.get("text") or payload.get("message") or "").strip()
    turn = payload.get("turn")
    calls = payload.get("tool_calls")
    status = str(payload.get("status") or "").strip().lower()
    head = []
    if isinstance(turn, int):
        head.append(f"第 {turn} 轮")
    if isinstance(calls, int):
        head.append(f"{calls} 次工具")
    if status:
        head.append(_WORKER_STATUS_WORDS.get(status, status))
    lines = [" · ".join(head)] if head else []
    tools = [name.strip() for name in
             str(payload.get("last") or "").split(",") if name.strip()]
    if not tools:
        match = re.search(r"last=([^\s]+)", raw)
        tools = [name for name in (match.group(1).split(",") if match else [])
                 if name]
    if tools:
        lines.append("最后工具：" + "、".join(tools))
    elif raw.endswith(" reply"):
        lines.append("本轮只回话，没有调用工具")
    return "\n".join(lines) or raw or "（无内容）"


def _think_entry(row: Any) -> dict[str, Any] | None:
    """Project one board event into a stream entry, or skip it."""
    seq, kind, payload_json, created_at = row
    try:
        payload = json.loads(payload_json or "{}")
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    if (str(kind) == "router_decision"
            and str(payload.get("source") or "rules") != "model"):
        return None
    label, head, text = _think_text(str(kind), payload)
    return {"key": "e:" + str(seq), "cursor": int(seq), "at": created_at,
            "kind": str(kind), "label": label, "head": head, "text": text}


def _think_body(text: str) -> str:
    """Drop the tool-call markup so the panel keeps the model own words."""
    marker = text.find("DSML")
    if marker > 0:
        cut = text.rfind("<", 0, marker)
        text = text[:cut] if cut > 0 else text[:marker]
    text = text.replace("</think>", "").replace("<think>", "")
    return text.lstrip("}]").strip()


def think_page(after: Any = 0, limit: Any = 200) -> dict[str, Any]:
    """Read one incremental page of router thinking entries from the board."""
    after_value = _bounded_int(after, 0, 0, 1 << 62)
    limit_value = _bounded_int(limit, 200, 1, 500)
    empty = {"available": False, "source": "router", "entries": [],
             "cursor": after_value, "has_more": False, "streaming": False}
    connection = _connect_readonly(db_path())
    if connection is None:
        empty["reason"] = "board_missing"
        return empty
    placeholders = ",".join("?" for _ in _THINK_EVENT_KINDS)
    condition = (
        "kind IN (" + placeholders + ") OR (kind = 'router_decision' "
        "AND json_valid(payload_json) "
        "AND json_extract(payload_json, '$.source') = 'model')"
    )
    try:
        if after_value <= 0:
            rows = list(connection.execute(
                "SELECT seq, kind, payload_json, created_at FROM events "
                "WHERE " + condition + " ORDER BY seq DESC LIMIT ?",
                (*_THINK_EVENT_KINDS, limit_value + 1)))
            rows.reverse()
            if len(rows) > limit_value:
                rows = rows[1:]
        else:
            rows = list(connection.execute(
                "SELECT seq, kind, payload_json, created_at FROM events "
                "WHERE (" + condition + ") AND seq>? ORDER BY seq LIMIT ?",
                (*_THINK_EVENT_KINDS, after_value, limit_value + 1)))
    except sqlite3.Error as exc:
        empty["reason"] = "board_invalid"
        empty["error"] = str(exc)[:300]
        return empty
    finally:
        connection.close()
    has_more = len(rows) > limit_value
    rows = rows[:limit_value]
    entries = []
    for row in rows:
        entry = _think_entry(row)
        if entry is not None:
            entries.append(entry)
    cursor = int(rows[-1][0]) if rows else after_value
    streaming = bool(rows) and str(rows[-1][1]) == "commander_requested"
    return {"available": True, "source": "router", "entries": entries,
            "cursor": cursor, "has_more": has_more, "streaming": streaming}


def _worker_think_session(path: Path) -> str:
    """Return the worker runtime session that holds the newest messages."""
    try:
        connection = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0)
        connection.row_factory = sqlite3.Row
    except sqlite3.Error:
        return ""
    try:
        row = connection.execute(
            "SELECT session_id FROM messages GROUP BY session_id "
            "ORDER BY MAX(ordinal) DESC LIMIT 1").fetchone()
        return str(row["session_id"] or "") if row is not None else ""
    except sqlite3.Error:
        return ""
    finally:
        connection.close()


def _worker_think_streaming(path: Path, session_id: str) -> bool:
    """Report whether the last model call in the journal is still open."""
    if not session_id:
        return False
    try:
        connection = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0)
        connection.row_factory = sqlite3.Row
    except sqlite3.Error:
        return False
    try:
        row = connection.execute(
            "SELECT kind FROM events WHERE session_id=? "
            "AND kind IN ('model_started','model_completed') "
            "ORDER BY sequence DESC LIMIT 1", (session_id,)).fetchone()
        return bool(row is not None and str(row["kind"]) == "model_started")
    except sqlite3.Error:
        return False
    finally:
        connection.close()


def worker_think_page(worker_id: str, after: Any = 0,
                       limit: Any = 200) -> dict[str, Any]:
    """Read one incremental page of a worker's own thinking messages."""
    worker_id = str(worker_id or "").strip()
    after_value = _bounded_int(after, 0, 0, 1 << 62)
    limit_value = _bounded_int(limit, 200, 1, 500)
    worker, work_dir = _worker_location(worker_id)
    if worker is None:
        return {"available": False, "source": "worker", "reason": "worker_not_found",
                "worker_id": worker_id, "entries": [], "cursor": after_value,
                "session_id": "", "has_more": False, "streaming": False}
    if work_dir is None:
        return {"available": False, "source": "worker", "reason": "work_dir_missing",
                "worker_id": worker_id, "entries": [], "cursor": after_value,
                "session_id": "", "has_more": False, "streaming": False}
    path = work_dir / "runtime.sqlite3"
    if not path.is_file():
        return {"available": False, "source": "worker", "reason": "runtime_missing",
                "worker_id": worker_id, "entries": [], "cursor": after_value,
                "session_id": "", "has_more": False, "streaming": False}
    session_id = _worker_think_session(path)
    if not session_id:
        return {"available": True, "source": "worker", "worker_id": worker_id,
                "challenge_code": str(worker.get("challenge_code") or ""),
                "entries": [], "cursor": after_value, "session_id": "",
                "has_more": False, "streaming": False}
    try:
        connection = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0)
        connection.row_factory = sqlite3.Row
    except sqlite3.Error:
        return {"available": False, "source": "worker", "reason": "runtime_unreadable",
                "worker_id": worker_id, "entries": [], "cursor": after_value,
                "session_id": session_id, "has_more": False, "streaming": False}
    try:
        rows = list(connection.execute(
            "SELECT ordinal, source, message_json, created_at FROM messages "
            "WHERE session_id=? AND ordinal>? ORDER BY ordinal LIMIT ?",
            (session_id, after_value, limit_value + 1)))
    except sqlite3.Error as exc:
        return {"available": False, "source": "worker", "reason": "runtime_invalid",
                "error": str(exc)[:300], "worker_id": worker_id, "entries": [],
                "cursor": after_value, "session_id": session_id,
                "has_more": False, "streaming": False}
    finally:
        connection.close()
    has_more = len(rows) > limit_value
    rows = rows[:limit_value]
    entries = []
    for row in rows:
        try:
            message = json.loads(row["message_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(message, dict):
            continue
        if str(message.get("role") or "") != "assistant":
            continue
        text = _think_body(_message_text(message)[:8000])
        if not text.strip():
            continue
        entries.append({
            "key": "m:" + str(row["ordinal"]),
            "cursor": int(row["ordinal"]),
            "at": row["created_at"],
            "kind": "assistant",
            "label": "模型输出",
            "head": "",
            "text": text,
        })
    cursor = entries[-1]["cursor"] if entries else after_value
    return {"available": True, "source": "worker", "worker_id": worker_id,
            "challenge_code": str(worker.get("challenge_code") or ""),
            "entries": entries, "cursor": cursor, "session_id": session_id,
            "has_more": has_more,
            "streaming": _worker_think_streaming(path, session_id)}


def platform_config() -> dict[str, Any]:
    """Return Router platform arguments, or an empty dict when unconfigured."""
    benchmark_base = os.environ.get("BENCHMARK_BASE_URL", "").strip()
    benchmark_token = os.environ.get("BENCHMARK_TOKEN", "").strip()
    if benchmark_base and benchmark_token:
        return {"style": "legacy", "base": benchmark_base,
                "token_env": "BENCHMARK_TOKEN"}
    ctfy_base = (os.environ.get("CTFY_PLATFORM_URL", "").strip()
                 or os.environ.get("CTFY_BASE_URL", "").strip())
    ctfy_token = os.environ.get("CTFY_TOKEN", "").strip()
    competition = os.environ.get("CTFY_COMPETITION_ID", "").strip()
    if ctfy_base and ctfy_token and competition:
        return {"style": "ctfy", "base": ctfy_base,
                "token_env": "CTFY_TOKEN", "competition": competition}
    return {}


def _platform_document_path() -> Path | None:
    configured = os.environ.get("CTF_PLATFORM_DOC", "").strip()
    if not configured:
        return None
    try:
        document = Path(configured).expanduser().resolve()
        if not document.is_file():
            return None
        with document.open("rb") as stream:
            stream.read(1)
    except (OSError, RuntimeError, ValueError):
        return None
    return document


def worker_command() -> str:
    python = Path(sys.executable).resolve()
    worker = ROOT / "harness" / "tools" / "ctf_worker_main.py"
    return (f"{python} {worker} --work-dir {{work_dir}} "
            "--challenge {challenge_code} --worker-id {worker_id} "
            "--intent-id {intent_id} --task-json {task_json}")


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2),
                         encoding="utf-8")
    temporary.replace(path)


def _read_pid(path: Path) -> int:
    try:
        return int(path.read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        return 0


def _watchdog_paths(status: Path) -> tuple[Path, Path, Path, Path]:
    return (
        status.with_name("router_watchdog.pid"),
        status.with_name("router_watchdog_spec.json"),
        status.with_name("router_watchdog_state.json"),
        status.with_name(WATCHDOG_STOP_FILE),
    )


def launch(seed_sessions: list[str] | None = None, *,
           workers: int = 0, active_slots: int = 3,
           work_root: str | Path | None = None) -> dict[str, Any]:
    """Start one watched Router subprocess if it is not already running."""
    if isinstance(workers, bool):
        raise ValueError("workers must be zero or between 1 and 64")
    try:
        worker_count = int(workers)
    except (TypeError, ValueError):
        raise ValueError("workers must be zero or between 1 and 64") from None
    if isinstance(workers, float) and not workers.is_integer():
        raise ValueError("workers must be zero or between 1 and 64")
    if not 0 <= worker_count <= 64:
        raise ValueError("workers must be zero or between 1 and 64")
    current = read_status()
    status = status_path()
    db = db_path()
    pid_path, spec_path, _state_path, stop_path = _watchdog_paths(status)
    existing_watchdog = _read_pid(pid_path)
    if current.get("running") and existing_watchdog and pid_alive(existing_watchdog):
        return {"ok": True, "already_running": True, "pid": current.get("pid"),
                "watchdog_pid": existing_watchdog,
                "status_path": str(status)}
    config = platform_config()
    if not config:
        return {"ok": False, "reason": "platform_not_configured"}
    platform_document = _platform_document_path()
    if platform_document is None:
        return {"ok": False, "reason": "platform_document_not_configured"}
    if current.get("stopped") or current.get("halted") or current.get("task_finished"):
        # An explicit launch after a finished run must not be mistaken for a
        # watchdog retirement signal. Keep the old snapshot for inspection,
        # then let the watchdog start a new router process.
        try:
            status.replace(status.with_name("router_status.previous.json"))
        except OSError:
            pass
    configured_root = os.environ.get("CTF_ROUTER_WORK_ROOT", "").strip()
    root = (Path(work_root).expanduser() if work_root else
            Path(configured_root).expanduser() if configured_root else
            ROOT / "_temp" / "live" / "work")
    root.mkdir(parents=True, exist_ok=True)
    status.parent.mkdir(parents=True, exist_ok=True)
    python = str(Path(sys.executable).resolve())
    try:
        budget_scale = float(os.environ.get("CTF_ROUTER_BUDGET_SCALE", "6"))
    except ValueError:
        budget_scale = 6.0
    command = [
        python, "-m", "adapters.ctf.ctf_router",
        "--api-style", config["style"],
        "--platform-base", config["base"],
        "--token-env", config["token_env"],
        "--workers", str(worker_count),
        "--active-slots", str(max(1, min(3, int(active_slots)))),
        "--budget-scale", str(budget_scale),
        "--work-root", str(root),
        "--db", str(db),
        "--status", str(status),
        "--command", worker_command(),
    ]
    if (os.environ.get("CTF_ROUTER_COMMANDER", "1").strip() != "0"
            and (os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY"))):
        command += [
            "--commander",
            "--commander-interval",
            os.environ.get("CTF_ROUTER_COMMANDER_INTERVAL", "60"),
        ]
    if config.get("competition"):
        command += ["--competition-id", str(config["competition"])]
    for item in seed_sessions or ():
        command += ["--seed-session", str(item)]
    log_path = status.parent / "router.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    _write_json(spec_path, {
        "argv": command,
        "cwd": str(ROOT),
        "status_path": str(status),
        "state_path": str(status.with_name("router_watchdog_state.json")),
        "log_path": str(log_path),
        "stop_path": str(stop_path),
        "stale_seconds": WATCHDOG_STALE_SECONDS,
        "poll_seconds": WATCHDOG_POLL_SECONDS,
        "startup_grace_seconds": WATCHDOG_STARTUP_GRACE_SECONDS,
        "max_restarts": WATCHDOG_MAX_RESTARTS,
    })
    try:
        stop_path.unlink()
    except OSError:
        pass
    watchdog_log = status.parent / "router_watchdog.log"
    log = watchdog_log.open("ab")
    popen_options = {"start_new_session": os.name != "nt"}
    if os.name == "nt":
        # Keep the governor and its watchdog alive when the console closes.
        popen_options["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS)
    watchdog_command = [
        python, "-m", "adapters.ctf.ctf_router.watchdog",
        "--spec", str(spec_path),
    ]
    launch_environment = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            [str(SOURCE_ROOT), str(ROOT), os.environ.get("PYTHONPATH", "")]),
        "CTF_PLATFORM_DOC": str(platform_document),
    }
    try:
        process = subprocess.Popen(
            watchdog_command, cwd=str(ROOT), env=launch_environment,
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            **popen_options)
    except OSError as exc:
        log.close()
        return {"ok": False, "reason": "start_failed", "error": str(exc)[:300]}
    log.close()
    try:
        pid_path.write_text(str(process.pid), encoding="utf-8")
    except OSError:
        pass
    observed = current
    deadline = time.time() + 5.0
    while time.time() < deadline:
        observed = read_status()
        if observed.get("running"):
            break
        time.sleep(0.1)
    return {"ok": True, "pid": observed.get("pid"),
            "watchdog_pid": process.pid, "already_running": False,
            "log": str(watchdog_log), "router_log": str(log_path),
            "status_path": str(status), "db_path": str(db),
            "process": process}


def stop(process: subprocess.Popen | None) -> None:
    """Ask the watchdog to stop cleanly, then reap any remaining processes."""
    status = status_path()
    _pid_path, _spec_path, _state_path, stop_path = _watchdog_paths(status)
    try:
        stop_path.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        pass
    pid = process.pid if process is not None else _read_pid(
        status.with_name("router_watchdog.pid"))
    stopped = False
    if process is not None:
        try:
            process.wait(timeout=WATCHDOG_STOP_TIMEOUT_SECONDS)
            stopped = True
        except subprocess.TimeoutExpired:
            pass
        except OSError:
            stopped = not pid_alive(pid)
    elif pid:
        deadline = time.monotonic() + WATCHDOG_STOP_TIMEOUT_SECONDS
        while time.monotonic() < deadline and pid_alive(pid):
            time.sleep(0.1)
        stopped = not pid_alive(pid)

    if not stopped and pid and pid_alive(pid):
        # The watchdog owns a separate session from the Router, so its process
        # group cannot reap the Router or Workers. Stop supervision first.
        terminate_tree(pid)

    _force_stop_runtime(_read_json(status))
    if process is not None:
        try:
            process.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass


def _force_stop_runtime(status: dict[str, Any]) -> None:
    """Reap Router and active Worker groups left after watchdog shutdown."""
    try:
        router_pid = int(status.get("pid") or 0)
    except (TypeError, ValueError):
        router_pid = 0
    if router_pid and pid_alive(router_pid):
        terminate_tree(router_pid)
    for worker in status.get("workers", []):
        if not isinstance(worker, dict):
            continue
        if str(worker.get("state") or "") not in {
                "running", "scouting", "starting"}:
            continue
        try:
            worker_pid = int(worker.get("pid") or 0)
        except (TypeError, ValueError):
            continue
        if worker_pid and pid_alive(worker_pid):
            terminate_tree(worker_pid)


__all__ = [
    "db_path", "external_context", "launch", "platform_config", "read_board",
    "read_status", "snapshot", "status_path", "stop", "trace_page",
    "worker_command", "worker_detail", "worker_trace_page",
]
