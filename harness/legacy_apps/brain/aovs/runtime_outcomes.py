"""Idempotently mirror immutable AOVS report lifecycle events to the runtime journal."""
from __future__ import annotations

from collections.abc import Mapping
import sqlite3
from typing import Any

from agent_runtime.contracts import DomainOutcome
from agent_runtime.storage_common import DomainEventConflict, RuntimeStoreError

from .util import AppError, digest, dumps


class AOVSRuntimeOutcomeSync:
    """Keep the research event log authoritative and repair its runtime mirror on retry."""

    EVENT_KINDS = frozenset({
        "report_draft", "human_accept", "needs_reconciliation",
        "operation_reconciled",
    })

    def __init__(self, domain_store: Any, runtime_store: Any):
        self.domain_store = domain_store
        self.runtime_store = runtime_store

    def sync_run(self, run_id: str) -> list[dict[str, Any]]:
        if not isinstance(run_id, str) or not run_id.strip():
            raise AppError("研究任务标识无效", 409, "runtime_checkpoint_invalid")
        events: list[dict[str, Any]] = []
        after = 0
        accepted_event_seen = False
        while True:
            try:
                page = self.domain_store.events(run_id, after=after, limit=500)
            except (RuntimeStoreError, sqlite3.DatabaseError, OSError) as exc:
                raise AppError("无法读取研究领域事件；共享账本同步未完成", 409,
                               "runtime_outcome_sync") from exc
            if not isinstance(page, list) or any(not isinstance(item, Mapping) for item in page):
                raise AppError("研究领域事件结构无效", 409, "runtime_ledger_mismatch")
            for event in page:
                if event.get("kind") not in self.EVENT_KINDS:
                    continue
                accepted_event_seen = accepted_event_seen or event.get("kind") == "human_accept"
                normalized = self._normalize(run_id, event)
                try:
                    mirrored = self.runtime_store.record_domain_event(**normalized)
                except DomainEventConflict as exc:
                    raise AppError("同一研究事件标识对应不同共享账本内容", 409,
                                   "runtime_ledger_mismatch") from exc
                except (RuntimeStoreError, sqlite3.DatabaseError, OSError) as exc:
                    raise AppError("研究领域事件已保存，但共享运行账本尚未同步；可安全重试",
                                   409, "runtime_outcome_sync") from exc
                events.append(mirrored)
                outcome_event = self._normalize_domain_outcome(
                    run_id, event, normalized["source_sha256"])
                if outcome_event is not None:
                    try:
                        mirrored_outcome = self.runtime_store.record_domain_event(
                            **outcome_event)
                    except DomainEventConflict as exc:
                        raise AppError("同一研究结果标识对应不同共享账本内容", 409,
                                       "runtime_ledger_mismatch") from exc
                    except (RuntimeStoreError, sqlite3.DatabaseError, OSError) as exc:
                        raise AppError("研究结果已保存，但共享结果契约尚未同步；可安全重试",
                                       409, "runtime_outcome_sync") from exc
                    events.append(mirrored_outcome)
            if len(page) < 500:
                break
            last_id = page[-1].get("id")
            if type(last_id) is not int or last_id <= after:
                raise AppError("研究领域事件分页游标无效", 409, "runtime_ledger_mismatch")
            after = last_id
        try:
            run = self.domain_store.run(run_id)
        except (RuntimeStoreError, sqlite3.DatabaseError, OSError) as exc:
            raise AppError("无法校验研究任务验收状态", 409,
                           "runtime_outcome_sync") from exc
        if run.get("status") == "accepted" and not accepted_event_seen:
            raise AppError("研究任务标记为已验收，但缺少对应的人工验收事件",
                           409, "runtime_ledger_mismatch")
        return events

    @staticmethod
    def _normalize(run_id: str, event: Mapping[str, Any]) -> dict[str, Any]:
        event_id = event.get("id")
        kind = event.get("kind")
        data = event.get("data")
        if (type(event_id) is not int or event_id < 1 or
                kind not in AOVSRuntimeOutcomeSync.EVENT_KINDS or
                not isinstance(data, Mapping)):
            raise AppError("研究领域事件身份或内容无效", 409, "runtime_ledger_mismatch")
        data = dict(data)
        source_event_id = str(event_id)
        source_identity = {
            "domain": "research", "domain_run_id": run_id,
            "source_event_id": source_event_id, "kind": kind, "data": data,
        }
        source_sha256 = digest(dumps(source_identity))
        payload = {
            "source_event_id": source_event_id,
            "source_event_sha256": source_sha256,
            "source_kind": kind,
        }
        if kind in {"report_draft", "human_accept"}:
            report_hash = data.get("report_sha256")
            verification_hash = data.get("verification_sha256")
            for name, value in (("report_sha256", report_hash),
                                ("verification_sha256", verification_hash)):
                if value is not None and (
                        not isinstance(value, str) or len(value) != 64 or
                        any(char not in "0123456789abcdef" for char in value)):
                    raise AppError(f"研究报告事件的{name}无效", 409,
                                   "runtime_ledger_mismatch")
            if kind == "human_accept" and data.get("accepted") is False:
                raise AppError("人工验收事件的接受状态冲突", 409,
                               "runtime_ledger_mismatch")
            payload.update({
                "outcome": "accepted_by_human" if kind == "human_accept" else "draft",
                "accepted": kind == "human_accept",
                "report_sha256": report_hash,
                "verification_sha256": verification_hash,
                "artifact_identity_complete": bool(report_hash and verification_hash),
                "project_revision": data.get("project_revision"),
                "accepted_at": data.get("accepted_at"),
                "note": data.get("note", ""),
            })
        elif kind == "needs_reconciliation":
            operation_id = data.get("operation_id")
            reason = data.get("reason")
            if (not isinstance(operation_id, str) or not operation_id.strip() or
                    len(operation_id) > 300 or
                    (reason is not None and reason != "runtime_ledger_mismatch")):
                raise AppError("研究核对事件身份或原因无效", 409,
                               "runtime_ledger_mismatch")
            payload.update({
                "outcome": "needs_reconciliation",
                "run_state": "needs_reconciliation",
                "operation_id": operation_id,
            })
            if reason is not None:
                payload["reason"] = reason
        else:
            operation_id = data.get("operation_id")
            stage = data.get("stage")
            outcome = data.get("human_reported_outcome")
            remaining = data.get("remaining_operations")
            aborted = data.get("aborted_call_count")
            if (not isinstance(operation_id, str) or not operation_id.strip() or
                    len(operation_id) > 300 or not isinstance(stage, str) or
                    stage not in {"main", "review"} or not isinstance(outcome, str) or
                    outcome not in {"completed", "not_executed"} or
                    type(remaining) is not int or remaining < 0 or
                    type(aborted) is not int or aborted < 0 or
                    data.get("authoritative_receipt") is not False):
                raise AppError("研究人工核对事件结构无效", 409,
                               "runtime_ledger_mismatch")
            payload.update({
                "outcome": "human_reconciled",
                "run_state": "needs_reconciliation" if remaining else "paused",
                "operation_id": operation_id,
                "stage": stage,
                "human_reported_outcome": outcome,
                "authoritative_receipt": False,
                "remaining_operations": remaining,
                "aborted_call_count": aborted,
            })
        return {
            "domain": "research", "domain_run_id": run_id,
            "source_event_id": source_event_id, "kind": kind,
            "source_sha256": source_sha256, "payload": payload,
        }

    @staticmethod
    def _normalize_domain_outcome(run_id: str, event: Mapping[str, Any],
                                  origin_sha256: str) -> dict[str, Any] | None:
        kind = event.get("kind")
        if kind not in {"report_draft", "human_accept", "needs_reconciliation",
                        "operation_reconciled"}:
            return None
        event_id = str(event["id"])
        data = event["data"]
        refs = [f"research-event:{event_id}"]
        if kind == "report_draft":
            status, authority = "needs_review", "domain_controller"
        elif kind == "human_accept":
            status, authority = "accepted", "human"
        elif kind == "needs_reconciliation":
            status, authority = "needs_reconciliation", "domain_controller"
            refs.append(f"research-operation:{data['operation_id']}")
        else:
            status = ("needs_reconciliation" if data["remaining_operations"]
                      else "not_evaluated")
            authority = "domain_controller"
            refs.append(f"research-operation:{data['operation_id']}")
        for name, prefix in (("report_sha256", "report-sha256:"),
                             ("verification_sha256", "verification-sha256:")):
            value = data.get(name)
            if value:
                refs.append(prefix + value)
        outcome = DomainOutcome(
            domain="research", task_id=run_id, status=status, authority=authority,
            evidence_refs=tuple(refs),
        ).to_dict()
        outcome_event_id = f"domain-outcome-v1:{event_id}"
        identity = {
            "domain": "research", "domain_run_id": run_id,
            "source_event_id": outcome_event_id, "source_kind": "domain_outcome",
            "origin_event_id": event_id, "origin_event_sha256": origin_sha256,
            "outcome": outcome,
        }
        source_sha256 = digest(dumps(identity))
        return {
            "domain": "research", "domain_run_id": run_id,
            "source_event_id": outcome_event_id, "kind": "domain_outcome",
            "source_sha256": source_sha256,
            "payload": {
                "source_event_id": outcome_event_id,
                "source_event_sha256": source_sha256,
                "source_kind": "domain_outcome",
                "origin_event_id": event_id,
                "origin_event_sha256": origin_sha256,
                "origin_kind": kind,
                "outcome": outcome,
            },
        }
