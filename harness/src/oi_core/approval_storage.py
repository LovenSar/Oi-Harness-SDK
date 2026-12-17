"""SQLite journal operations for approval-bound tool continuations."""
from __future__ import annotations

import json
import time
from collections.abc import Mapping
from typing import Any

from .contracts import ToolCall
from .policy import arguments_digest
from .storage_common import RuntimeStoreError, encode_json


def _require_text_fields(fields) -> None:
    for name, value in fields:
        if not isinstance(value, str) or not value.strip():
            raise RuntimeStoreError(f"{name} must be non-empty text")


def _require_resume_fields(session_id: str, source_run_id: str, call_id: str,
                           run_id: str, approved_by: str, workspace: str,
                           policy_version: str) -> None:
    for name, value in (("session_id", session_id), ("source_run_id", source_run_id),
                        ("call_id", call_id), ("run_id", run_id),
                        ("approved_by", approved_by), ("workspace", workspace),
                        ("policy_version", policy_version)):
        if name == "workspace" and isinstance(value, str):
            continue
        if not isinstance(value, str) or not value.strip():
            raise RuntimeStoreError(f"{name} must be non-empty text")


def _require_rejectable_session(db, session_id: str):
    session = db.execute("SELECT status FROM sessions WHERE id=?",
                         (session_id,)).fetchone()
    if session is None or session["status"] != "waiting_approval":
        raise RuntimeStoreError("session is not waiting for approval")
    return session


def _require_waiting_session(db, session_id: str):
    session = db.execute("SELECT status FROM sessions WHERE id=?",
                         (session_id,)).fetchone()
    if session is None:
        raise RuntimeStoreError(f"unknown session {session_id}")
    if session["status"] != "waiting_approval":
        raise RuntimeStoreError(
            f"session is not waiting for approval (status={session['status']})")
    return session


def _require_waiting_source(db, source_run_id: str, session_id: str):
    source = db.execute("SELECT session_id,status FROM runs WHERE id=?",
                        (source_run_id,)).fetchone()
    if (source is None or source["session_id"] != session_id or
            source["status"] != "waiting_approval"):
        raise RuntimeStoreError("approval source run is not pending")
    return source


def _require_pending_approval(db, source_run_id: str, call_id: str, session_id: str):
    approval = db.execute("""SELECT status FROM approval_requests
        WHERE run_id=? AND call_id=? AND session_id=?""",
                          (source_run_id, call_id, session_id)).fetchone()
    if approval is None or approval["status"] != "pending":
        raise RuntimeStoreError("approval request is not pending")
    return approval


def _require_rejectable_invocation(db, source_run_id: str, call_id: str):
    invocation = db.execute("""SELECT state,result_json FROM tool_invocations
        WHERE run_id=? AND call_id=?""", (source_run_id, call_id)).fetchone()
    if invocation is None or invocation["state"] != "not_started_result_committed":
        raise RuntimeStoreError("approval invocation is no longer safely rejectable")
    try:
        result = json.loads(invocation["result_json"] or "null")
    except (TypeError, ValueError) as exc:
        raise RuntimeStoreError("approval source invocation is corrupt") from exc
    if not isinstance(result, dict) or result.get("status") != "approval_required":
        raise RuntimeStoreError("approval source has no matching pending result")
    return invocation


def _mark_approval_rejected(db, source_run_id: str, call_id: str, now: float) -> None:
    updated = db.execute("""UPDATE approval_requests SET status='rejected',
        updated_at=? WHERE run_id=? AND call_id=? AND status='pending'""",
                         (now, source_run_id, call_id))
    if updated.rowcount != 1:
        raise RuntimeStoreError("approval request changed while it was being rejected")


def _rejection_message(call_id: str, rejected_by: str) -> dict[str, str]:
    return {"role": "user", "content":
            f"Approval denied by {rejected_by.strip()} for tool call {call_id}. "
            "The saved tool call was not executed."}


