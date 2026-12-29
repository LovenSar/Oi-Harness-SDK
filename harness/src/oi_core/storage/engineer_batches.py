"""Durable, secret-free metadata ledger for Web Goal engineer batches.

The ledger records batch identity and child launch metadata only.  It does not
record prompts, tool output, credentials, or a replay plan for child processes.
"""
from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from typing import Any

from ..storage_common import RuntimeStoreError, encode_json


ENGINEER_BATCH_STATUSES = frozenset({
    "starting", "running", "completed", "failed", "recovery_required",
})
ENGINEER_BATCH_TERMINAL_STATUSES = frozenset({"completed", "failed"})
ENGINEER_BATCH_STATUS_TRANSITIONS = {
    "starting": frozenset({"running", "failed", "recovery_required"}),
    "running": frozenset({"completed", "failed", "recovery_required"}),
    "recovery_required": frozenset({"recovery_required"}),
    "completed": frozenset(),
    "failed": frozenset(),
}
ENGINEER_CHILD_STATUSES = frozenset({
    "running", "completed", "failed", "cancelled", "timed_out", "killed",
    "needs_reconciliation",
})
_ENGINEER_CHILD_RECOVERY_STATUSES = frozenset({
    "needs_reconciliation", "timed_out", "killed",
})
_SAFE_OUTCOME_KEYS = frozenset({
    "status", "code", "error_code", "classification", "route_action",
    "reason_code", "result_code", "kind", "retryable",
})
_SAFE_CHILD_KEYS = frozenset({
    "child_id", "task_id", "envelope_hash", "prompt_profile_id",
    "prompt_profile_version", "prompt_profile_model_id",
    "prompt_profile_template_sha256", "status",
})
_REQUIRED_CHILD_KEYS = frozenset({
    "child_id", "task_id", "envelope_hash", "prompt_profile_id", "status",
})
_OPTIONAL_PROMPT_PROFILE_FINGERPRINT_KEYS = frozenset({
    "prompt_profile_version", "prompt_profile_model_id",
    "prompt_profile_template_sha256",
})


def _required_text(name: str, value: Any, *, limit: int = 256) -> str:
    if (not isinstance(value, str) or not value or value != value.strip()
            or len(value) > limit or any(char.isspace() for char in value)):
        raise RuntimeStoreError(
            f"{name} must be non-empty whitespace-free text up to {limit} characters")
    return value


def _required_child_text(key: str, value: Any) -> str:
    limit = 64 if key == "prompt_profile_template_sha256" else 256
    text = _required_text(f"engineer child {key}", value, limit=limit)
    if (key == "prompt_profile_template_sha256"
            and (len(text) != 64
                 or any(char not in "0123456789abcdef" for char in text))):
        raise RuntimeStoreError(
            "engineer child prompt_profile_template_sha256 must be a "
            "64-character lowercase SHA-256 digest")
    return text


def _safe_task_ids(task_ids: Any) -> list[str]:
    if not isinstance(task_ids, (list, tuple)) or not task_ids:
        raise RuntimeStoreError("engineer batch task_ids must be a non-empty list")
    if len(task_ids) > 128:
        raise RuntimeStoreError("engineer batch task_ids exceed the limit")
    result = [_required_text("engineer batch task_id", item) for item in task_ids]
    if len(set(result)) != len(result):
        raise RuntimeStoreError("engineer batch task_ids must not repeat")
    return result


def _safe_children(children: Any, *, allow_none: bool = True) -> list[dict[str, str]] | None:
    if children is None and allow_none:
        return None
    if not isinstance(children, (list, tuple)):
        raise RuntimeStoreError("engineer batch children must be a list")
    if len(children) > 128:
        raise RuntimeStoreError("engineer batch children exceed the limit")
    result: list[dict[str, str]] = []
    child_ids: set[str] = set()
    task_ids: set[str] = set()
    for child in children:
        if not isinstance(child, Mapping):
            raise RuntimeStoreError("engineer batch child must be an object")
        present_optional = _OPTIONAL_PROMPT_PROFILE_FINGERPRINT_KEYS & set(child)
        if (present_optional
                and present_optional != _OPTIONAL_PROMPT_PROFILE_FINGERPRINT_KEYS):
            raise RuntimeStoreError(
                "engineer child prompt profile fingerprint fields must appear together")
        # Allowlist the launch metadata.  Unknown keys are deliberately
        # discarded so prompts, tool output, and credentials cannot enter the
        # ledger even when a caller passes a larger in-memory child object.
        projected = {
            key: _required_child_text(key, child.get(key))
            for key in _SAFE_CHILD_KEYS
            if key in child
        }
        missing = _REQUIRED_CHILD_KEYS - set(projected)
        if missing:
            raise RuntimeStoreError(
                "engineer batch child metadata is incomplete: "
                + ", ".join(sorted(missing)))
        if projected["child_id"] in child_ids:
            raise RuntimeStoreError("engineer batch child_id must not repeat")
        if projected["task_id"] in task_ids:
            raise RuntimeStoreError("engineer batch child task_id must not repeat")
        child_ids.add(projected["child_id"])
        task_ids.add(projected["task_id"])
        result.append({
            key: projected[key]
            for key in (
                "child_id", "task_id", "envelope_hash", "prompt_profile_id",
                "prompt_profile_version", "prompt_profile_model_id",
                "prompt_profile_template_sha256", "status",
            )
            if key in projected
        })
    return result


