"""Durable, cursor-paged mailboxes for coordinating agents.

A mailbox is an opaque target name (a worker id, a session id, a commander
channel) and a monotonic sequence within one SQLite file.  Producers append
messages; consumers poll from a cursor and optionally acknowledge what they
have applied.  The store is domain-neutral: kind and payload carry whatever
the caller needs.

Typical cross-process use:

- the supervisor opens the store and posts a directive for ``worker-1``;
- the worker process opens the same file and polls its mailbox at a boundary;
- the worker acknowledges the sequence after applying the directive.

SQLite WAL and a busy timeout make concurrent readers and one writer from
separate processes safe without a coordinator.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from functools import partial
from pathlib import Path
from typing import Any, Callable, Mapping

from ..storage.sqlite_util import checkpoint_wal, open_sqlite
from ..storage_common import bounded_after as _bounded_after, bounded_limit

DEFAULT_LIMIT = 100
MAX_LIMIT = 1000
MAX_PAYLOAD_CHARS = 64 * 1024
MAX_MESSAGE_CHARS = 800
MESSAGE_KINDS = frozenset({"note", "question", "answer"})
_ROUTER_ALIASES = frozenset({"commander", "main", "router"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS mailboxes (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    mailbox TEXT NOT NULL,
    sender TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    consumed_at REAL
);
CREATE INDEX IF NOT EXISTS mailboxes_by_target
    ON mailboxes(mailbox, seq);
"""


class MailboxError(RuntimeError):
    """A mailbox operation was rejected or the store is unreadable."""


_bounded_limit = partial(bounded_limit, default=DEFAULT_LIMIT, maximum=MAX_LIMIT)


def _require_name(value: Any, label: str) -> str:
    name = str(value or "").strip()
    if not name:
        raise MailboxError(f"{label} must be non-empty")
    if len(name) > 200:
        raise MailboxError(f"{label} is too long")
    return name


