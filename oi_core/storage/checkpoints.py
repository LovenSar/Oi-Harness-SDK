"""Checkpoint snapshots stored beside a session."""
from __future__ import annotations

import json
import time
from typing import Any, Mapping

from ..storage_common import RuntimeStoreError, encode_json as _json

CHECKPOINT_SCHEMA_VERSION = 1
_CHECKPOINT_LIST_FIELDS = ("unfinished_calls", "pending_approvals", "subtask_refs")


def validate_checkpoint_state(state: Mapping[str, Any]) -> None:
    """Require the recoverable fields a later run can trust."""
    if state.get("schema_version") != CHECKPOINT_SCHEMA_VERSION:
        raise RuntimeStoreError("checkpoint schema_version is missing or unsupported")
    missing = [key for key in ("message_position", *_CHECKPOINT_LIST_FIELDS, "budget")
               if key not in state]
    if missing:
        raise RuntimeStoreError("checkpoint missing " + ", ".join(missing))
    position = state["message_position"]
    if type(position) is not int or position < 0:
        raise RuntimeStoreError("checkpoint message_position must be a non-negative integer")
    for key in _CHECKPOINT_LIST_FIELDS:
        if not isinstance(state[key], list):
            raise RuntimeStoreError(f"checkpoint {key} must be a list")
    if not isinstance(state["budget"], dict):
        raise RuntimeStoreError("checkpoint budget must be an object")




class CheckpointMixin:
    def save_checkpoint(self, session_id: str, state: Mapping[str, Any], *,
                        run_id: str | None = None) -> int:
        validate_checkpoint_state(state)
        now = time.time()
        encoded = _json(dict(state))
        with self._transaction() as db:
            if db.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone() is None:
                raise RuntimeStoreError(f"unknown session {session_id}")
            version = db.execute("SELECT COALESCE(MAX(version), 0)+1 FROM checkpoints WHERE session_id=?",
                                 (session_id,)).fetchone()[0]
            db.execute("INSERT INTO checkpoints VALUES (?, ?, ?, ?, ?)",
                       (session_id, version, run_id, encoded, now))
            return version

    def load_latest_checkpoint(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("""SELECT version, run_id, state_json, created_at
                FROM checkpoints WHERE session_id=? ORDER BY version DESC LIMIT 1""",
                                   (session_id,)).fetchone()
        if row is None:
            return None
        try:
            state = json.loads(row["state_json"])
            if not isinstance(state, dict):
                raise ValueError("checkpoint state must be an object")
            validate_checkpoint_state(state)
        except (TypeError, ValueError, RuntimeStoreError) as exc:
            raise RuntimeStoreError("latest checkpoint is corrupt") from exc
        return {"version": row["version"], "run_id": row["run_id"],
                "state": state, "created_at": row["created_at"]}

