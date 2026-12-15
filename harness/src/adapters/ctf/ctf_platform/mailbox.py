"""Agent mailbox and router fleet status tools (platform-only channels).

The message counter, lock and delivery callable are injected explicitly; this
module keeps no module-level mutable state. The core loop never calls these
functions directly: they reach the run only through the platform tool bindings
registered by the assembly layer (C15).
"""
from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from oi_core.orchestration import MailboxError

Deliver = Callable[..., Mapping[str, Any]]


@dataclass
class MessageBudget:
    """Per-run bounded send_message counter; never shared across runs."""

    max_messages: int
    counter: dict[str, int] = field(default_factory=lambda: {"sent": 0})
    lock: threading.Lock = field(default_factory=threading.Lock)

    def acquire(self) -> bool:
        with self.lock:
            if self.counter["sent"] >= self.max_messages:
                return False
            self.counter["sent"] += 1
            return True

    def release(self) -> None:
        with self.lock:
            self.counter["sent"] = max(0, self.counter["sent"] - 1)


def send_agent_message(arguments: Mapping[str, Any], *, deliver: Deliver | None,
                       mailbox_db: str, sender: str, worker_id: str,
                       max_chars: int, kinds: frozenset[str],
                       budget: MessageBudget) -> str:
    """Send a bounded note to the Router or a peer worker through the mailbox."""
    if deliver is None:
        return "Error: the agent mailbox is unavailable in this runtime."
    if not mailbox_db or not sender:
        return ("Error: no agent mailbox is configured for this run; "
                "send_message is unavailable.")
    recipient = str((arguments or {}).get("to") or "").strip()
    text = str((arguments or {}).get("text") or "").strip()
    kind = str((arguments or {}).get("kind") or "note").strip().lower()
    if not recipient:
        return "Error: send_message needs a recipient in to."
    if not text:
        return "Error: send_message needs non-empty text."
    if len(text) > max_chars:
        return f"Error: message text exceeds {max_chars} characters."
    if kind not in kinds:
        return "Error: kind must be note, question, or answer."
    if not budget.acquire():
        return ("Error: this run reached its send_message limit; continue "
                "solving and report candidates with record_answer instead.")
    try:
        record = deliver(
            mailbox_db, sender=sender, recipient=recipient, text=text, kind=kind,
            extra={"worker_id": worker_id})
    except MailboxError as exc:
        budget.release()
        return f"Error: {exc}"
    return (f"Message delivered to {record['mailbox']} "
            f"(seq {record['seq']}).")


def _worker_lines(workers: Sequence[Mapping[str, Any]]) -> list[str]:
    lines = ["workers:"]
    for worker in list(workers)[:8]:
        lines.append(
            "  " + str(worker.get("worker_id") or "?")
            + " " + str(worker.get("state") or "?")
            + " mode=" + str(worker.get("mode") or "?")
            + " challenge=" + str(worker.get("challenge_code") or "-")
            + " intent=" + str(worker.get("intent_id") or "-"))
    return lines


def _challenge_rows(db_value: str, *, connect: Callable[..., Any] | None) -> list[str]:
    if not db_value:
        return []
    try:
        connector = connect or sqlite3.connect
        con = connector(f"file:{Path(db_value).as_posix()}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT code,status,difficulty,flag_count,correct_flags,"
                "assigned_worker FROM challenges "
                "WHERE status IN ('open','leased','parked') "
                "ORDER BY points DESC, code LIMIT 20").fetchall()
        finally:
            con.close()
    except Exception:
        return []
    if not rows:
        return []
    lines = ["challenges:"]
    for code, status, difficulty, flags, correct, worker in rows:
        lines.append(
            f"  {code} {status} {difficulty} "
            f"{correct}/{flags} worker={worker or '-'}")
    return lines


def render_fleet_status(*, status_path: str | None, router_db: str,
                        read_text: Callable[[Any], str] | None = None,
                        connect: Callable[..., Any] | None = None) -> str:
    """Render the router fleet snapshot; inputs come from explicit settings."""
    if not status_path:
        return "Error: no router status path is configured for this console."
    path = Path(status_path).expanduser()
    reader = read_text or path.read_text
    try:
        data = json.loads(reader(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        return f"Error: router status is unavailable: {exc}"
    if not isinstance(data, dict):
        return "Error: router status is not an object."
    workers = data.get("workers") or []
    counts = data.get("counts") or {}
    metrics = data.get("metrics") or {}
    lines = [
        f"tick={data.get('tick')} phase={data.get('phase')} "
        f"active_leases={data.get('active_leases')}/{data.get('active_slots')} "
        f"workers={data.get('active_workers')}/{data.get('max_workers')} "
        f"scouts={data.get('scouts')}",
        "board=" + json.dumps(counts, ensure_ascii=False),
        "queue=" + ", ".join(str(item) for item in (data.get("queue") or [])[:20]),
        *_worker_lines(workers),
        *_challenge_rows(router_db or str(data.get("db") or ""), connect=connect),
    ]
    metrics_line = " ".join(
        f"{key}={metrics[key]}" for key in
        ("solved", "submits", "handoff", "stagnated", "restart_limits",
         "scouts_started", "scout_facts", "commander_calls")
        if key in metrics)
    if metrics_line:
        lines.append("metrics: " + metrics_line)
    return "\n".join(lines)[:5000]