def _encode_payload(payload: Mapping[str, Any]) -> str:
    if not isinstance(payload, Mapping):
        raise MailboxError("mailbox payload must be an object")
    try:
        text = json.dumps(dict(payload), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise MailboxError("mailbox payload must be JSON-serializable") from exc
    if len(text) > MAX_PAYLOAD_CHARS:
        raise MailboxError("mailbox payload exceeds the size limit")
    return text


class MailboxStore:
    """One SQLite-backed set of named mailboxes."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        db: sqlite3.Connection | None = None
        try:
            db = open_sqlite(
                self.path,
                busy_timeout_ms=5000,
                synchronous="NORMAL",
                foreign_keys=False,
                isolation_level="",
                check_same_thread=False,
            )
            db.executescript(_SCHEMA)
            db.commit()
            self._db = db
        except sqlite3.Error as exc:
            if db is not None:
                try:
                    db.close()
                except sqlite3.Error:
                    pass
            raise MailboxError(f"cannot open mailbox store: {exc}") from exc

    def post(self, mailbox: Any, *, sender: Any, kind: Any,
             payload: Mapping[str, Any] | None = None,
             created_at: float | None = None,
             resolver: Callable[[], list[str]] | None = None) -> dict[str, Any]:
        """Append one message and return its durable record.

        A mailbox of ``*`` fans out through ``resolver`` in this process.
        The table schema stays one row per recipient.
        """
        raw_target = str(mailbox or "").strip()
        if raw_target == "*":
            with self._lock:
                return self._broadcast(
                    sender=sender, kind=kind, payload=payload,
                    created_at=created_at, resolver=resolver)
        target = _require_name(mailbox, "mailbox")
        origin = _require_name(sender, "sender")
        message_kind = _require_name(kind, "kind")
        body_value = {} if payload is None else payload
        body = _encode_payload(body_value)
        created = float(created_at if created_at is not None else time.time())
        with self._lock:
            try:
                with self._db:
                    cursor = self._db.execute(
                        "INSERT INTO mailboxes(mailbox,sender,kind,payload_json,"
                        "created_at) VALUES (?,?,?,?,?)",
                        (target, origin, message_kind, body, created))
                    sequence = int(cursor.lastrowid)
            except sqlite3.Error as exc:
                raise MailboxError(f"cannot append mailbox message: {exc}") from exc
        return {
            "seq": sequence, "mailbox": target, "sender": origin,
            "kind": message_kind, "payload": dict(body_value),
            "created_at": created, "consumed_at": None,
        }

    def _broadcast(self, *, sender: Any, kind: Any,
                   payload: Mapping[str, Any] | None,
                   created_at: float | None,
                   resolver: Callable[[], list[str]] | None) -> dict[str, Any]:
        message_kind = _require_name(kind, "kind")
        if message_kind not in MESSAGE_KINDS:
            raise MailboxError("kind must be note, question, or answer")
        names: list[str] = []
        if resolver is not None:
            for name in resolver() or []:
                text = str(name or "").strip()
                if text and text != "*":
                    names.append(text)
        correlation = ""
        if isinstance(payload, Mapping) and payload.get("correlation_id"):
            correlation = str(payload.get("correlation_id"))[:80]
        if not correlation:
            correlation = uuid.uuid4().hex
        if not names:
            return {"broadcast": True, "correlation_id": correlation, "messages": []}
        base = dict(payload or {})
        base["correlation_id"] = correlation
        messages = [
            self.post(name, sender=sender, kind=message_kind, payload=base,
                      created_at=created_at)
            for name in names]
        return {"broadcast": True, "correlation_id": correlation,
                "messages": messages}

    def poll(self, mailbox: Any, after: Any = 0,
             limit: Any = DEFAULT_LIMIT, *,
             unconsumed: bool = False) -> dict[str, Any]:
        """Read messages after ``after`` in sequence order."""
        target = _require_name(mailbox, "mailbox")
        cursor = _bounded_after(after)
        size = _bounded_limit(limit)
        query = ("SELECT seq,mailbox,sender,kind,payload_json,created_at,"
                 "consumed_at FROM mailboxes WHERE mailbox=? AND seq>?")
        if unconsumed:
            query += " AND consumed_at IS NULL"
        query += " ORDER BY seq LIMIT ?"
        with self._lock:
            try:
                rows = list(self._db.execute(query, (target, cursor, size + 1)))
            except sqlite3.Error as exc:
                raise MailboxError(f"cannot read mailbox: {exc}") from exc
        has_more = len(rows) > size
        rows = rows[:size]
        messages = [self._decode(row) for row in rows]
        next_cursor = messages[-1]["seq"] if messages else cursor
        return {"mailbox": target, "messages": messages,
                "cursor": next_cursor, "has_more": has_more}

    def take(self, mailbox: Any,
             limit: Any = DEFAULT_LIMIT) -> dict[str, Any]:
        """Read unconsumed messages and acknowledge them atomically in one transaction.

        Consumers call this at a safe boundary, before applying the returned
        messages.  A crash between the acknowledgement and the effect loses
        that batch, so callers that need replay should poll and consume
        separately.
        """
        target = _require_name(mailbox, "mailbox")
        size = _bounded_limit(limit)
        query = ("SELECT seq,mailbox,sender,kind,payload_json,created_at,"
                 "consumed_at FROM mailboxes WHERE mailbox=? AND seq>? "
                 "AND consumed_at IS NULL ORDER BY seq LIMIT ?")
        with self._lock:
            try:
                self._db.execute("BEGIN IMMEDIATE")
                rows = list(self._db.execute(query, (target, 0, size + 1)))
                has_more = len(rows) > size
                rows = rows[:size]
                messages = [self._decode(row) for row in rows]
                next_cursor = messages[-1]["seq"] if messages else 0
                if messages:
                    self._db.execute(
                        "UPDATE mailboxes SET consumed_at=? "
                        "WHERE mailbox=? AND seq<=? AND consumed_at IS NULL",
                        (time.time(), target, next_cursor))
                self._db.commit()
            except Exception as exc:
                try:
                    self._db.rollback()
                except sqlite3.Error:
                    pass
                if isinstance(exc, MailboxError):
                    raise
                if isinstance(exc, sqlite3.Error):
                    raise MailboxError(f"cannot take mailbox: {exc}") from exc
                raise
        return {"mailbox": target, "messages": messages,
                "cursor": next_cursor, "has_more": has_more}

    def consume(self, mailbox: Any, through_seq: Any) -> int:
        """Mark every message up to ``through_seq`` as applied.

        Returns the number of rows that changed.  Already-consumed rows and
        later sequences are left untouched, so retrying an acknowledgement is
        idempotent.
        """
        target = _require_name(mailbox, "mailbox")
        cursor = _bounded_after(through_seq)
        if cursor <= 0:
            return 0
        with self._lock:
            try:
                with self._db:
                    changed = self._db.execute(
                        "UPDATE mailboxes SET consumed_at=? "
                        "WHERE mailbox=? AND seq<=? AND consumed_at IS NULL",
                        (time.time(), target, cursor)).rowcount
            except sqlite3.Error as exc:
                raise MailboxError(f"cannot consume mailbox: {exc}") from exc
        return int(changed or 0)

    @staticmethod
    def _decode(row: sqlite3.Row) -> dict[str, Any]:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except ValueError as exc:
            raise MailboxError("mailbox payload is corrupt") from exc
        return {
            "seq": row["seq"], "mailbox": row["mailbox"],
            "sender": row["sender"], "kind": row["kind"],
            "payload": payload if isinstance(payload, dict) else {},
            "created_at": row["created_at"], "consumed_at": row["consumed_at"],
        }

    def close(self) -> None:
        with self._lock:
            try:
                checkpoint_wal(self._db)
            finally:
                try:
                    self._db.close()
                except sqlite3.Error:
                    pass


def send_message(path: str | Path, *, sender: Any, recipient: Any, text: Any,
                 kind: Any = "note",
                 extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Send one bounded message from an agent to a commander or a peer.

    ``commander`` and ``main`` are aliases for the conventional ``router``
    mailbox.  The sender cannot message itself, and caller-supplied ``extra``
    fields are limited to short text so a message cannot smuggle a large
    payload.
    """
    origin = _require_name(sender, "sender")
    target = str(recipient or "").strip()
    if target.lower() in _ROUTER_ALIASES:
        target = "router"
    target = _require_name(target, "recipient")
    if target == origin:
        raise MailboxError("cannot send a message to the sender")
    body = " ".join(str(text or "").split())
    if not body:
        raise MailboxError("message text must be non-empty")
    if len(body) > MAX_MESSAGE_CHARS:
        raise MailboxError(
            f"message text exceeds {MAX_MESSAGE_CHARS} characters")
    message_kind = str(kind or "note").strip().lower()
    if message_kind not in MESSAGE_KINDS:
        raise MailboxError("kind must be note, question, or answer")
    payload: dict[str, Any] = {"text": body, "to": target}
    for key, value in (extra or {}).items():
        if isinstance(value, str) and value.strip():
            payload[str(key)[:40]] = value.strip()[:200]
    store = MailboxStore(path)
    try:
        return store.post(target, sender=origin, kind=message_kind,
                          payload=payload)
    finally:
        store.close()


# 表示“打断正在运行的 worker”而非普通备注/提问的消息类型。
_INTERRUPT_KINDS = frozenset(
    {"command", "cancel", "abort", "interrupt", "stop"})
_INTERRUPT_PAYLOAD_FLAGS = ("interrupt", "cancel", "abort", "stop")
_INTERRUPT_TRUTHY = frozenset({"1", "true", "yes", "on"})


def message_is_interrupt(message: Mapping[str, Any]) -> bool:
    """Classify a stored mailbox record as carrying an interrupt request.

    判定来源：打断类消息类型，或 payload 中一个真值打断标志。备注/提问/回答
    这类普通消息返回 False。纯函数，不落盘、不消费消息。
    """
    kind = str(message.get("kind") or "").strip().lower()
    if kind in _INTERRUPT_KINDS:
        return True
    payload = message.get("payload")
    if isinstance(payload, Mapping):
        for flag in _INTERRUPT_PAYLOAD_FLAGS:
            value = payload.get(flag)
            if isinstance(value, bool):
                if value:
                    return True
            elif isinstance(value, str):
                if value.strip().lower() in _INTERRUPT_TRUTHY:
                    return True
    return False


def route_worker_message(*, running: bool, instruction: str,
                         queue: list[str],
                         kind: str = "note",
                         interrupt: bool = False,
                         payload: Mapping[str, Any] | None = None
                         ) -> dict[str, Any]:
    """Queue work for a running worker, or resume a stopped one on this text.

    ``interrupt`` 报告这条消息是否请求打断运行中的 worker：显式标志优先，
    其次由打断类类型或 payload 真值标志推导。旧调用方只传 running/
    instruction/queue 仍兼容；返回映射是旧结构的超集。
    """
    text = str(instruction or "")
    interrupted = bool(interrupt) or message_is_interrupt(
        {"kind": kind, "payload": payload})
    if running:
        queue.append(text)
        return {"action": "queue", "interrupt": interrupted, "prompt": None}
    return {"action": "resume", "interrupt": interrupted, "prompt": text}


def post_completion(store: MailboxStore, *, mailbox: Any, sender: Any,
                    receipt: Mapping[str, Any], kind: Any = "note") -> dict[str, Any]:
    """Post a structured child receipt without embedding a long result body."""
    message_kind = str(kind or "note").strip().lower()
    if message_kind not in {"note", "answer"}:
        raise MailboxError("kind must be note or answer")
    body = {key: receipt[key] for key in receipt if key != "body"}
    summary = str(body.get("summary") or "")
    result_ref = str(body.get("result_ref") or "")
    if result_ref:
        summary = summary[:180]
        text = (summary + " ref=" + result_ref).strip()
    else:
        text = summary
    text = " ".join(text.split())[:MAX_MESSAGE_CHARS]
    payload = {
        "text": text,
        "status": body.get("status", ""),
        "summary": summary[:MAX_MESSAGE_CHARS],
        "result_ref": result_ref[:200],
        "usage": body.get("usage") if isinstance(body.get("usage"), Mapping) else {},
    }
    return store.post(mailbox, sender=sender, kind=message_kind, payload=payload)


__all__ = [
    "DEFAULT_LIMIT", "MAX_LIMIT", "MAX_MESSAGE_CHARS", "MESSAGE_KINDS",
    "MailboxError", "MailboxStore", "message_is_interrupt", "post_completion",
    "route_worker_message", "send_message",
]