def _normalize_engineer_child_status(value: Any) -> str:
    if isinstance(value, str) and value in ENGINEER_CHILD_STATUSES:
        return value
    return "needs_reconciliation"


def _safe_reconcile_children(children: Any) -> list[dict[str, str]]:
    """Project an in-memory child snapshot down to child id and status only."""
    if isinstance(children, Mapping):
        if "child_id" in children or "status" in children:
            children = [children]
        else:
            children = [
                {"child_id": child_id, "status": status}
                for child_id, status in children.items()
            ]
    if not isinstance(children, (list, tuple)):
        raise RuntimeStoreError("engineer batch reconciliation children must be a list")
    if len(children) > 128:
        raise RuntimeStoreError("engineer batch reconciliation children exceed the limit")
    result: list[dict[str, str]] = []
    child_ids: set[str] = set()
    for child in children:
        if not isinstance(child, Mapping):
            raise RuntimeStoreError("engineer batch reconciliation child must be an object")
        child_id = _required_text(
            "engineer reconciliation child_id", child.get("child_id"))
        if child_id in child_ids:
            raise RuntimeStoreError(
                "engineer batch reconciliation child_id must not repeat")
        child_ids.add(child_id)
        result.append({
            "child_id": child_id,
            "status": _normalize_engineer_child_status(child.get("status")),
        })
    return result


def _aggregate_engineer_batch_status(
        statuses: Sequence[str], *, metadata_complete: bool) -> str:
    if not metadata_complete or not statuses:
        return "recovery_required"
    if all(status == "completed" for status in statuses):
        return "completed"
    if any(status in _ENGINEER_CHILD_RECOVERY_STATUSES for status in statuses):
        return "recovery_required"
    if any(status in {"failed", "cancelled"} for status in statuses):
        return "failed"
    return "running"


def _safe_outcome(outcome: Any) -> dict[str, Any] | None:
    if outcome is None:
        return None
    if not isinstance(outcome, Mapping):
        raise RuntimeStoreError("engineer batch outcome must be an object or None")
    result: dict[str, Any] = {}
    for key in _SAFE_OUTCOME_KEYS:
        if key not in outcome:
            continue
        value = outcome[key]
        if key == "retryable":
            if type(value) is not bool:
                raise RuntimeStoreError("engineer batch retryable must be boolean")
            result[key] = value
        else:
            result[key] = _required_text(
                f"engineer batch outcome {key}", value, limit=128)
    return result


def _decode_json(raw: Any, name: str, expected: type) -> Any:
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeStoreError(f"engineer batch {name} is corrupt") from exc
    if not isinstance(value, expected):
        raise RuntimeStoreError(f"engineer batch {name} is not a {expected.__name__}")
    return value


