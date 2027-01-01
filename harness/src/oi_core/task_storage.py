"""Durable shared task records and the generation lease that guards stale writes.

A task spans several runtime runs (turn runs). Each recovery or re-dispatch moves
to a new generation; a result from an older generation fails the conditional
write and therefore cannot overwrite a newer state.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from typing import Any, Mapping

from .storage_common import RuntimeStoreError, encode_json


TASK_STATUSES = frozenset({
    "queued", "running", "waiting_approval", "needs_reconciliation",
    "completed", "cancelled", "failed",
})

TERMINAL_TASK_STATUSES = frozenset({"completed", "cancelled", "failed"})


class TaskStorageMixin:
    """Persist task identity without replacing the existing run/request ledgers."""

    def create_task(self, session_id: str, task_id: str, request_id: str,
                     budget: Mapping[str, Any], *,
                     deadline: float | None = None,
                     status: str = "queued",
                     checkpoint_ref: str = "") -> dict[str, Any]:
        self._require_identifier("session_id", session_id)
        self._require_identifier("task_id", task_id)
        self._require_identifier("request_id", request_id, limit=128)
        if not isinstance(budget, Mapping):
            raise RuntimeStoreError("task budget must be an object")
        self._validate_deadline(deadline)
        if status not in TASK_STATUSES:
            raise RuntimeStoreError("task status is not supported")
        if not isinstance(checkpoint_ref, str):
            raise RuntimeStoreError("task checkpoint reference must be text")
        budget_json = encode_json(dict(budget))
        now = time.time()
        with self._transaction() as db:
            existing = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if existing is not None:
                return self._existing_task(db, existing, session_id, request_id,
                                           budget_json, deadline)
            same_request = db.execute(
                "SELECT id FROM tasks WHERE session_id=? AND request_id=?",
                (session_id, request_id)).fetchone()
            if same_request is not None:
                raise RuntimeStoreError(
                    "task request id is already bound to a different task")
            db.execute("""INSERT INTO tasks
                (id, session_id, request_id, status, generation, budget_json,
                 deadline, checkpoint_ref, created_at, updated_at)
                VALUES(?, ?, ?, ?, 1, ?, ?, ?, ?, ?)""",
                       (task_id, session_id, request_id, status, budget_json,
                        deadline, checkpoint_ref, now, now))
        return {**self.get_task(task_id), "created": True}

    def create_task_with_goal_snapshot(
            self, session_id: str, task_id: str, request_id: str,
            budget: Mapping[str, Any],
            goal_state: Mapping[str, Any], *,
            deadline: float | None = None,
            status: str = "queued",
            checkpoint_ref: str = "") -> dict[str, Any]:
        """Create a task and its initial Goal snapshot in one transaction.

        Repeating the call with the same identity, budget and snapshot is
        idempotent. A task created before its snapshot can be completed in
        place at generation one, which closes the crash window without
        creating a second task identity.
        """
        self._require_identifier("session_id", session_id)
        self._require_identifier("task_id", task_id)
        self._require_identifier("request_id", request_id, limit=128)
        if not isinstance(budget, Mapping):
            raise RuntimeStoreError("task budget must be an object")
        self._validate_deadline(deadline)
        if status not in TASK_STATUSES:
            raise RuntimeStoreError("task status is not supported")
        if not isinstance(checkpoint_ref, str):
            raise RuntimeStoreError("task checkpoint reference must be text")
        if not isinstance(goal_state, Mapping):
            raise RuntimeStoreError("goal state snapshot must be an object")
        snapshot_revision = goal_state.get("revision", 0)
        if (type(snapshot_revision) is not int or snapshot_revision < 0):
            raise RuntimeStoreError(
                "goal snapshot revision must be a non-negative integer")
        budget_json = encode_json(dict(budget))
        state_json = encode_json(dict(goal_state))
        state_sha256 = hashlib.sha256(
            state_json.encode("utf-8")).hexdigest()
        now = time.time()
        task_created = False
        snapshot_created = False
        with self._transaction() as db:
            existing = db.execute(
                "SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if existing is None:
                same_request = db.execute(
                    "SELECT id FROM tasks WHERE session_id=? AND request_id=?",
                    (session_id, request_id)).fetchone()
                if same_request is not None:
                    raise RuntimeStoreError(
                        "task request id is already bound to a different task")
                db.execute(
                    """INSERT INTO tasks
                       (id, session_id, request_id, status, generation,
                        budget_json, deadline, checkpoint_ref, created_at,
                        updated_at)
                       VALUES(?, ?, ?, ?, 1, ?, ?, ?, ?, ?)""",
                    (task_id, session_id, request_id, status, budget_json,
                     deadline, checkpoint_ref, now, now))
                task_created = True
            else:
                self._existing_task(
                    db, existing, session_id, request_id, budget_json, deadline)
            snapshot = db.execute(
                "SELECT generation,state_json FROM goal_snapshots WHERE task_id=?",
                (task_id,)).fetchone()
            if snapshot is not None:
                if (int(snapshot["generation"]) != 1
                        or snapshot["state_json"] != state_json):
                    raise RuntimeStoreError(
                        "task already has a different Goal snapshot")
            else:
                task_generation = (
                    1 if existing is None else int(existing["generation"]))
                if task_generation != 1:
                    raise RuntimeStoreError(
                        "initial Goal snapshot requires task generation one")
                db.execute(
                    "INSERT INTO goal_snapshots "
                    "(task_id,generation,revision,state_json,state_sha256,updated_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (task_id, 1, snapshot_revision, state_json,
                     state_sha256, now))
                snapshot_created = True
        result = self.get_task(task_id)
        assert result is not None
        result["created"] = task_created
        if snapshot_created:
            result["snapshot_created"] = True
        return result

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        self._require_identifier("task_id", task_id)
        with self._lock:
            row = self._db.execute("SELECT * FROM tasks WHERE id=?",
                                   (task_id,)).fetchone()
        if row is None:
            return None
        return self._task_row(row)

    def list_tasks(self, session_id: str) -> list[dict[str, Any]]:
        self._require_identifier("session_id", session_id)
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM tasks WHERE session_id=? ORDER BY created_at,id",
                (session_id,)).fetchall()
        return [self._task_row(row) for row in rows]

    def task_by_request(self, session_id: str,
                        request_id: str) -> dict[str, Any] | None:
        self._require_identifier("session_id", session_id)
        self._require_identifier("request_id", request_id, limit=128)
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM tasks WHERE session_id=? AND request_id=?",
                (session_id, request_id)).fetchone()
        if row is None:
            return None
        return self._task_row(row)

    def renew_task_generation(self, task_id: str, *,
                              status: str | None = None,
                              allow_finished: bool = False,
                              budget: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Advance to a new generation before re-dispatching a task.

        ``allow_finished`` distinguishes two callers. Recovery re-dispatches a
        task that was left in a non-terminal state, and a task that already
        finished must not restart: its receipt is final. A domain that runs
        several turns under one task identity (a branch that keeps calling
        tools, for example) passes ``allow_finished=True``, because the next
        turn is a new generation of the same work unit rather than a replay of
        a finished one.
        """
        self._require_identifier("task_id", task_id)
        if status is not None and status not in TASK_STATUSES:
            raise RuntimeStoreError("task status is not supported")
        if budget is not None and not isinstance(budget, Mapping):
            raise RuntimeStoreError("task budget must be an object")
        now = time.time()
        with self._transaction() as db:
            row = db.execute("SELECT status,generation FROM tasks WHERE id=?",
                             (task_id,)).fetchone()
            if row is None:
                raise RuntimeStoreError("unknown task")
            if row["status"] in TERMINAL_TASK_STATUSES and not allow_finished:
                raise RuntimeStoreError(
                    "a finished task cannot start another generation")
            new_status = status if status is not None else row["status"]
            if budget is None:
                db.execute(
                    "UPDATE tasks SET generation=generation+1,status=?,updated_at=? "
                    "WHERE id=?", (new_status, now, task_id))
            else:
                db.execute(
                    "UPDATE tasks SET generation=generation+1,status=?,budget_json=?,updated_at=? "
                    "WHERE id=?",
                    (new_status, encode_json(dict(budget)), now, task_id))
        result = self.get_task(task_id)
        assert result is not None
        return result

    def commit_task_turn(self, task_id: str, expected_generation: int,
                         status: str, checkpoint_ref: str = "") -> bool:
        """Write only while the caller still owns the current generation."""
        self._require_identifier("task_id", task_id)
        if type(expected_generation) is not int or expected_generation < 1:
            raise RuntimeStoreError("expected generation must be a positive integer")
        if status not in TASK_STATUSES:
            raise RuntimeStoreError("task status is not supported")
        if not isinstance(checkpoint_ref, str):
            raise RuntimeStoreError("task checkpoint reference must be text")
        now = time.time()
        with self._transaction() as db:
            cursor = db.execute(
                "UPDATE tasks SET status=?,checkpoint_ref=?,updated_at=? "
                "WHERE id=? AND generation=?",
                (status, checkpoint_ref, now, task_id, expected_generation))
            return cursor.rowcount == 1

    def commit_task_turn_with_goal_snapshot(
            self, task_id: str, expected_generation: int, status: str,
            checkpoint_ref: str, goal_state: Mapping[str, Any], *,
            expected_snapshot_revision: int | None = None,
            expected_snapshot_sha256: str | None = None,
            expected_task_status: str | None = None,
            allow_context_handoff_generation_advance: bool = False) -> bool:
        """Commit task status and its Goal snapshot in one SQLite transaction.

        ``goal.json`` remains a projection file. The snapshot is the durable
        recovery source for the logical Goal/task pair after a crash between
        SQLite commit and projection refresh.

        ``allow_context_handoff_generation_advance`` permits one exact
        ContextHandoff snapshot from an older nonterminal task generation to
        advance with the current generation. Ordinary commits still require
        the snapshot generation to match.
        """
        self._require_identifier("task_id", task_id)
        if type(expected_generation) is not int or expected_generation < 1:
            raise RuntimeStoreError("expected generation must be a positive integer")
        if status not in TASK_STATUSES:
            raise RuntimeStoreError("task status is not supported")
        if not isinstance(checkpoint_ref, str):
            raise RuntimeStoreError("task checkpoint reference must be text")
        if not isinstance(goal_state, Mapping):
            raise RuntimeStoreError("goal state snapshot must be an object")
        if ((expected_snapshot_revision is None)
                != (expected_snapshot_sha256 is None)):
            raise RuntimeStoreError(
                "expected Goal snapshot revision and hash must be provided together")
        if (expected_snapshot_revision is not None
                and (type(expected_snapshot_revision) is not int
                     or expected_snapshot_revision < 0)):
            raise RuntimeStoreError(
                "expected Goal snapshot revision must be non-negative")
        if (expected_snapshot_sha256 is not None
                and (not isinstance(expected_snapshot_sha256, str)
                     or len(expected_snapshot_sha256) != 64)):
            raise RuntimeStoreError(
                "expected Goal snapshot hash must be a SHA-256 digest")
        if (expected_task_status is not None
                and expected_task_status not in TASK_STATUSES):
            raise RuntimeStoreError("expected task status is not supported")
        if type(allow_context_handoff_generation_advance) is not bool:
            raise RuntimeStoreError(
                "context handoff generation advance flag must be boolean")
        if (allow_context_handoff_generation_advance
                and expected_snapshot_revision is None):
            raise RuntimeStoreError(
                "context handoff generation advance requires an exact snapshot CAS")
        state_json = encode_json(dict(goal_state))
        state_sha256 = hashlib.sha256(state_json.encode("utf-8")).hexdigest()
        now = time.time()
        with self._transaction() as db:
            snapshot_revision = int(goal_state.get("revision", 0))
            current_snapshot = db.execute(
                "SELECT generation,revision,state_sha256 "
                "FROM goal_snapshots WHERE task_id=?",
                (task_id,),
            ).fetchone()
            if expected_snapshot_revision is not None:
                if allow_context_handoff_generation_advance:
                    guarded_task = db.execute(
                        "SELECT generation,status FROM tasks WHERE id=?",
                        (task_id,),
                    ).fetchone()
                    if (guarded_task is None
                            or int(guarded_task["generation"])
                            != expected_generation
                            or guarded_task["status"] in TERMINAL_TASK_STATUSES):
                        return False
                current_generation = (
                    int(current_snapshot["generation"])
                    if current_snapshot is not None else None
                )
                generation_matches = (
                    current_generation == expected_generation
                    or (
                        allow_context_handoff_generation_advance
                        and current_generation is not None
                        and 1 <= current_generation < expected_generation
                    )
                )
                if (current_snapshot is None
                        or not generation_matches
                        or int(current_snapshot["revision"])
                        != expected_snapshot_revision
                        or current_snapshot["state_sha256"]
                        != expected_snapshot_sha256
                        or snapshot_revision <= expected_snapshot_revision):
                    return False
            if expected_task_status is not None:
                current_task = db.execute(
                    "SELECT generation,status FROM tasks WHERE id=?",
                    (task_id,),
                ).fetchone()
                if (current_task is None
                        or int(current_task["generation"])
                        != expected_generation
                        or current_task["status"] != expected_task_status):
                    return False
            if (current_snapshot is not None
                    and int(current_snapshot["generation"]) == expected_generation
                    and snapshot_revision < int(current_snapshot["revision"])):
                return False
            cursor = db.execute(
                "UPDATE tasks SET status=?,checkpoint_ref=?,updated_at=? "
                "WHERE id=? AND generation=?",
                (status, checkpoint_ref, now, task_id, expected_generation),
            )
            if cursor.rowcount != 1:
                return False
            db.execute(
                "INSERT INTO goal_snapshots "
                "(task_id,generation,revision,state_json,state_sha256,updated_at) "
                "VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(task_id) DO UPDATE SET generation=excluded.generation, "
                "revision=excluded.revision,state_json=excluded.state_json, "
                "state_sha256=excluded.state_sha256,updated_at=excluded.updated_at",
                (task_id, expected_generation,
                 snapshot_revision, state_json,
                 state_sha256, now),
            )
        return True

    def get_goal_snapshot(self, task_id: str) -> dict[str, Any] | None:
        """Read the transactionally paired Goal snapshot for one task."""
        self._require_identifier("task_id", task_id)
        with self._lock:
            row = self._db.execute(
                "SELECT generation,revision,state_json,state_sha256,updated_at "
                "FROM goal_snapshots WHERE task_id=?", (task_id,),
            ).fetchone()
        if row is None:
            return None
        state_json = row["state_json"]
        if hashlib.sha256(state_json.encode("utf-8")).hexdigest() != row["state_sha256"]:
            raise RuntimeStoreError("goal snapshot hash mismatch")
        try:
            state = json.loads(state_json)
        except (TypeError, ValueError) as exc:
            raise RuntimeStoreError("goal snapshot is not valid JSON") from exc
        if not isinstance(state, dict):
            raise RuntimeStoreError("goal snapshot must be a JSON object")
        return {
            "task_id": task_id,
            "generation": row["generation"],
            "revision": row["revision"],
            "state": state,
            "state_sha256": row["state_sha256"],
            "updated_at": row["updated_at"],
        }

    def list_task_runs(self, task_id: str) -> list[dict[str, Any]]:
        """Return the turn runs linked to one task in startup order."""
        self._require_identifier("task_id", task_id)
        with self._lock:
            rows = self._db.execute(
                "SELECT id FROM runs WHERE task_id=? ORDER BY started_at,id",
                (task_id,)).fetchall()
        return [{"run_id": row["id"]} for row in rows]

    @staticmethod
    def _existing_task(db: Any, existing: Any, session_id: str,
                       request_id: str, budget_json: str,
                       deadline: float | None) -> dict[str, Any]:
        if (existing["session_id"] != session_id or
                existing["request_id"] != request_id):
            raise RuntimeStoreError("task identity was reused with a different request")
        if (existing["budget_json"] != budget_json or
                existing["deadline"] != deadline):
            raise RuntimeStoreError(
                "task was already created with a different budget or deadline")
        return TaskStorageMixin._task_row(existing, created=False)

    @staticmethod
    def _task_row(row: Any, *, created: bool = False) -> dict[str, Any]:
        import json

        try:
            budget = json.loads(row["budget_json"])
        except (TypeError, ValueError) as exc:
            raise RuntimeStoreError("task has corrupt budget data") from exc
        result = {
            "task_id": row["id"], "session_id": row["session_id"],
            "request_id": row["request_id"], "status": row["status"],
            "generation": row["generation"], "budget": budget,
            "deadline": row["deadline"], "checkpoint_ref": row["checkpoint_ref"],
            "created_at": row["created_at"], "updated_at": row["updated_at"],
        }
        if created:
            result["created"] = True
        return result

    @staticmethod
    def _require_identifier(name: str, value: Any, *, limit: int = 256) -> None:
        if (not isinstance(value, str) or not value.strip() or len(value) > limit or
                any(char.isspace() for char in value)):
            raise RuntimeStoreError(
                f"{name} must be non-empty whitespace-free text up to {limit} characters")

    @staticmethod
    def _validate_deadline(deadline: float | None) -> None:
        if deadline is None:
            return
        if (type(deadline) not in (int, float) or not math.isfinite(deadline) or
                deadline <= 0):
            raise RuntimeStoreError("task deadline must be a positive finite timestamp")
