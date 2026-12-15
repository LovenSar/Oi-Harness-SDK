"""Idempotent shared-journal acknowledgements for domain approvals."""
from __future__ import annotations

import json
import re
import time
from typing import Any
from uuid import uuid4

from .storage_common import RuntimeStoreError, encode_json


_APPROVAL_STATUSES = {"approved", "rejected", "failed"}
_RUN_OUTCOMES = {"completed", "cancelled"}
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _require_domain_approval_inputs(session_id: str, run_id: str, call_id: str,
                                    operation_id: str, approval_id: str,
                                    approval_status: str, result_sha256: str,
                                    run_outcome: str) -> None:
    for name, value in (("session_id", session_id), ("run_id", run_id),
                        ("call_id", call_id), ("operation_id", operation_id),
                        ("approval_id", approval_id)):
        if not isinstance(value, str) or not value.strip():
            raise RuntimeStoreError(f"{name} is required")
    if (not isinstance(approval_status, str) or
            approval_status not in _APPROVAL_STATUSES):
        raise RuntimeStoreError("unsupported domain approval status")
    if not isinstance(result_sha256, str) or not _SHA256.fullmatch(result_sha256):
        raise RuntimeStoreError("invalid domain approval result digest")
    if not isinstance(run_outcome, str) or run_outcome not in _RUN_OUTCOMES:
        raise RuntimeStoreError("unsupported domain approval run outcome")


def _domain_approval_payload(operation_id: str, call_id: str, approval_id: str,
                             approval_status: str,
                             result_sha256: str) -> dict[str, Any]:
    return {
        "domain": "research", "operation_id": operation_id,
        "call_id": call_id, "approval_id": approval_id,
        "status": approval_status, "result_sha256": result_sha256,
    }


def _require_domain_approval_run(db, run_id: str, session_id: str):
    run = db.execute("SELECT session_id,status,outcome_json FROM runs WHERE id=?",
                     (run_id,)).fetchone()
    if run is None or run["session_id"] != session_id:
        raise RuntimeStoreError("domain approval references an unknown run")
    return run


def _require_domain_approval_invocation(db, run_id: str, call_id: str,
                                        operation_id: str):
    invocation = db.execute("""SELECT name,domain,domain_operation_id,state,result_json
        FROM tool_invocations WHERE run_id=? AND call_id=?""",
                            (run_id, call_id)).fetchone()
    if (invocation is None or invocation["domain"] != "research" or
            invocation["domain_operation_id"] != operation_id or
            invocation["state"] != "not_started_result_committed"):
        raise RuntimeStoreError("domain approval does not match a completed invocation")
    return invocation


def _require_domain_approval_result(invocation, approval_id: str) -> None:
    try:
        invocation_result = json.loads(invocation["result_json"] or "null")
        output = json.loads(invocation_result.get("output", "null"))
    except (AttributeError, TypeError, ValueError) as exc:
        raise RuntimeStoreError("domain approval invocation result is corrupt") from exc
    if (not isinstance(invocation_result, dict) or
            invocation_result.get("status") != "approval_required" or
            not isinstance(output, dict) or output.get("approval_id") != approval_id or
            output.get("status") != "pending_user_approval"):
        raise RuntimeStoreError("domain approval id does not match the tool result")


def _require_committed_operation_receipt(store, run_id: str, call_id: str,
                                         operation_id: str) -> None:
    head = store.domain_receipt_head(run_id, call_id)
    if (head is None or head.get("domain") != "research" or
            head.get("operation_id") != operation_id or
            head.get("receipt_status") != "done"):
        raise RuntimeStoreError("domain approval has no committed operation receipt")