class EngineerBatchStorageMixin:
    """Persist Web engineer batch identity and restart discovery metadata."""

    def create_engineer_batch(
        self,
        session_id: str,
        batch_id: str,
        goal_id: str,
        parent_run_id: str,
        proposal_id: str,
        bundle_set_hash: str,
        task_ids: Sequence[str],
        status: str = "starting",
    ) -> dict[str, Any]:
        session_id = _required_text("session_id", session_id)
        batch_id = _required_text("batch_id", batch_id)
        goal_id = _required_text("goal_id", goal_id)
        parent_run_id = _required_text("parent_run_id", parent_run_id)
        proposal_id = _required_text("proposal_id", proposal_id)
        bundle_set_hash = _required_text("bundle_set_hash", bundle_set_hash, limit=512)
        task_ids = _safe_task_ids(task_ids)
        if status not in ENGINEER_BATCH_STATUSES:
            raise RuntimeStoreError("engineer batch status is not supported")
        task_ids_json = encode_json(task_ids)
        now = time.time()
        with self._transaction() as db:
            existing = db.execute(
                "SELECT * FROM engineer_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
            if existing is not None:
                same_binding = (
                    existing["session_id"] == session_id
                    and existing["goal_id"] == goal_id
                    and existing["parent_run_id"] == parent_run_id
                    and existing["proposal_id"] == proposal_id
                    and existing["bundle_set_hash"] == bundle_set_hash
                    and existing["task_ids_json"] == task_ids_json
                )
                if not same_binding:
                    raise RuntimeStoreError(
                        "engineer batch identity was reused with a different binding")
                return self._engineer_batch_row(existing)
            db.execute(
                """INSERT INTO engineer_batches
                    (batch_id,session_id,goal_id,parent_run_id,proposal_id,
                     bundle_set_hash,task_ids_json,children_json,status,outcome_json,
                     created_at,updated_at,recovery_reason)
                    VALUES(?,?,?,?,?,?,?,'[]',?,?,?,?,'')""",
                (batch_id, session_id, goal_id, parent_run_id, proposal_id,
                 bundle_set_hash, task_ids_json, status, None, now, now),
            )
            row = db.execute(
                "SELECT * FROM engineer_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
        return self._engineer_batch_row(row)

    def update_engineer_batch(
        self,
        session_id: str,
        batch_id: str,
        status: str,
        children: Any = None,
        outcome: Any = None,
        expected_status: str | None = None,
    ) -> dict[str, Any]:
        session_id = _required_text("session_id", session_id)
        batch_id = _required_text("batch_id", batch_id)
        if status not in ENGINEER_BATCH_STATUSES:
            raise RuntimeStoreError("engineer batch status is not supported")
        if (expected_status is not None
                and (not isinstance(expected_status, str)
                     or expected_status not in ENGINEER_BATCH_STATUSES)):
            raise RuntimeStoreError("engineer batch expected status is not supported")
        safe_children = _safe_children(children)
        safe_outcome = _safe_outcome(outcome)
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM engineer_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
            if row is None:
                raise RuntimeStoreError("unknown engineer batch")
            if row["session_id"] != session_id:
                raise RuntimeStoreError("engineer batch session binding mismatch")
            allowed_statuses = ENGINEER_BATCH_STATUS_TRANSITIONS.get(
                row["status"], frozenset())
            if status not in allowed_statuses:
                if row["status"] in ENGINEER_BATCH_TERMINAL_STATUSES:
                    raise RuntimeStoreError("a terminal engineer batch cannot be updated")
                raise RuntimeStoreError("engineer batch status transition is not allowed")
            if safe_children is not None:
                stored_task_ids = _decode_json(
                    row["task_ids_json"], "task_ids", list)
                child_task_ids = {child["task_id"] for child in safe_children}
                if child_task_ids != set(stored_task_ids):
                    raise RuntimeStoreError(
                        "engineer batch child task_ids do not match batch task_ids")
            children_json = (
                row["children_json"] if safe_children is None
                else encode_json(safe_children)
            )
            outcome_json = (
                row["outcome_json"] if safe_outcome is None
                else encode_json(safe_outcome)
            )
            now = time.time()
            where = (
                "batch_id=? AND session_id=? "
                "AND status NOT IN ('completed','failed')"
            )
            parameters: list[Any] = [
                status, children_json, outcome_json, now, batch_id, session_id,
            ]
            if expected_status is not None:
                where += " AND status=?"
                parameters.append(expected_status)
            cursor = db.execute(
                f"""UPDATE engineer_batches
                   SET status=?,children_json=?,outcome_json=?,updated_at=?
                   WHERE {where}""",
                parameters,
            )
            if cursor.rowcount != 1:
                if expected_status is not None:
                    raise RuntimeStoreError("engineer batch expected status mismatch")
                raise RuntimeStoreError("engineer batch update lost its ownership")
            updated = db.execute(
                "SELECT * FROM engineer_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
        return self._engineer_batch_row(updated)

    def reconcile_engineer_batch(
        self,
        session_id: str,
        batch_id: str,
        children: Any,
        expected_status: str | None = None,
    ) -> dict[str, Any]:
        """Reconcile child statuses without accepting any child payload data."""
        session_id = _required_text("session_id", session_id)
        batch_id = _required_text("batch_id", batch_id)
        if (expected_status is not None
                and (not isinstance(expected_status, str)
                     or expected_status not in ENGINEER_BATCH_STATUSES)):
            raise RuntimeStoreError("engineer batch expected status is not supported")
        updates = _safe_reconcile_children(children)
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM engineer_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
            if row is None:
                raise RuntimeStoreError("unknown engineer batch")
            if row["session_id"] != session_id:
                raise RuntimeStoreError("engineer batch session binding mismatch")
            current_status = str(row["status"] or "")
            if expected_status is not None and expected_status != current_status:
                raise RuntimeStoreError("engineer batch expected status mismatch")
            stored_children_json = row["children_json"]
            stored_children = _safe_children(
                _decode_json(stored_children_json, "children", list),
                allow_none=False,
            ) or []
            stored_ids = {child["child_id"] for child in stored_children}
            update_ids = {child["child_id"] for child in updates}
            unknown_ids = update_ids - stored_ids
            if unknown_ids:
                raise RuntimeStoreError(
                    "engineer batch reconciliation child_id is not persisted")
            updates_by_id = {child["child_id"]: child for child in updates}
            merged_children = [
                {
                    **child,
                    "status": _normalize_engineer_child_status(
                        updates_by_id[child["child_id"]]["status"]
                        if child["child_id"] in updates_by_id else child["status"]
                    ),
                }
                for child in stored_children
            ]
            task_ids = _decode_json(row["task_ids_json"], "task_ids", list)
            metadata_complete = (
                len(stored_children) == len(task_ids)
                and {child["task_id"] for child in stored_children} == set(task_ids)
            )
            desired_status = _aggregate_engineer_batch_status(
                [child["status"] for child in merged_children],
                metadata_complete=metadata_complete,
            )
            if current_status in ENGINEER_BATCH_TERMINAL_STATUSES:
                if merged_children != stored_children:
                    raise RuntimeStoreError(
                        "a terminal engineer batch cannot be reconciled with changed children")
                return self._engineer_batch_row(row)
            target_status = (
                current_status if current_status == "recovery_required"
                else desired_status
            )
            if current_status == "starting" and target_status == "completed":
                target_status = "running"
            if target_status != current_status:
                allowed_statuses = ENGINEER_BATCH_STATUS_TRANSITIONS.get(
                    current_status, frozenset())
                if target_status not in allowed_statuses:
                    raise RuntimeStoreError(
                        "engineer batch status transition is not allowed")
            elif merged_children == stored_children:
                return self._engineer_batch_row(row)
            now = time.time()
            cursor = db.execute(
                """UPDATE engineer_batches
                   SET status=?,children_json=?,updated_at=?
                   WHERE batch_id=? AND session_id=? AND status=?
                     AND children_json=?""",
                (
                    target_status, encode_json(merged_children), now,
                    batch_id, session_id, current_status, stored_children_json,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeStoreError("engineer batch expected status mismatch")
            updated = db.execute(
                "SELECT * FROM engineer_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
        return self._engineer_batch_row(updated)

    def get_engineer_batch(self, batch_id: str) -> dict[str, Any] | None:
        batch_id = _required_text("batch_id", batch_id)
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM engineer_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
        return None if row is None else self._engineer_batch_row(row)

    def list_engineer_batches(self, session_id: str) -> list[dict[str, Any]]:
        session_id = _required_text("session_id", session_id)
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM engineer_batches WHERE session_id=? "
                "ORDER BY created_at,batch_id", (session_id,)
            ).fetchall()
        return [self._engineer_batch_row(row) for row in rows]

    def mark_engineer_batches_recovery(
        self, session_id: str, goal_id: str
    ) -> list[dict[str, Any]]:
        session_id = _required_text("session_id", session_id)
        goal_id = _required_text("goal_id", goal_id)
        now = time.time()
        with self._transaction() as db:
            rows = db.execute(
                """SELECT * FROM engineer_batches
                   WHERE session_id=? AND goal_id=?
                     AND status IN ('starting','running')""",
                (session_id, goal_id),
            ).fetchall()
            for row in rows:
                children = _safe_children(
                    _decode_json(row["children_json"], "children", list),
                    allow_none=False,
                ) or []
                projected_children = [
                    {
                        **child,
                        "status": (
                            "needs_reconciliation"
                            if child["status"] == "running" else child["status"]
                        ),
                    }
                    for child in children
                ]
                db.execute(
                    """UPDATE engineer_batches
                       SET children_json=?, status='recovery_required',
                           recovery_reason='restarted_before_engineer_recovery',
                           updated_at=?
                       WHERE batch_id=? AND session_id=? AND goal_id=?
                         AND status IN ('starting','running')""",
                    (
                        encode_json(projected_children), now, row["batch_id"],
                        session_id, goal_id,
                    ),
                )
            rows = db.execute(
                "SELECT * FROM engineer_batches WHERE session_id=? "
                "ORDER BY created_at,batch_id", (session_id,)
            ).fetchall()
        return [self._engineer_batch_row(row) for row in rows]

    @staticmethod
    def _engineer_batch_row(row: Any) -> dict[str, Any]:
        task_ids = _decode_json(row["task_ids_json"], "task_ids", list)
        children = _decode_json(row["children_json"], "children", list)
        outcome = None
        if row["outcome_json"]:
            outcome = _decode_json(row["outcome_json"], "outcome", dict)
        return {
            "batch_id": row["batch_id"],
            "session_id": row["session_id"],
            "goal_id": row["goal_id"],
            "parent_run_id": row["parent_run_id"],
            "proposal_id": row["proposal_id"],
            "bundle_set_hash": row["bundle_set_hash"],
            "task_ids": task_ids,
            "children": children,
            "status": row["status"],
            "outcome": outcome,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "recovery_reason": row["recovery_reason"] or "",
        }
