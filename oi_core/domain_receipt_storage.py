"""Shared runtime acknowledgements for domain-owned operation receipts."""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Mapping
from uuid import uuid4

from .storage_common import RuntimeStoreError, encode_json


_RECEIPT_STATUSES = {"not_started", "unknown", "done", "reconciled"}
_FINAL_INVOCATION_STATES = {
    "result_committed", "unknown_result_committed",
    "not_started_result_committed", "reconciled_result_committed",
}


def _require_domain_receipt_text_fields(session_id: str, run_id: str, call_id: str,
                                        domain: str, operation_id: str) -> None:
    for name, value in (("session_id", session_id), ("run_id", run_id),
                        ("call_id", call_id), ("domain", domain),
                        ("operation_id", operation_id)):
        if not isinstance(value, str) or not value.strip():
            raise RuntimeStoreError(f"{name} is required")


def _require_domain_receipt_request(receipt_status: str, receipt_payload: Mapping[str, Any],
                                    supersedes_sha256: str) -> None:
    if (not isinstance(receipt_status, str) or
            receipt_status not in _RECEIPT_STATUSES):
        raise RuntimeStoreError("unsupported domain receipt status")
    if not isinstance(receipt_payload, Mapping):
        raise RuntimeStoreError("domain receipt payload must be an object")
    if (not isinstance(supersedes_sha256, str) or
            (supersedes_sha256 and (len(supersedes_sha256) != 64 or
             any(char not in "0123456789abcdef" for char in supersedes_sha256)))):
        raise RuntimeStoreError("invalid superseded domain receipt hash")


def _domain_receipt_payload(receipt_payload: Mapping[str, Any], domain: str,
                            operation_id: str,
                            receipt_status: str) -> dict[str, Any]:
    payload = dict(receipt_payload)
    if payload.get("domain") != domain or payload.get("operation_id") != operation_id:
        raise RuntimeStoreError("domain receipt payload identity does not match")
    if payload.get("status") != receipt_status:
        raise RuntimeStoreError("domain receipt payload status does not match")
    return payload


def _domain_receipt_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(encode_json(payload).encode("utf-8")).hexdigest()


def _require_receipt_run(db, run_id: str, session_id: str):
    run = db.execute("SELECT session_id,status FROM runs WHERE id=?", (run_id,)).fetchone()
    if run is None or run["session_id"] != session_id:
        raise RuntimeStoreError("domain receipt references an unknown run")
    if run["status"] == "running":
        raise RuntimeStoreError("domain receipt cannot precede runtime run completion")
    return run


def _require_receipt_invocation(db, run_id: str, call_id: str, domain: str,
                                operation_id: str):
    invocation = db.execute("""SELECT domain,domain_operation_id,state
        FROM tool_invocations WHERE run_id=? AND call_id=?""",
                            (run_id, call_id)).fetchone()
    if (invocation is None or invocation["domain"] != domain or
            invocation["domain_operation_id"] != operation_id or
            invocation["state"] not in _FINAL_INVOCATION_STATES):
        raise RuntimeStoreError("domain receipt does not match a completed invocation")
    return invocation


def _receipt_event_payload(row) -> dict[str, Any]:
    try:
        payload = json.loads(row["payload_json"])
    except (TypeError, ValueError) as exc:
        raise RuntimeStoreError("domain receipt event is corrupt") from exc
    if not isinstance(payload, dict):
        raise RuntimeStoreError("domain receipt event is corrupt")
    return payload


def _require_receipt_identity(payload: dict[str, Any]) -> tuple[str, str, str, str]:
    event_call_id = payload.get("call_id")
    domain = payload.get("domain")
    operation_id = payload.get("operation_id")
    supersedes = payload.get("supersedes_sha256", "")
    if (not isinstance(event_call_id, str) or not event_call_id.strip() or
            not isinstance(domain, str) or not domain.strip() or
            not isinstance(operation_id, str) or not operation_id.strip() or
            not isinstance(supersedes, str)):
        raise RuntimeStoreError("domain receipt event is corrupt")
    return event_call_id, domain, operation_id, supersedes


def _require_receipt_digest(payload: dict[str, Any], seen: set[str]) -> tuple[str, str]:
    digest = payload.get("receipt_sha256")
    status = payload.get("receipt_status")
    if (not isinstance(digest, str) or len(digest) != 64 or
            any(char not in "0123456789abcdef" for char in digest) or
            status not in _RECEIPT_STATUSES or digest in seen):
        raise RuntimeStoreError("domain receipt event is corrupt")
    return digest, status


def _require_receipt_successor(head: dict[str, Any] | None, payload: dict[str, Any],
                               supersedes: str, status: str) -> None:
    if head is None:
        if supersedes:
            raise RuntimeStoreError("domain receipt chain has no predecessor")
        return
    if (supersedes != head["receipt_sha256"] or status != "reconciled" or
            payload["domain"] != head["domain"] or
            payload["operation_id"] != head["operation_id"]):
        raise RuntimeStoreError("domain receipt chain does not supersede its head")


def _require_receipt_binding(head: dict[str, Any] | None, domain: str,
                             operation_id: str) -> None:
    if head and (head.get("domain") != domain or
                 head.get("operation_id") != operation_id):
        raise RuntimeStoreError("domain receipt binding changed")


def _receipt_is_replay(head: dict[str, Any] | None, receipt_hash: str,
                       receipt_status: str) -> bool:
    if not (head and head.get("receipt_sha256") == receipt_hash):
        return False
    if head.get("receipt_status") != receipt_status:
        raise RuntimeStoreError("domain receipt hash has conflicting status")
    return True