def _prior_domain_approval(db, run_id: str, payload: dict[str, Any], approval_id: str,
                           operation_id: str, call_id: str) -> dict[str, Any] | None:
    prior_rows = db.execute("""SELECT sequence,event_id,payload_json,created_at
        FROM events WHERE run_id=? AND kind='domain_approval_resolved'
        ORDER BY sequence""", (run_id,)).fetchall()
    for row in prior_rows:
        try:
            prior = json.loads(row["payload_json"])
        except (TypeError, ValueError) as exc:
            raise RuntimeStoreError("domain approval event is corrupt") from exc
        if not isinstance(prior, dict):
            raise RuntimeStoreError("domain approval event is corrupt")
        same_approval = prior.get("approval_id") == approval_id
        same_operation = (prior.get("operation_id") == operation_id and
                          prior.get("call_id") == call_id)
        if not same_approval and not same_operation:
            continue
        if prior != payload:
            raise RuntimeStoreError("domain approval result conflicts with its journal event")
        return {**payload, "sequence": row["sequence"], "event_id": row["event_id"],
                "created_at": row["created_at"], "idempotent": True}
    return None


def _append_domain_approval_event(db, session_id: str, run_id: str, encoded: str,
                                  created: float) -> tuple[int, str]:
    sequence = db.execute(
        "SELECT COALESCE(MAX(sequence),0)+1 FROM events WHERE session_id=?",
        (session_id,),
    ).fetchone()[0]
    event_id = uuid4().hex
    db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (
        session_id, sequence, event_id, run_id, "",
        "domain_approval_resolved", encoded, created,
    ))
    return sequence, event_id


def _complete_domain_approval_run(db, run, run_id: str, session_id: str,
                                  payload: dict[str, Any], run_outcome: str,
                                  created: float) -> None:
    try:
        outcome = json.loads(run["outcome_json"] or "{}")
    except (TypeError, ValueError) as exc:
        raise RuntimeStoreError("runtime run outcome is corrupt") from exc
    if not isinstance(outcome, dict):
        raise RuntimeStoreError("runtime run outcome is corrupt")
    outcome["domain_approval"] = payload
    db.execute("UPDATE runs SET status=?,outcome_json=? WHERE id=?",
               (run_outcome, encode_json(outcome), run_id))
    pending_shared_approval = db.execute("""SELECT 1 FROM approval_requests
        WHERE session_id=? AND status IN ('pending','approved') LIMIT 1""",
                                        (session_id,)).fetchone()
    if pending_shared_approval is None:
        db.execute("UPDATE sessions SET status='idle',updated_at=? WHERE id=?",
                   (created, session_id))


class DomainApprovalStorageMixin:
    """Link a completed domain approval to its durable shared tool invocation."""

    def record_domain_approval(self, session_id: str, run_id: str, call_id: str,
                               operation_id: str, approval_id: str,
                               approval_status: str, result_sha256: str, *,
                               run_outcome: str = "completed") -> dict[str, Any]:
        _require_domain_approval_inputs(session_id, run_id, call_id, operation_id,
                                        approval_id, approval_status, result_sha256,
                                        run_outcome)
        payload = _domain_approval_payload(operation_id, call_id, approval_id,
                                           approval_status, result_sha256)
        encoded = encode_json(payload)
        created = time.time()
        with self._transaction() as db:
            run = _require_domain_approval_run(db, run_id, session_id)
            if run["status"] == "running":
                return {**payload, "deferred": True}

            invocation = _require_domain_approval_invocation(
                db, run_id, call_id, operation_id)
            _require_domain_approval_result(invocation, approval_id)
            _require_committed_operation_receipt(self, run_id, call_id, operation_id)

            recorded = _prior_domain_approval(db, run_id, payload, approval_id,
                                             operation_id, call_id)
            if recorded is not None:
                return recorded

            if run["status"] not in {"waiting_approval", "completed", "cancelled"}:
                raise RuntimeStoreError("runtime run is not awaiting this domain approval")
            sequence, event_id = _append_domain_approval_event(
                db, session_id, run_id, encoded, created)
            if run["status"] == "waiting_approval":
                _complete_domain_approval_run(db, run, run_id, session_id,
                                              payload, run_outcome, created)
        return {**payload, "sequence": sequence, "event_id": event_id,
                "created_at": created, "idempotent": False}
