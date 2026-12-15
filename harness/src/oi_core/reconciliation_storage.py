"""Human resolution of tool calls whose external effects cannot be inferred."""
from __future__ import annotations

from dataclasses import dataclass
import json
import time
from typing import Any

from .storage_common import RuntimeStoreError, encode_json as _json

_AWAITING_STATES = frozenset({"running", "unknown", "unknown_result_committed"})
_UNRESOLVED_RUN_OTHER_STATES = ("'running'", "'executed'", "'unknown'", "'unknown_result_committed'")
_UNRESOLVED_SESSION_STATES = (
    "'prepared'", "'running'", "'executed'", "'unknown'", "'unknown_result_committed'"
)
_PLATFORM_RECEIPT_FIELDS = (
    "source", "record_id", "challenge_id", "question_id",
    "answer_sha256", "submitted_at", "correct",
)


@dataclass(frozen=True)
class _LoadedReconciliationState:
    """Snapshot loaded from SQLite before deciding reconciliation transitions."""

    session_status: str
    run_status: str
    run_outcome_json: str | None
    invocation_name: str
    invocation_state: str
    arguments_json: str | None
    result_json: str | None
    has_other_unresolved_run_calls: bool
    has_other_unresolved_session_calls: bool
    has_pending_approval: bool


@dataclass(frozen=True)
class ReconciliationDecision:
    """Immutable decision produced by pure reconciliation evaluation."""

    idempotent: bool
    run_status: str
    session_status: str
    result: dict[str, Any]
    audit: dict[str, Any] | None = None
    close_run: bool = False
    run_outcome: dict[str, Any] | None = None
    ui_event_payload: dict[str, Any] | None = None

    def response(self, event: dict[str, Any] | None = None) -> dict[str, Any]:
        """Build the public return payload for ``reconcile_tool_call``."""
        payload: dict[str, Any] = {
            "status": "reconciled",
            "idempotent": self.idempotent,
            "run_status": self.run_status,
            "session_status": self.session_status,
            "result": self.result,
        }
        if not self.idempotent and event is not None:
            payload["event"] = event
        return payload


_ReconciliationDecision = ReconciliationDecision


def _validate_reconciliation_identity(session_id: str, run_id: str, call_id: str) -> None:
    values = (session_id, run_id, call_id)
    if not all(isinstance(value, str) and value for value in values):
        raise RuntimeStoreError("session_id, run_id, and call_id are required")


def _validate_reconciliation_evidence(evidence: Any) -> str:
    if not isinstance(evidence, str) or not evidence.strip() or len(evidence) > 8000:
        raise RuntimeStoreError("evidence must contain 1 to 8000 characters")
    return evidence.strip()


def _validate_reconciliation_actor(actor: Any) -> str:
    if not isinstance(actor, str) or not actor.strip() or len(actor.strip()) > 128:
        raise RuntimeStoreError("actor must contain 1 to 128 characters")
    return actor.strip()


def _validate_reconciliation_options(ui_state: Any, continuation_message: Any) -> None:
    if ui_state is not None and not isinstance(ui_state, dict):
        raise RuntimeStoreError("ui_state must be an object")
    if continuation_message is not None and not isinstance(continuation_message, dict):
        raise RuntimeStoreError("continuation_message must be an object")


def _validate_platform_receipt(receipt: dict[str, Any], outcome: str) -> None:
    if outcome != "completed" or not isinstance(receipt, dict) or set(receipt) != set(_PLATFORM_RECEIPT_FIELDS):
        raise RuntimeStoreError("invalid platform receipt fields")
    if receipt.get("source") != "ctfy_submissions_api":
        raise RuntimeStoreError("unsupported platform receipt source")
    for name in _PLATFORM_RECEIPT_FIELDS[:-1]:
        value = receipt.get(name)
        if not isinstance(value, str) or not value.strip() or len(value) > 512:
            raise RuntimeStoreError(f"platform receipt {name} must be non-empty text")
    digest = receipt["answer_sha256"]
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise RuntimeStoreError("platform receipt answer_sha256 must be a SHA-256 digest")
    if type(receipt.get("correct")) is not bool:
        raise RuntimeStoreError("platform receipt correct must be a boolean")