def _append_approval_message(db, session_id: str, run_id: str, message: dict[str, Any],
                             now: float) -> None:
    ordinal = db.execute(
        "SELECT COALESCE(MAX(ordinal), -1)+1 FROM messages WHERE session_id=?",
        (session_id,)).fetchone()[0]
    db.execute("INSERT INTO messages VALUES (?, ?, ?, 'approval', ?, ?)",
               (session_id, ordinal, run_id, encode_json(message), now))


def _release_session(db, session_id: str, now: float) -> str:
    remaining = db.execute("""SELECT 1 FROM approval_requests
        WHERE session_id=? AND status IN ('pending','approved') LIMIT 1""",
                           (session_id,)).fetchone()
    status = "waiting_approval" if remaining else "idle"
    db.execute("UPDATE sessions SET status=?,updated_at=? WHERE id=?",
               (status, now, session_id))
    return status


def _require_resume_approval(db, source_run_id: str, call_id: str, workspace: str,
                             policy_version: str):
    approval = db.execute("""SELECT * FROM approval_requests
        WHERE run_id=? AND call_id=?""", (source_run_id, call_id)).fetchone()
    if approval is None or approval["status"] != "pending":
        raise RuntimeStoreError("approval request is not pending")
    if (approval["workspace"] != workspace or
            approval["policy_version"] != policy_version):
        raise RuntimeStoreError("approval context no longer matches the active policy")
    return approval


def _require_resumable_invocation(db, source_run_id: str, call_id: str, approval):
    invocation = db.execute("""SELECT name,arguments_json,state,result_json
        FROM tool_invocations WHERE run_id=? AND call_id=?""",
                            (source_run_id, call_id)).fetchone()
    if (invocation is None or invocation["name"] != approval["tool_name"] or
            invocation["state"] != "not_started_result_committed"):
        raise RuntimeStoreError("approved tool invocation is not safely resumable")
    return invocation


def _resume_call(invocation, call_id: str, approval) -> ToolCall:
    try:
        original_arguments = json.loads(invocation["arguments_json"])
        approved_arguments_json = approval["approved_arguments_json"]
        arguments = (original_arguments if approved_arguments_json is None else
                     json.loads(approved_arguments_json))
        result = json.loads(invocation["result_json"] or "null")
    except (TypeError, ValueError) as exc:
        raise RuntimeStoreError("approval source invocation is corrupt") from exc
    if (not isinstance(original_arguments, dict) or not isinstance(arguments, dict) or
            not isinstance(result, dict) or
            result.get("status") != "approval_required"):
        raise RuntimeStoreError("approval source has no matching pending result")
    call = ToolCall(call_id, invocation["name"], arguments)
    if arguments_digest(call) != approval["arguments_sha256"]:
        raise RuntimeStoreError("approval argument digest does not match its approved arguments")
    return call


def _start_resume_run(db, source_run_id: str, run_id: str, session_id: str,
                      now: float) -> None:
    source_task = db.execute(
        "SELECT task_id FROM runs WHERE id=?", (source_run_id,)).fetchone()
    task_id = source_task["task_id"] if source_task is not None else ""
    db.execute("""INSERT INTO runs
        (id, session_id, task_id, status, started_at, ended_at, outcome_json)
        VALUES(?, ?, ?, 'running', ?, NULL, NULL)""",
               (run_id, session_id, task_id, now))
    db.execute("UPDATE sessions SET status='running',updated_at=? WHERE id=?",
               (now, session_id))


def _grant_message(call_id: str, approved_by: str) -> dict[str, str]:
    return {"role": "user", "content":
            f"Approval granted by {approved_by} for tool call {call_id}. "
            "The runtime will execute the saved call once."}


def _authorize_resume(db, source_run_id: str, call_id: str, run_id: str,
                      approved_by: str, now: float) -> None:
    updated = db.execute("""UPDATE approval_requests SET status='approved',approved_by=?,
        resumed_run_id=?,updated_at=? WHERE run_id=? AND call_id=? AND status='pending'""",
                         (approved_by, run_id, now, source_run_id, call_id))
    if updated.rowcount != 1:
        raise RuntimeStoreError("approval request changed while it was being resumed")


