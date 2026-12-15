"""Durable session input acceptance, idempotency, and steering records."""
from __future__ import annotations

import json
import time
from typing import Any, Mapping

from .contracts import ProtocolError, RunRequest
from .storage_common import RequestIdConflict, RuntimeStoreError, encode_json as _json


class SessionInputStorageMixin:
    """Persist accepted user inputs and their UI events in the runtime journal."""

    @staticmethod
    def _validate_input_identity(kind: str, input_id: str, text: str) -> None:
        if kind not in {"active", "queue", "steer"}:
            raise ValueError("input kind must be active, queue, or steer")
        if (not isinstance(input_id, str) or not input_id or not isinstance(text, str)
                or not text.strip()):
            raise ValueError("input id and text must be non-empty text")

    @staticmethod
    def _prepare_request_record(session_id: str, input_id: str, kind: str, text: str,
                                request: RunRequest | Mapping[str, Any] | None
                                ) -> tuple[str, RunRequest | None]:
        if request is None:
            return "{}", None
        try:
            request_record = (request if isinstance(request, RunRequest)
                              else RunRequest.from_dict(request))
        except ProtocolError as exc:
            raise RuntimeStoreError(f"invalid run request: {exc}") from exc
        if (request_record.request_id != input_id or request_record.session_id != session_id or
                request_record.input_text != text or
                (kind == "steer") != (request_record.operation == "steer")):
            raise RuntimeStoreError("run request does not match its accepted session input")
        return _json(request_record.to_dict()), request_record

    @staticmethod
    def _input_already_accepted(db: Any, input_id: str, session_id: str, kind: str,
                                text: str, request_json: str,
                                request_record: RunRequest | None) -> bool:
        """Return True for an identical replay; raise when the key is bound elsewhere."""
        existing = db.execute("""SELECT session_id,kind,text,request_json FROM session_inputs
            WHERE input_id=?""", (input_id,)).fetchone()
        if existing is None:
            return False
        same_request = (existing["session_id"] == session_id and
                        existing["text"] == text and
                        existing["request_json"] == request_json and
                        (request_record is not None or existing["kind"] == kind))
        if not same_request:
            raise RequestIdConflict("request id is already bound to different input")
        return True

    @staticmethod
    def _insert_accepted_input(db: Any, session_id: str, input_id: str, kind: str,
                               text: str, request_json: str, created: float) -> None:
        row = db.execute("SELECT status FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            raise RuntimeStoreError(f"unknown session {session_id}")
        if row["status"] not in {"idle", "running"}:
            raise RuntimeStoreError(f"cannot accept input while session is {row['status']}")
        if kind == "active" and row["status"] != "idle":
            raise RuntimeStoreError("cannot start an input while another run owns the session")
        ordinal = db.execute(
            "SELECT COALESCE(MAX(ordinal), 0)+1 FROM session_inputs WHERE session_id=?",
            (session_id,),
        ).fetchone()[0]
        db.execute("""INSERT INTO session_inputs
            (input_id,session_id,ordinal,kind,text,request_json,status,created_at,updated_at)
            VALUES (?,?,?,?,?,?,'pending',?,?)""",
                   (input_id, session_id, ordinal, kind, text, request_json,
                    created, created))

    def append_session_input(self, session_id: str, input_id: str, kind: str,
                             text: str, event: Mapping[str, Any], *,
                             request: RunRequest | Mapping[str, Any] | None = None
                             ) -> tuple[dict[str, Any] | None, bool]:
        """Atomically persist an input once and pair its first acceptance with a UI event."""
        self._validate_input_identity(kind, input_id, text)
        request_json, request_record = self._prepare_request_record(
            session_id, input_id, kind, text, request)
        created = time.time()
        with self._transaction() as db:
            if self._input_already_accepted(db, input_id, session_id, kind, text,
                                            request_json, request_record):
                return None, False
            self._insert_accepted_input(db, session_id, input_id, kind, text,
                                        request_json, created)
            return self._append_ui_event_tx(db, session_id, event, created), True

    def promote_session_input(self, session_id: str, input_id: str,
                              event: Mapping[str, Any]) -> dict[str, Any]:
        """Move a queued input into the steering lane with its UI event atomically."""
        created = time.time()
        with self._transaction() as db:
            cursor = db.execute("""UPDATE session_inputs SET kind='steer', updated_at=?
                WHERE input_id=? AND session_id=? AND kind='queue' AND status='pending'""",
                                (created, input_id, session_id))
            if cursor.rowcount != 1:
                raise RuntimeStoreError("queued input is missing or no longer pending")
            return self._append_ui_event_tx(db, session_id, event, created)

    def take_pending_session_input(self, session_id: str, input_id: str
                                   ) -> dict[str, Any] | None:
        """Remove a pending queued input and return it for editing.

        A ``None`` result means the input already started or was removed; the
        caller must refresh its view instead of editing a stale row.
        """
        with self._transaction() as db:
            row = db.execute("""SELECT input_id,ordinal,kind,text FROM session_inputs
                WHERE input_id=? AND session_id=? AND kind='queue' AND status='pending'""",
                             (input_id, session_id)).fetchone()
            if row is None:
                return None
            deleted = db.execute("""DELETE FROM session_inputs
                WHERE input_id=? AND session_id=? AND kind='queue' AND status='pending'""",
                                 (input_id, session_id))
            if deleted.rowcount != 1:
                return None
            return dict(row)

    def remove_pending_session_input(self, session_id: str, input_id: str) -> bool:
        """Discard one pending queued input without starting it."""
        with self._transaction() as db:
            cursor = db.execute("""DELETE FROM session_inputs
                WHERE input_id=? AND session_id=? AND kind='queue' AND status='pending'""",
                                (input_id, session_id))
            return cursor.rowcount == 1

    def update_pending_session_input(self, session_id: str, input_id: str, text: str
                                     ) -> dict[str, Any] | None:
        """Replace the text of a pending queued input; ``None`` if it moved on."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("updated input text must be non-empty")
        now = time.time()
        with self._transaction() as db:
            cursor = db.execute("""UPDATE session_inputs SET text=?,updated_at=?
                WHERE input_id=? AND session_id=? AND kind='queue' AND status='pending'""",
                                (text, now, input_id, session_id))
            if cursor.rowcount != 1:
                return None
            row = db.execute("""SELECT input_id,ordinal,kind,text FROM session_inputs
                WHERE input_id=? AND session_id=?""", (input_id, session_id)).fetchone()
            return dict(row) if row is not None else None

    def pending_session_inputs(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            if self._db.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone() is None:
                raise RuntimeStoreError(f"unknown session {session_id}")
            rows = self._db.execute("""SELECT input_id,ordinal,kind,text,request_json FROM session_inputs
                WHERE session_id=? AND status='pending' ORDER BY ordinal""",
                                    (session_id,)).fetchall()
        inputs = []
        try:
            for row in rows:
                item = {key: row[key] for key in ("input_id", "ordinal", "kind", "text")}
                request = json.loads(row["request_json"] or "{}")
                if not isinstance(request, dict):
                    raise ValueError("run request is not an object")
                if request:
                    item["request"] = request
                inputs.append(item)
        except (TypeError, ValueError) as exc:
            raise RuntimeStoreError(f"session {session_id} has corrupt pending request data") from exc
        return inputs

    def get_session_input(self, session_id: str, request_id: str) -> dict[str, Any] | None:
        """Return the durable state and linked run for one idempotency key."""
        with self._lock:
            row = self._db.execute("""SELECT i.input_id,i.session_id,i.ordinal,i.kind,i.text,
                i.request_json,i.status,i.run_id,r.status AS run_status
                FROM session_inputs i LEFT JOIN runs r ON r.id=i.run_id
                WHERE i.input_id=? AND i.session_id=?""", (request_id, session_id)).fetchone()
        if row is None:
            return None
        try:
            request = json.loads(row["request_json"] or "{}")
        except (TypeError, ValueError) as exc:
            raise RuntimeStoreError(f"request {request_id} has corrupt request data") from exc
        if not isinstance(request, dict):
            raise RuntimeStoreError(f"request {request_id} data is not an object")
        return {"request_id": row["input_id"], "session_id": row["session_id"],
                "ordinal": row["ordinal"], "kind": row["kind"], "text": row["text"],
                "request": request or None, "status": row["status"],
                "run_id": row["run_id"], "run_status": row["run_status"]}

    def append_input_message(self, session_id: str, run_id: str, input_id: str,
                             message: Mapping[str, Any]) -> None:
        """Atomically append a steering message and mark its accepted input consumed."""
        encoded = _json(dict(message))
        now = time.time()
        with self._transaction() as db:
            self._require_running_run(db, session_id, run_id)
            pending = db.execute("""SELECT kind,text,status FROM session_inputs
                WHERE input_id=? AND session_id=?""", (input_id, session_id)).fetchone()
            if (pending is None or pending["kind"] != "steer" or
                    pending["status"] != "pending" or message.get("role") != "user" or
                    message.get("content") != pending["text"]):
                raise RuntimeStoreError("steering input is missing or does not match its message")
            ordinal = db.execute("SELECT COALESCE(MAX(ordinal), -1)+1 FROM messages WHERE session_id=?",
                                 (session_id,)).fetchone()[0]
            db.execute("INSERT INTO messages VALUES (?, ?, ?, 'steer', ?, ?)",
                       (session_id, ordinal, run_id, encoded, now))
            db.execute("UPDATE session_inputs SET status='consumed',run_id=?,updated_at=? "
                       "WHERE input_id=?", (run_id, now, input_id))
            db.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now, session_id))

    def accept_consumed_request(self, request: RunRequest | Mapping[str, Any]) -> dict[str, Any]:
        """Store one task request as already consumed, without a message or pending input."""
        try:
            record = request if isinstance(request, RunRequest) else RunRequest.from_dict(request)
        except ProtocolError as exc:
            raise RuntimeStoreError(f"invalid run request: {exc}") from exc
        created = time.time()
        with self._transaction() as db:
            existing = db.execute("""SELECT session_id,kind,text,request_json,status
                FROM session_inputs WHERE input_id=?""", (record.request_id,)).fetchone()
            if existing is not None:
                if not self._same_consumed_task(existing, record):
                    raise RequestIdConflict("request id is already bound to different input")
            else:
                row = db.execute("SELECT status FROM sessions WHERE id=?",
                                 (record.session_id,)).fetchone()
                if row is None:
                    raise RuntimeStoreError(f"unknown session {record.session_id}")
                if row["status"] not in {"idle", "running"}:
                    raise RuntimeStoreError(
                        f"cannot accept input while session is {row['status']}")
                ordinal = db.execute(
                    "SELECT COALESCE(MAX(ordinal), 0)+1 FROM session_inputs WHERE session_id=?",
                    (record.session_id,),
                ).fetchone()[0]
                db.execute("""INSERT INTO session_inputs
                    (input_id,session_id,ordinal,kind,text,request_json,run_id,status,created_at,updated_at)
                    VALUES (?,?,?,'active',?,?,NULL,'consumed',?,?)""",
                           (record.request_id, record.session_id, ordinal, record.input_text,
                            _json(record.to_dict()), created, created))
        saved = self.get_session_input(record.session_id, record.request_id)
        if saved is None or not saved.get("request"):
            raise RuntimeStoreError(f"request {record.request_id} was not stored")
        return saved

    @staticmethod
    def _same_consumed_task(existing: Any, record: RunRequest) -> bool:
        try:
            stored = json.loads(existing["request_json"] or "{}")
            stored_request = RunRequest.from_dict(stored)
        except (ProtocolError, TypeError, ValueError):
            return False
        return (existing["session_id"] == record.session_id and
                existing["kind"] == "active" and existing["status"] == "consumed" and
                existing["text"] == record.input_text and
                stored_request.operation == record.operation and
                stored_request.max_turns == record.max_turns and
                stored_request.max_request_attempts == record.max_request_attempts and
                stored_request.max_model_tokens == record.max_model_tokens)