def _validate_reconciliation_inputs(
    session_id: str,
    run_id: str,
    call_id: str,
    outcome: str,
    evidence: Any,
    confirmed: bool,
    actor: Any,
    ui_state: Any,
    continuation_message: Any,
    platform_receipt: Any,
) -> tuple[str, str]:
    _validate_reconciliation_identity(session_id, run_id, call_id)
    if not isinstance(outcome, str) or outcome not in {"completed", "not_executed"}:
        raise RuntimeStoreError("outcome must be completed or not_executed")
    if confirmed is not True:
        raise RuntimeStoreError("explicit confirmation is required")
    clean_evidence = _validate_reconciliation_evidence(evidence)
    clean_actor = _validate_reconciliation_actor(actor)
    _validate_reconciliation_options(ui_state, continuation_message)
    if platform_receipt is not None:
        _validate_platform_receipt(platform_receipt, outcome)
    return clean_evidence, clean_actor


def _load_reconciled_result(result_json: str | None) -> dict[str, Any]:
    try:
        saved = json.loads(result_json)
    except (TypeError, ValueError) as exc:
        raise RuntimeStoreError("saved reconciliation result is corrupt") from exc
    if not isinstance(saved, dict) or not (
        saved.get("human_reconciliation") or saved.get("authoritative_receipt")
    ):
        raise RuntimeStoreError("saved tool result is not a reconciliation")
    return saved


def _same_reconciliation_report(
    saved: dict[str, Any],
    outcome: str,
    evidence: str,
    actor: str,
    platform_receipt: Any,
) -> bool:
    if platform_receipt is not None:
        return saved.get("platform_receipt") == platform_receipt
    return (
        saved.get("human_reconciliation") is True
        and saved.get("human_reported_outcome") == outcome
        and saved.get("evidence") == evidence
        and saved.get("actor") == actor
    )


