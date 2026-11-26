"""Durable runtime and UI event log used by the session store."""
from __future__ import annotations

import json
import time
from typing import Any, Mapping
from uuid import uuid4

from ..storage_common import RuntimeStoreError, encode_json as _json


class EventLogMixin:
    def append_event(self, event: Any) -> Any:
        from dataclasses import replace

        now = time.time()
        with self._transaction() as db:
            self._require_running_run(db, event.session_id, event.run_id)
            sequence = db.execute("SELECT COALESCE(MAX(sequence), 0)+1 FROM events WHERE session_id=?",
                                  (event.session_id,)).fetchone()[0]
            db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (event.session_id, sequence, event.event_id, event.run_id,
                        event.turn_id, event.kind, _json(dict(event.payload)), now))
        return replace(event, sequence=sequence)

    def append_run_event(self, session_id: str, run_id: str, kind: str,
                         payload: Mapping[str, Any]) -> dict[str, Any]:
        """Append a domain event after its runtime run has finished."""
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError("event kind must be non-empty text")
        encoded = _json(dict(payload))
        event_id = uuid4().hex
        now = time.time()
        with self._transaction() as db:
            row = db.execute("SELECT session_id,status FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None or row["session_id"] != session_id:
                raise RuntimeStoreError("domain event references an unknown run")
            if row["status"] == "running":
                raise RuntimeStoreError("domain event cannot precede runtime run completion")
            sequence = db.execute(
                "SELECT COALESCE(MAX(sequence), 0)+1 FROM events WHERE session_id=?",
                (session_id,),
            ).fetchone()[0]
            db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (session_id, sequence, event_id, run_id, "", kind, encoded, now))
        return {"event_id": event_id, "session_id": session_id, "run_id": run_id,
                "sequence": sequence, "kind": kind, "payload": dict(payload),
                "created_at": now}

    def list_events(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT sequence,event_id,run_id,turn_id,kind,payload_json,created_at "
                "FROM events WHERE session_id=? ORDER BY sequence", (session_id,),
            ).fetchall()
        try:
            return [{"sequence": row["sequence"], "event_id": row["event_id"],
                     "run_id": row["run_id"], "turn_id": row["turn_id"],
                     "kind": row["kind"], "payload": json.loads(row["payload_json"]),
                     "created_at": row["created_at"]} for row in rows]
        except (TypeError, ValueError) as exc:
            raise RuntimeStoreError(f"session {session_id} has corrupt event data") from exc

    @staticmethod
    def _append_ui_event_tx(db, session_id: str, event: Mapping[str, Any],
                            created: float) -> dict[str, Any]:
        if db.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone() is None:
            raise RuntimeStoreError(f"unknown session {session_id}")
        sequence = db.execute(
            "SELECT COALESCE(MAX(sequence), 0)+1 FROM ui_events WHERE session_id=?",
            (session_id,),
        ).fetchone()[0]
        db.execute("INSERT INTO ui_events VALUES (?, ?, ?, ?)",
                   (session_id, sequence, _json(dict(event)), created))
        db.execute("UPDATE sessions SET updated_at=? WHERE id=?", (created, session_id))
        return {**dict(event), "session_id": session_id, "sequence": sequence}

    def append_ui_event(self, session_id: str, event: Mapping[str, Any]) -> dict[str, Any]:
        """Persist a UI event before publishing it to connected clients."""
        created = time.time()
        with self._transaction() as db:
            return self._append_ui_event_tx(db, session_id, event, created)

    def latest_ui_event_sequence(self, session_id: str) -> int:
        """Return the durable event high watermark without replaying history."""
        with self._lock:
            if self._db.execute("SELECT 1 FROM sessions WHERE id=?",
                                 (session_id,)).fetchone() is None:
                raise RuntimeStoreError(f"unknown session {session_id}")
            row = self._db.execute(
                "SELECT COALESCE(MAX(sequence), 0) FROM ui_events WHERE session_id=?",
                (session_id,),
            ).fetchone()
        return int(row[0])

    def ui_events_after(self, session_id: str, after: int = 0,
                        limit: int = 500) -> dict[str, Any]:
        if type(after) is not int or after < 0:
            raise ValueError("event cursor must be a non-negative integer")
        if type(limit) is not int or not 1 <= limit <= 2000:
            raise ValueError("event limit must be from 1 to 2000")
        with self._lock:
            if self._db.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone() is None:
                raise RuntimeStoreError(f"unknown session {session_id}")
            latest = self._db.execute(
                "SELECT COALESCE(MAX(sequence), 0) FROM ui_events WHERE session_id=?",
                (session_id,),
            ).fetchone()[0]
            if after > latest:
                after = 0
            rows = self._db.execute(
                "SELECT sequence,event_json FROM ui_events WHERE session_id=? AND sequence>? "
                "ORDER BY sequence LIMIT ?", (session_id, after, limit + 1),
            ).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        events = []
        for row in rows:
            try:
                payload = json.loads(row["event_json"])
            except (TypeError, ValueError) as exc:
                raise RuntimeStoreError("runtime UI event is corrupt") from exc
            if not isinstance(payload, dict):
                raise RuntimeStoreError("runtime UI event is not an object")
            events.append({**payload, "session_id": session_id, "sequence": row["sequence"]})
        cursor = rows[-1]["sequence"] if rows else after
        return {"events": events, "cursor": cursor, "has_more": has_more}