def _require_receipt_succession(head: dict[str, Any] | None, receipt_status: str,
                                supersedes_sha256: str) -> None:
    expected_predecessor = head.get("receipt_sha256", "") if head else ""
    if supersedes_sha256 != expected_predecessor:
        raise RuntimeStoreError("new domain receipt must supersede the current head")
    if head and receipt_status != "reconciled":
        raise RuntimeStoreError("only reconciliation may replace a domain receipt")


def _append_domain_receipt_event(db, session_id: str, run_id: str, call_id: str,
                                 domain: str, operation_id: str, receipt_status: str,
                                 receipt_hash: str, supersedes_sha256: str,
                                 now: float) -> tuple[dict[str, Any], int]:
    sequence = db.execute(
        "SELECT COALESCE(MAX(sequence),0)+1 FROM events WHERE session_id=?",
        (session_id,),
    ).fetchone()[0]
    event_payload = {
        "call_id": call_id, "domain": domain,
        "operation_id": operation_id,
        "receipt_status": receipt_status,
        "receipt_sha256": receipt_hash,
    }
    if supersedes_sha256:
        event_payload["supersedes_sha256"] = supersedes_sha256
    db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (
        session_id, sequence, uuid4().hex, run_id, "",
        "domain_receipt_recorded", encode_json(event_payload), now,
    ))
    return event_payload, sequence


class DomainReceiptStorageMixin:
    """Record idempotent, append-only acknowledgements after domain commits."""

    def domain_operation_invocations(self, domain: str,
                                     operation_id: str) -> list[dict[str, Any]]:
        if (not isinstance(domain, str) or not domain.strip() or
                not isinstance(operation_id, str) or not operation_id.strip()):
            raise RuntimeStoreError("domain and operation_id are required")
        with self._lock:
            rows = self._db.execute("""SELECT r.session_id,i.run_id,i.call_id,i.name,
                i.arguments_json,i.state,i.result_json,i.domain,i.domain_operation_id
                FROM tool_invocations i JOIN runs r ON r.id=i.run_id
                WHERE i.domain=? AND i.domain_operation_id=?
                ORDER BY r.started_at,i.ordinal,i.run_id""",
                                    (domain, operation_id)).fetchall()
        result = []
        try:
            for row in rows:
                arguments = json.loads(row["arguments_json"])
                saved_result = (json.loads(row["result_json"])
                                if row["result_json"] else None)
                if (not isinstance(arguments, dict) or
                        (saved_result is not None and not isinstance(saved_result, dict))):
                    raise RuntimeStoreError("domain invocation data is corrupt")
                result.append({
                    "session_id": row["session_id"], "run_id": row["run_id"],
                    "call_id": row["call_id"], "name": row["name"],
                    "arguments": arguments, "state": row["state"],
                    "result": saved_result, "domain": row["domain"],
                    "operation_id": row["domain_operation_id"],
                })
        except (TypeError, ValueError) as exc:
            raise RuntimeStoreError("domain invocation data is corrupt") from exc
        return result

    def domain_receipt_head(self, run_id: str, call_id: str) -> dict[str, Any] | None:
        if (not isinstance(run_id, str) or not run_id.strip() or
                not isinstance(call_id, str) or not call_id.strip()):
            raise RuntimeStoreError("run_id and call_id are required")
        with self._lock:
            rows = self._db.execute("""SELECT sequence,payload_json FROM events
                WHERE run_id=? AND kind='domain_receipt_recorded' ORDER BY sequence""",
                                    (run_id,)).fetchall()
        return self._receipt_chain_head(rows, call_id)

    @staticmethod
    def _receipt_chain_head(rows, call_id: str) -> dict[str, Any] | None:
        head = None
        seen: set[str] = set()
        try:
            for row in rows:
                payload = _receipt_event_payload(row)
                event_call_id, domain, operation_id, supersedes = (
                    _require_receipt_identity(payload))
                digest, status = _require_receipt_digest(payload, seen)
                if event_call_id != call_id:
                    continue
                _require_receipt_successor(head, payload, supersedes, status)
                head = dict(payload)
                seen.add(digest)
        except (TypeError, ValueError) as exc:
            raise RuntimeStoreError("domain receipt event is corrupt") from exc
        return head

    def record_domain_receipt(self, session_id: str, run_id: str, call_id: str,
                              domain: str, operation_id: str,
                              receipt_status: str,
                              receipt_payload: Mapping[str, Any], *,
                              supersedes_sha256: str = "") -> dict[str, Any]:
        _require_domain_receipt_text_fields(session_id, run_id, call_id, domain,
                                            operation_id)
        _require_domain_receipt_request(receipt_status, receipt_payload,
                                        supersedes_sha256)
        payload = _domain_receipt_payload(receipt_payload, domain, operation_id,
                                          receipt_status)
        receipt_hash = _domain_receipt_hash(payload)
        now = time.time()
        with self._transaction() as db:
            _require_receipt_run(db, run_id, session_id)
            _require_receipt_invocation(db, run_id, call_id, domain, operation_id)
            rows = db.execute("""SELECT sequence,payload_json FROM events
                WHERE run_id=? AND kind='domain_receipt_recorded' ORDER BY sequence""",
                              (run_id,)).fetchall()
            head = self._receipt_chain_head(rows, call_id)
            _require_receipt_binding(head, domain, operation_id)
            if _receipt_is_replay(head, receipt_hash, receipt_status):
                return {**head, "idempotent": True}
            _require_receipt_succession(head, receipt_status, supersedes_sha256)
            event_payload, sequence = _append_domain_receipt_event(
                db, session_id, run_id, call_id, domain, operation_id,
                receipt_status, receipt_hash, supersedes_sha256, now)
        return {**event_payload, "sequence": sequence, "idempotent": False}