def _load_uncertain_call(
    arguments_json: str | None,
    result_json: str | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        arguments = json.loads(arguments_json)
        previous = json.loads(result_json) if result_json else {}
    except (TypeError, ValueError) as exc:
        raise RuntimeStoreError("tool call data is corrupt") from exc
    if not isinstance(arguments, dict) or not isinstance(previous, dict):
        raise RuntimeStoreError("tool call data is corrupt")
    return arguments, previous


def _reconciliation_output(receipt_correct: bool | None, outcome: str) -> str:
    if receipt_correct is True:
        return "✅ CORRECT — CTF platform submission history confirms this answer"
    if receipt_correct is False:
        return "❌ WRONG — CTF platform submission history confirms rejection"
    return (
        "Human reported operation completed"
        if outcome == "completed"
        else "Human reported operation was not executed"
    )


def _build_reconciliation_result(
    call_id: str,
    name: str,
    outcome: str,
    evidence: str,
    actor: str,
    previous: dict[str, Any],
    platform_receipt: Any,
    now: float,
) -> dict[str, Any]:
    receipt_correct = (
        platform_receipt.get("correct") if platform_receipt is not None else None
    )
    result = {
        "call_id": call_id,
        "name": name,
        "output": _reconciliation_output(receipt_correct, outcome),
        "status": (
            ("completed" if receipt_correct else "failed")
            if platform_receipt is not None
            else outcome
        ),
        "error": (
            "platform submission history confirms rejection"
            if receipt_correct is False
            else ""
        ),
        "side_effect_unknown": False,
        "artifact_uri": "",
        "exit_code": None,
        "human_reconciliation": platform_receipt is None,
        "human_reported_outcome": outcome if platform_receipt is None else "",
        "evidence": evidence,
        "actor": actor,
        "reconciled_at": now,
        "authoritative_receipt": platform_receipt is not None,
        "previous_uncertain_result": previous,
    }
    if platform_receipt is not None:
        result["platform_receipt"] = dict(platform_receipt)
    return result


def _build_reconciliation_audit(
    run_id: str,
    call_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    outcome: str,
    evidence: str,
    actor: str,
    platform_receipt: Any,
) -> dict[str, Any]:
    audit = {
        "kind": (
            "human_reconciliation"
            if platform_receipt is None
            else "platform_receipt_reconciliation"
        ),
        "operation_id": f"{run_id}:{call_id}",
        "run_id": run_id,
        "call_id": call_id,
        "tool_name": tool_name,
        "arguments": arguments,
        "reported_outcome": outcome,
        "evidence": evidence,
        "actor": actor,
        "authoritative_receipt": platform_receipt is not None,
        "automatic_replay": False,
        "original_batch_closed": True,
        "note": (
            "Authenticated platform history confirms the submission result; "
            "the original call was not replayed."
            if platform_receipt is not None
            else "Audit record only; a separate explicit user request is required to continue."
        ),
    }
    if platform_receipt is not None:
        audit["platform_receipt"] = dict(platform_receipt)
    return audit


def _parse_run_outcome_for_close(run_outcome_json: str | None) -> dict[str, Any]:
    try:
        run_outcome = json.loads(run_outcome_json) if run_outcome_json else {}
    except (TypeError, ValueError) as exc:
        raise RuntimeStoreError("run outcome is corrupt") from exc
    if not isinstance(run_outcome, dict):
        raise RuntimeStoreError("run outcome is corrupt")
    updated = dict(run_outcome)
    updated["human_reconciliation_complete"] = True
    return updated


def _decide_reconciliation(
    *,
    session_id: str,
    run_id: str,
    call_id: str,
    outcome: str,
    evidence: Any,
    confirmed: bool,
    actor: Any,
    session_status: str,
    run_status: str,
    run_outcome_json: str | None,
    invocation_name: str,
    invocation_state: str,
    arguments_json: str | None,
    result_json: str | None,
    has_other_unresolved_run_calls: bool = False,
    has_other_unresolved_session_calls: bool = False,
    has_pending_approval: bool = False,
    ui_state: dict[str, Any] | None = None,
    continuation_message: dict[str, Any] | None = None,
    platform_receipt: dict[str, Any] | None = None,
    now: float = 0.0,
) -> ReconciliationDecision:
    """Pure, DB-free reconciliation decision over loaded journal state."""
    clean_evidence, clean_actor = _validate_reconciliation_inputs(
        session_id,
        run_id,
        call_id,
        outcome,
        evidence,
        confirmed,
        actor,
        ui_state,
        continuation_message,
        platform_receipt,
    )
    if invocation_state == "reconciled_result_committed":
        saved = _load_reconciled_result(result_json)
        if not _same_reconciliation_report(
            saved, outcome, clean_evidence, clean_actor, platform_receipt
        ):
            raise RuntimeStoreError("tool call already has a different reconciliation")
        return ReconciliationDecision(
            idempotent=True,
            run_status=run_status,
            session_status=session_status,
            result=saved,
        )

    if (
        session_status != "needs_reconciliation"
        or run_status != "needs_reconciliation"
        or invocation_state not in _AWAITING_STATES
    ):
        raise RuntimeStoreError("tool call is not awaiting reconciliation")

    arguments, previous = _load_uncertain_call(arguments_json, result_json)
    result = _build_reconciliation_result(
        call_id,
        invocation_name,
        outcome,
        clean_evidence,
        clean_actor,
        previous,
        platform_receipt,
        now,
    )
    audit = _build_reconciliation_audit(
        run_id,
        call_id,
        invocation_name,
        arguments,
        outcome,
        clean_evidence,
        clean_actor,
        platform_receipt,
    )

    close_run = not has_other_unresolved_run_calls
    run_outcome = _parse_run_outcome_for_close(run_outcome_json) if close_run else None
    next_run_status = "reconciled" if close_run else run_status
    unresolved_session = has_other_unresolved_run_calls or has_other_unresolved_session_calls
    next_session_status = (
        "needs_reconciliation"
        if unresolved_session
        else "waiting_approval"
        if has_pending_approval
        else "idle"
    )
    ui_event_payload = {
        "kind": "reconciliation_state",
        "run_id": run_id,
        "call_id": call_id,
        "status": next_session_status,
        "automatic_replay": False,
        **(ui_state or {}),
    }
    return ReconciliationDecision(
        idempotent=False,
        run_status=next_run_status,
        session_status=next_session_status,
        result=result,
        audit=audit,
        close_run=close_run,
        run_outcome=run_outcome,
        ui_event_payload=ui_event_payload,
    )


class ReconciliationStorageMixin:
    def list_reconciliation_operations(self, session_id: str) -> list[dict[str, Any]]:
        """Return unresolved tool calls for a session blocked on reconciliation."""
        with self._lock:
            session = self._db.execute(
                "SELECT status FROM sessions WHERE id=?", (session_id,)).fetchone()
            if session is None:
                raise RuntimeStoreError(f"unknown session {session_id}")
            if session["status"] != "needs_reconciliation":
                return []
            rows = self._db.execute("""SELECT i.run_id,i.call_id,i.ordinal,i.turn_id,
                    i.name,i.arguments_json,i.state,i.result_json,i.started_at
                FROM tool_invocations i JOIN runs r ON r.id=i.run_id
                WHERE r.session_id=? AND r.status='needs_reconciliation'
                  AND i.state IN ('running','unknown','unknown_result_committed')
                ORDER BY r.started_at,i.ordinal""", (session_id,)).fetchall()
        operations = []
        try:
            for row in rows:
                arguments = json.loads(row["arguments_json"])
                result = json.loads(row["result_json"]) if row["result_json"] else {}
                if not isinstance(arguments, dict) or not isinstance(result, dict):
                    raise ValueError("operation fields are not objects")
                last_result = {
                    "status": result.get("status", "unknown"),
                    "error": str(result.get("error") or "")[:1000],
                    "output_preview": str(result.get("output") or "")[:500],
                }
                operations.append({
                    "operation_id": f"{row['run_id']}:{row['call_id']}",
                    "run_id": row["run_id"], "call_id": row["call_id"],
                    "ordinal": row["ordinal"], "turn_id": row["turn_id"],
                    "tool_name": row["name"], "arguments": arguments,
                    "state": row["state"], "started_at": row["started_at"],
                    "last_result": last_result,
                })
        except (TypeError, ValueError) as exc:
            raise RuntimeStoreError("reconciliation operation data is corrupt") from exc
        return operations

    @staticmethod
    def _repair_closed_tool_batches_tx(db, run_id: str, created: float) -> None:
        """Restore legacy chat result messages after a crash before batch commit."""
        turns = db.execute(
            "SELECT turn_id,MIN(ordinal) AS first_ordinal FROM tool_invocations "
            "WHERE run_id=? GROUP BY turn_id ORDER BY first_ordinal",
            (run_id,),
        ).fetchall()
        for turn in turns:
            rows = db.execute("""SELECT call_id,ordinal,name,state,result_json
                FROM tool_invocations WHERE run_id=? AND turn_id=? ORDER BY ordinal""",
                              (run_id, turn["turn_id"])).fetchall()
            states = {row["state"] for row in rows}
            if not states.intersection({"executed", "not_started"}):
                continue
            if states.intersection({"prepared", "running", "unknown", "unknown_result_committed"}):
                continue
            if states.intersection({"result_committed", "not_started_result_committed"}):
                raise RuntimeStoreError(
                    "tool batch has partially committed results and cannot be repaired safely")
            session = db.execute("""SELECT s.id,s.metadata_json FROM sessions s
                JOIN runs r ON r.session_id=s.id WHERE r.id=?""", (run_id,)).fetchone()
            try:
                metadata = json.loads(session["metadata_json"])
            except (TypeError, ValueError) as exc:
                raise RuntimeStoreError("session metadata is corrupt") from exc
            if not isinstance(metadata, dict) or metadata.get("runtime") != "core-v1":
                raise RuntimeStoreError(
                    "cannot reconstruct this provider's interrupted tool-result protocol")
            results = []
            try:
                for row in rows:
                    result = json.loads(row["result_json"]) if row["result_json"] else None
                    if not isinstance(result, dict):
                        raise ValueError("missing result object")
                    results.append((row, result))
            except (TypeError, ValueError) as exc:
                raise RuntimeStoreError("uncommitted tool batch result is corrupt") from exc
            content = "Tool results:\n" + "\n\n".join(
                f"{row['name']} [call_id={row['call_id']}] status={result.get('status', 'unknown')} ->\n"
                f"{result.get('output', '')}"
                for row, result in results
            ) + "\n\nNext step?"
            ordinal = db.execute(
                "SELECT COALESCE(MAX(ordinal), -1)+1 FROM messages WHERE session_id="
                "(SELECT session_id FROM runs WHERE id=?)", (run_id,),
            ).fetchone()[0]
            session_id = db.execute("SELECT session_id FROM runs WHERE id=?",
                                    (run_id,)).fetchone()[0]
            message = _json({"role": "user", "content": content})
            db.execute("INSERT INTO messages VALUES (?, ?, ?, 'recovered_tool_results', ?, ?)",
                       (session_id, ordinal, run_id, message, created))
            for row, _result in results:
                # 仅未派发（not_started）可在批次修复时持久化为已记账未派发；
                # executed 兄弟必须走带证据的对账路径，不在此处静默提升终态。
                if row["state"] == "not_started":
                    db.execute("""UPDATE tool_invocations
                        SET state='not_started_result_committed'
                        WHERE run_id=? AND call_id=?""",
                               (run_id, row["call_id"]))

    @staticmethod
    def _load_reconciliation_state(
        db: Any,
        session_id: str,
        run_id: str,
        call_id: str,
    ) -> _LoadedReconciliationState:
        session = db.execute("SELECT status FROM sessions WHERE id=?",
                             (session_id,)).fetchone()
        if session is None:
            raise RuntimeStoreError(f"unknown session {session_id}")
        run = db.execute("SELECT session_id,status,outcome_json FROM runs WHERE id=?",
                         (run_id,)).fetchone()
        if run is None or run["session_id"] != session_id:
            raise RuntimeStoreError("run does not belong to this session")
        invocation = db.execute("""SELECT ordinal,name,arguments_json,state,result_json
            FROM tool_invocations WHERE run_id=? AND call_id=?""",
                                (run_id, call_id)).fetchone()
        if invocation is None:
            raise RuntimeStoreError("tool call is not in the runtime journal")

        other_run_states = ",".join(_UNRESOLVED_RUN_OTHER_STATES)
        other_session_states = ",".join(_UNRESOLVED_SESSION_STATES)
        has_other_unresolved_run_calls = db.execute(
            f"""SELECT 1 FROM tool_invocations
            WHERE run_id=? AND call_id!=? AND state IN ({other_run_states})
            LIMIT 1""",
            (run_id, call_id),
        ).fetchone() is not None
        has_other_unresolved_session_calls = db.execute(
            f"""SELECT 1 FROM tool_invocations i
            JOIN runs r ON r.id=i.run_id
            WHERE r.session_id=? AND r.id!=? AND i.state IN ({other_session_states})
            LIMIT 1""",
            (session_id, run_id),
        ).fetchone() is not None
        has_pending_approval = db.execute(
            """SELECT 1 FROM approval_requests
            WHERE session_id=? AND status IN ('pending','approved') LIMIT 1""",
            (session_id,),
        ).fetchone() is not None

        return _LoadedReconciliationState(
            session_status=session["status"],
            run_status=run["status"],
            run_outcome_json=run["outcome_json"],
            invocation_name=invocation["name"],
            invocation_state=invocation["state"],
            arguments_json=invocation["arguments_json"],
            result_json=invocation["result_json"],
            has_other_unresolved_run_calls=has_other_unresolved_run_calls,
            has_other_unresolved_session_calls=has_other_unresolved_session_calls,
            has_pending_approval=has_pending_approval,
        )

    @staticmethod
    def _commit_reconciliation_result(db: Any, run_id: str, call_id: str,
                                      result: dict[str, Any], now: float) -> None:
        db.execute("""UPDATE tool_invocations SET state='reconciled_result_committed',
            result_json=?,completed_at=? WHERE run_id=? AND call_id=? AND state IN
            ('running','unknown','unknown_result_committed')""",
                   (_json(result), now, run_id, call_id))
        if db.execute("SELECT changes()").fetchone()[0] != 1:
            raise RuntimeStoreError("tool call changed before reconciliation was saved")

    @staticmethod
    def _close_prepared_calls(db: Any, run_id: str, now: float) -> None:
        prepared = db.execute("SELECT call_id,name FROM tool_invocations "
                              "WHERE run_id=? AND state='prepared'", (run_id,)).fetchall()
        for item in prepared:
            not_started = _json({
                "call_id": item["call_id"], "name": item["name"],
                "output": "Not started; the interrupted run did not dispatch this call",
                "status": "not_started", "error": "process stopped before tool dispatch",
                "side_effect_unknown": False, "artifact_uri": "",
                "exit_code": None,
            })
            db.execute("UPDATE tool_invocations SET state='not_started',result_json=?,"
                       "completed_at=? WHERE run_id=? AND call_id=? AND state='prepared'",
                       (not_started, now, run_id, item["call_id"]))

    @staticmethod
    def _append_reconciliation_messages(db: Any, session_id: str, run_id: str,
                                        audit: dict[str, Any],
                                        continuation_message: dict[str, Any] | None,
                                        now: float) -> None:
        ordinal = db.execute(
            "SELECT COALESCE(MAX(ordinal), -1)+1 FROM messages WHERE session_id=?",
            (session_id,)).fetchone()[0]
        message = {"role": "user", "content":
                   "Human reconciliation record (audit only; not a new task):\n" +
                   json.dumps(audit, ensure_ascii=False, sort_keys=True)}
        db.execute("INSERT INTO messages VALUES (?, ?, ?, 'human_reconciliation', ?, ?)",
                   (session_id, ordinal, run_id, _json(message), now))
        if continuation_message is not None:
            db.execute("INSERT INTO messages VALUES (?, ?, ?, 'reconciliation_result', ?, ?)",
                       (session_id, ordinal + 1, run_id,
                        _json(continuation_message), now))

    def _commit_reconciliation_decision(
        self,
        db: Any,
        session_id: str,
        run_id: str,
        call_id: str,
        decision: ReconciliationDecision,
        continuation_message: dict[str, Any] | None,
        now: float,
    ) -> dict[str, Any]:
        self._commit_reconciliation_result(db, run_id, call_id, decision.result, now)
        self._close_prepared_calls(db, run_id, now)
        self._repair_closed_tool_batches_tx(db, run_id, now)
        self._append_reconciliation_messages(
            db, session_id, run_id, decision.audit or {}, continuation_message, now)
        if decision.close_run:
            db.execute("UPDATE runs SET status='reconciled',ended_at=?,outcome_json=? WHERE id=?",
                       (now, _json(decision.run_outcome), run_id))
        db.execute("UPDATE sessions SET status=?,updated_at=? WHERE id=?",
                   (decision.session_status, now, session_id))
        return self._append_ui_event_tx(db, session_id, decision.ui_event_payload or {}, now)

    def reconcile_tool_call(self, session_id: str, run_id: str, call_id: str,
                            outcome: str, evidence: str, confirmed: bool,
                            actor: str, *, ui_state: dict[str, Any] | None = None,
                            continuation_message: dict[str, Any] | None = None,
                            platform_receipt: dict[str, Any] | None = None,
                            ) -> dict[str, Any]:
        """Record a human report atomically; this never invokes the original tool."""
        _validate_reconciliation_inputs(
            session_id, run_id, call_id, outcome, evidence, confirmed, actor,
            ui_state, continuation_message, platform_receipt)

        now = time.time()
        with self._transaction() as db:
            loaded = self._load_reconciliation_state(db, session_id, run_id, call_id)
            decision = _decide_reconciliation(
                session_id=session_id,
                run_id=run_id,
                call_id=call_id,
                outcome=outcome,
                evidence=evidence,
                confirmed=confirmed,
                actor=actor,
                session_status=loaded.session_status,
                run_status=loaded.run_status,
                run_outcome_json=loaded.run_outcome_json,
                invocation_name=loaded.invocation_name,
                invocation_state=loaded.invocation_state,
                arguments_json=loaded.arguments_json,
                result_json=loaded.result_json,
                has_other_unresolved_run_calls=loaded.has_other_unresolved_run_calls,
                has_other_unresolved_session_calls=loaded.has_other_unresolved_session_calls,
                has_pending_approval=loaded.has_pending_approval,
                ui_state=ui_state,
                continuation_message=continuation_message,
                platform_receipt=platform_receipt,
                now=now,
            )
            if decision.idempotent:
                return decision.response()
            event = self._commit_reconciliation_decision(
                db, session_id, run_id, call_id, decision,
                continuation_message, now)
            return decision.response(event)

    @staticmethod
    def _validate_platform_receipt(receipt: dict[str, Any], outcome: str) -> None:
        _validate_platform_receipt(receipt, outcome)