class ApprovalStorageMixin:
    """Approval persistence methods shared by the SQLite runtime store."""

    def reject_approval_request(self, session_id: str, source_run_id: str,
                                call_id: str, rejected_by: str) -> dict[str, Any]:
        """Persist an explicit rejection without starting the saved tool call."""
        _require_text_fields((("session_id", session_id),
                              ("source_run_id", source_run_id),
                              ("call_id", call_id), ("rejected_by", rejected_by)))
        if not self._leases.try_acquire(session_id):
            raise RuntimeStoreError("session already has an active process owner")
        now = time.time()
        try:
            with self._transaction() as db:
                _require_rejectable_session(db, session_id)
                _require_waiting_source(db, source_run_id, session_id)
                _require_pending_approval(db, source_run_id, call_id, session_id)
                _require_rejectable_invocation(db, source_run_id, call_id)
                _mark_approval_rejected(db, source_run_id, call_id, now)
                message = _rejection_message(call_id, rejected_by)
                _append_approval_message(db, session_id, source_run_id, message, now)
                status = _release_session(db, session_id, now)
                outcome = {"message": message, "session_status": status,
                           "session_id": session_id, "run_id": source_run_id,
                           "call_id": call_id, "rejected_by": rejected_by.strip()}
            self._leases.release(session_id)
            return outcome
        except Exception:
            self._leases.release(session_id)
            raise

    def begin_approval_resume(self, session_id: str, source_run_id: str, call_id: str,
                              run_id: str, approved_by: str, workspace: str,
                              policy_version: str) -> dict[str, Any]:
        """Atomically claim a waiting session and authorize one persisted tool call."""
        _require_resume_fields(session_id, source_run_id, call_id, run_id,
                               approved_by, workspace, policy_version)
        if not self._leases.try_acquire(session_id):
            raise RuntimeStoreError("session already has an active process owner")
        now = time.time()
        try:
            with self._transaction() as db:
                _require_waiting_session(db, session_id)
                _require_waiting_source(db, source_run_id, session_id)
                approval = _require_resume_approval(db, source_run_id, call_id,
                                                    workspace, policy_version)
                invocation = _require_resumable_invocation(
                    db, source_run_id, call_id, approval)
                call = _resume_call(invocation, call_id, approval)
                _start_resume_run(db, source_run_id, run_id, session_id, now)
                message = _grant_message(call_id, approved_by)
                _append_approval_message(db, session_id, run_id, message, now)
                _authorize_resume(db, source_run_id, call_id, run_id,
                                  approved_by, now)
                return {"call": {"id": call.id, "name": call.name,
                                 "arguments": dict(call.arguments)},
                        "message": message, "source_run_id": source_run_id,
                        "call_id": call_id, "approved_by": approved_by,
                        "workspace": workspace, "policy_version": policy_version,
                        "arguments_sha256": approval["arguments_sha256"]}
        except Exception:
            self._leases.release(session_id)
            raise

    def record_approval_request(self, session_id: str, run_id: str,
                                call: Any, decision: Any, *,
                                original_arguments: Mapping[str, Any] | None = None) -> None:
        """Persist the exact authorization context before exposing a pending approval."""
        action = getattr(getattr(decision, "action", None), "value", None)
        if action != "require_approval":
            raise RuntimeStoreError("only approval-required decisions can be persisted")
        if original_arguments is None:
            original_arguments = call.arguments
        if not isinstance(original_arguments, Mapping):
            raise RuntimeStoreError("original tool arguments must be an object")
        original_arguments_json = encode_json(dict(original_arguments))
        approved_arguments_json = encode_json(dict(call.arguments))
        if (getattr(decision, "call_id", None) != call.id or
                getattr(decision, "tool_name", None) != call.name or
                getattr(decision, "arguments_sha256", None) != arguments_digest(call)):
            raise RuntimeStoreError("approval decision does not match the tool invocation")
        capabilities = tuple(getattr(decision, "required_capabilities", ()))
        if not all(isinstance(item, str) and item for item in capabilities):
            raise RuntimeStoreError("approval decision has invalid capability metadata")
        values = (
            session_id, run_id, call.id, call.name, decision.arguments_sha256,
            approved_arguments_json, decision.workspace, decision.policy_version,
            encode_json(list(capabilities)),
        )
        if not all(isinstance(value, str) for value in values):
            raise RuntimeStoreError("approval decision fields must be text")
        now = time.time()
        with self._transaction() as db:
            self._require_running_run(db, session_id, run_id)
            invocation = db.execute(
                "SELECT name,arguments_json,state FROM tool_invocations "
                "WHERE run_id=? AND call_id=?", (run_id, call.id),
            ).fetchone()
            if (invocation is None or invocation["name"] != call.name
                    or invocation["arguments_json"] != original_arguments_json
                    or invocation["state"] not in {"prepared", "running"}):
                raise RuntimeStoreError("approval does not match a pending tool invocation")
            db.execute("""INSERT INTO approval_requests
                (session_id,run_id,call_id,tool_name,arguments_sha256,approved_arguments_json,
                 workspace,policy_version,required_capabilities_json,status,approved_by,
                 created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,'pending',NULL,?,?)
                ON CONFLICT(run_id,call_id) DO NOTHING""",
                       (*values, now, now))
            existing = db.execute("""SELECT session_id,tool_name,arguments_sha256,
                approved_arguments_json,workspace,policy_version,required_capabilities_json,status
                FROM approval_requests
                WHERE run_id=? AND call_id=?""", (run_id, call.id)).fetchone()
            expected = (session_id, call.name, decision.arguments_sha256,
                        approved_arguments_json, decision.workspace,
                        decision.policy_version, encode_json(list(capabilities)), "pending")
            if existing is None or tuple(existing) != expected:
                raise RuntimeStoreError("conflicting approval request already exists")

    def list_approval_requests(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("""SELECT a.*,i.arguments_json,i.state AS invocation_state
                FROM approval_requests a JOIN tool_invocations i
                  ON i.run_id=a.run_id AND i.call_id=a.call_id
                WHERE a.run_id=? ORDER BY a.created_at,a.call_id""", (run_id,)).fetchall()
        try:
            approvals = []
            for row in rows:
                original_arguments = json.loads(row["arguments_json"])
                arguments = (original_arguments
                             if row["approved_arguments_json"] is None else
                             json.loads(row["approved_arguments_json"]))
                if not isinstance(original_arguments, dict) or not isinstance(arguments, dict):
                    raise ValueError("approval arguments must be objects")
                call = ToolCall(row["call_id"], row["tool_name"], arguments)
                if arguments_digest(call) != row["arguments_sha256"]:
                    raise RuntimeStoreError(
                        "approval argument digest does not match its approved arguments")
                approvals.append({
                    "session_id": row["session_id"], "run_id": row["run_id"],
                    "call_id": row["call_id"], "tool_name": row["tool_name"],
                    "original_arguments": original_arguments,
                    "arguments": arguments,
                    "arguments_sha256": row["arguments_sha256"],
                    "workspace": row["workspace"], "policy_version": row["policy_version"],
                    "required_capabilities": json.loads(row["required_capabilities_json"]),
                    "status": row["status"], "approved_by": row["approved_by"],
                    "resumed_run_id": row["resumed_run_id"],
                    "invocation_state": row["invocation_state"],
                    "created_at": row["created_at"], "updated_at": row["updated_at"],
                })
            return approvals
        except RuntimeStoreError:
            raise
        except (TypeError, ValueError) as exc:
            raise RuntimeStoreError(f"run {run_id} has corrupt approval data") from exc
