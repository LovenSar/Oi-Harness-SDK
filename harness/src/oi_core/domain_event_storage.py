"""Durable idempotent mirrors of domain-owned lifecycle events."""
from __future__ import annotations

import json
import time
from typing import Any, Mapping

from .storage_common import DomainEventConflict, RuntimeStoreError, encode_json


class DomainEventStorageMixin:
    """Mirror immutable domain events without claiming a cross-database transaction."""

    def record_domain_event(self, domain: str, domain_run_id: str,
                            source_event_id: str, kind: str,
                            source_sha256: str,
                            payload: Mapping[str, Any]) -> dict[str, Any]:
        for name, value in (("domain", domain), ("domain_run_id", domain_run_id),
                            ("source_event_id", source_event_id), ("kind", kind)):
            if not isinstance(value, str) or not value.strip():
                raise RuntimeStoreError(f"{name} is required")
        if any(char.isspace() for char in domain) or len(domain) > 64:
            raise RuntimeStoreError("domain must be a short token")
        if (not isinstance(source_sha256, str) or len(source_sha256) != 64 or
                any(char not in "0123456789abcdef" for char in source_sha256)):
            raise RuntimeStoreError("source event hash must be a lowercase SHA-256 digest")
        if not isinstance(payload, Mapping):
            raise RuntimeStoreError("domain event payload must be an object")
        payload = dict(payload)
        if (payload.get("source_event_id") != source_event_id or
                payload.get("source_event_sha256") != source_sha256 or
                payload.get("source_kind") != kind):
            raise RuntimeStoreError("domain event payload identity does not match")
        encoded = encode_json(payload)
        try:
            saved_payload = json.loads(encoded)
        except (TypeError, ValueError) as exc:
            raise RuntimeStoreError("domain event payload cannot be decoded") from exc
        created_at = time.time()
        with self._transaction() as db:
            row = db.execute("""SELECT kind,source_sha256,payload_json,created_at
                FROM domain_events WHERE domain=? AND domain_run_id=? AND source_event_id=?""",
                             (domain, domain_run_id, source_event_id)).fetchone()
            if row is not None:
                if (row["kind"] != kind or row["source_sha256"] != source_sha256 or
                        row["payload_json"] != encoded):
                    raise DomainEventConflict(
                        "domain event identity was reused with different content")
                return self._domain_event(domain, domain_run_id, source_event_id, row)
            db.execute("""INSERT INTO domain_events
                (domain,domain_run_id,source_event_id,kind,source_sha256,payload_json,created_at)
                VALUES(?,?,?,?,?,?,?)""",
                       (domain, domain_run_id, source_event_id, kind, source_sha256,
                        encoded, created_at))
        return {"domain": domain, "domain_run_id": domain_run_id,
                "source_event_id": source_event_id, "kind": kind,
                "source_sha256": source_sha256, "payload": saved_payload,
                "created_at": created_at}

    def list_domain_events(self, domain: str, domain_run_id: str) -> list[dict[str, Any]]:
        if (not isinstance(domain, str) or not domain.strip() or
                not isinstance(domain_run_id, str) or not domain_run_id.strip()):
            raise RuntimeStoreError("domain and domain_run_id are required")
        with self._lock:
            rows = self._db.execute("""SELECT source_event_id,kind,source_sha256,
                payload_json,created_at FROM domain_events
                WHERE domain=? AND domain_run_id=? ORDER BY rowid""",
                                    (domain, domain_run_id)).fetchall()
        result = []
        for row in rows:
            result.append(self._domain_event(domain, domain_run_id,
                                             row["source_event_id"], row))
        return result

    @staticmethod
    def _domain_event(domain: str, domain_run_id: str, source_event_id: str,
                      row: Any) -> dict[str, Any]:
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError) as exc:
            raise RuntimeStoreError("domain event payload is corrupt") from exc
        if not isinstance(payload, dict):
            raise RuntimeStoreError("domain event payload is not an object")
        return {"domain": domain, "domain_run_id": domain_run_id,
                "source_event_id": source_event_id, "kind": row["kind"],
                "source_sha256": row["source_sha256"], "payload": payload,
                "created_at": row["created_at"]}
