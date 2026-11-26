"""Human resolution of tool calls whose external effects cannot be inferred."""
from __future__ import annotations

import json
import time
from typing import Any

from .storage_common import RuntimeStoreError, encode_json as _json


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
                if row["state"] in {"executed", "not_started"}:
                    final_state = ("result_committed" if row["state"] == "executed" else
                                   "not_started_result_committed")
                    db.execute("UPDATE tool_invocations SET state=? WHERE run_id=? AND call_id=?",
                               (final_state, run_id, row["call_id"]))

    def reconcile_tool_call(self, session_id: str, run_id: str, call_id: str,
                            outcome: str, evidence: str, confirmed: bool,
                            actor: str, *, ui_state: dict[str, Any] | None = None,
                            continuation_message: dict[str, Any] | None = None,
                            platform_receipt: dict[str, Any] | None = None,
                            ) -> dict[str, Any]:
        """Record a human report atomically; this never invokes the original tool."""
        if (not isinstance(session_id, str) or not session_id or
                not isinstance(run_id, str) or not run_id or
                not isinstance(call_id, str) or not call_id):
            raise RuntimeStoreError("session_id, run_id, and call_id are required")
        if not isinstance(outcome, str) or outcome not in {"completed", "not_executed"}:
            raise RuntimeStoreError("outcome must be completed or not_executed")
        if confirmed is not True:
            raise RuntimeStoreError("explicit confirmation is required")
        if not isinstance(evidence, str) or not evidence.strip() or len(evidence) > 8000:
            raise RuntimeStoreError("evidence must contain 1 to 8000 characters")
        evidence = evidence.strip()
        if not isinstance(actor, str) or not actor.strip() or len(actor.strip()) > 128:
            raise RuntimeStoreError("actor must contain 1 to 128 characters")
        actor = actor.strip()
        if ui_state is not None and not isinstance(ui_state, dict):
            raise RuntimeStoreError("ui_state must be an object")
        if (continuation_message is not None
                and not isinstance(continuation_message, dict)):
            raise RuntimeStoreError("continuation_message must be an object")
        if platform_receipt is not None:
            self._validate_platform_receipt(platform_receipt, outcome)

        now = time.time()
        with self._transaction() as db:
            session = db.execute("SELECT status FROM sessions WHERE id=?", (session_id,)).fetchone()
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

            if invocation["state"] == "reconciled_result_committed":
                try:
                    saved = json.loads(invocation["result_json"])
                except (TypeError, ValueError) as exc:
                    raise RuntimeStoreError("saved reconciliation result is corrupt") from exc
                if not isinstance(saved, dict) or not saved.get("human_reconciliation"):
                    if not (isinstance(saved, dict) and saved.get("authoritative_receipt")):
                        raise RuntimeStoreError("saved tool result is not a reconciliation")
                if platform_receipt is not None:
                    same_report = saved.get("platform_receipt") == platform_receipt
                else:
                    same_report = (saved.get("human_reconciliation") is True and
                                   saved.get("human_reported_outcome") == outcome and
                                   saved.get("evidence") == evidence and
                                   saved.get("actor") == actor)
                if not same_report:
                    raise RuntimeStoreError("tool call already has a different reconciliation")
                return {"status": "reconciled", "idempotent": True,
                        "run_status": run["status"],
                        "session_status": session["status"], "result": saved}

            if (session["status"] != "needs_reconciliation" or
                    run["status"] != "needs_reconciliation" or
                    invocation["state"] not in
                    {"running", "unknown", "unknown_result_committed"}):
                raise RuntimeStoreError("tool call is not awaiting reconciliation")
            try:
                arguments = json.loads(invocation["arguments_json"])
                previous = json.loads(invocation["result_json"]) if invocation["result_json"] else {}
            except (TypeError, ValueError) as exc:
                raise RuntimeStoreError("tool call data is corrupt") from exc
            if not isinstance(arguments, dict) or not isinstance(previous, dict):
                raise RuntimeStoreError("tool call data is corrupt")

            receipt_correct = (platform_receipt.get("correct")
                               if platform_receipt is not None else None)
            result = {
                "call_id": call_id, "name": invocation["name"],
                "output": ("✅ CORRECT — CTF platform submission history confirms this answer"
                           if receipt_correct is True else
                           "❌ WRONG — CTF platform submission history confirms rejection"
                           if receipt_correct is False else
                           "Human reported operation completed" if outcome == "completed"
                           else "Human reported operation was not executed"),
                "status": (("completed" if receipt_correct else "failed")
                           if platform_receipt is not None else outcome),
                "error": ("platform submission history confirms rejection"
                          if receipt_correct is False else ""),
                "side_effect_unknown": False, "artifact_uri": "",
                "exit_code": None,
                "human_reconciliation": platform_receipt is None,
                "human_reported_outcome": outcome if platform_receipt is None else "",
                "evidence": evidence, "actor": actor, "reconciled_at": now,
                "authoritative_receipt": platform_receipt is not None,
                "previous_uncertain_result": previous,
            }
            if platform_receipt is not None:
                result["platform_receipt"] = dict(platform_receipt)
            audit = {
                "kind": ("human_reconciliation" if platform_receipt is None
                         else "platform_receipt_reconciliation"),
                "operation_id": f"{run_id}:{call_id}",
                "run_id": run_id, "call_id": call_id,
                "tool_name": invocation["name"], "arguments": arguments,
                "reported_outcome": outcome, "evidence": evidence, "actor": actor,
                "authoritative_receipt": platform_receipt is not None,
                "automatic_replay": False,
                "original_batch_closed": True,
                "note": ("Authenticated platform history confirms the submission result; "
                         "the original call was not replayed."
                         if platform_receipt is not None else
                         "Audit record only; a separate explicit user request is required to continue."),
            }
            if platform_receipt is not None:
                audit["platform_receipt"] = dict(platform_receipt)
            db.execute("""UPDATE tool_invocations SET state='reconciled_result_committed',
                result_json=?,completed_at=? WHERE run_id=? AND call_id=? AND state IN
                ('running','unknown','unknown_result_committed')""",
                       (_json(result), now, run_id, call_id))
            if db.execute("SELECT changes()").fetchone()[0] != 1:
                raise RuntimeStoreError("tool call changed before reconciliation was saved")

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

            self._repair_closed_tool_batches_tx(db, run_id, now)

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

            unresolved_run = db.execute("""SELECT 1 FROM tool_invocations
                WHERE run_id=? AND state IN ('prepared','running','executed','not_started',
                    'unknown','unknown_result_committed')
                LIMIT 1""", (run_id,)).fetchone() is not None
            if not unresolved_run:
                try:
                    run_outcome = json.loads(run["outcome_json"]) if run["outcome_json"] else {}
                except (TypeError, ValueError) as exc:
                    raise RuntimeStoreError("run outcome is corrupt") from exc
                if not isinstance(run_outcome, dict):
                    raise RuntimeStoreError("run outcome is corrupt")
                run_outcome["human_reconciliation_complete"] = True
                db.execute("UPDATE runs SET status='reconciled',ended_at=?,outcome_json=? WHERE id=?",
                           (now, _json(run_outcome), run_id))

            unresolved_session = db.execute("""SELECT 1 FROM tool_invocations i
                JOIN runs r ON r.id=i.run_id WHERE r.session_id=? AND i.state IN
                ('prepared','running','executed','not_started','unknown',
                 'unknown_result_committed') LIMIT 1""",
                                           (session_id,)).fetchone() is not None
            pending_approval = db.execute("""SELECT 1 FROM approval_requests
                WHERE session_id=? AND status IN ('pending','approved') LIMIT 1""",
                                          (session_id,)).fetchone() is not None
            session_status = ("needs_reconciliation" if unresolved_session else
                              "waiting_approval" if pending_approval else "idle")
            db.execute("UPDATE sessions SET status=?,updated_at=? WHERE id=?",
                       (session_status, now, session_id))
            event = self._append_ui_event_tx(db, session_id, {
                "kind": "reconciliation_state", "run_id": run_id,
                "call_id": call_id, "status": session_status,
                "automatic_replay": False,
                **(ui_state or {}),
            }, now)
            return {"status": "reconciled", "idempotent": False,
                    "run_status": "reconciled" if not unresolved_run else run["status"],
                    "session_status": session_status, "result": result,
                    "event": event}

    @staticmethod
    def _validate_platform_receipt(receipt: dict[str, Any], outcome: str) -> None:
        fields = ("source", "record_id", "challenge_id", "question_id",
                  "answer_sha256", "submitted_at", "correct")
        if outcome != "completed" or set(receipt) != set(fields):
            raise RuntimeStoreError("invalid platform receipt fields")
        if receipt.get("source") != "ctfy_submissions_api":
            raise RuntimeStoreError("unsupported platform receipt source")
        for name in fields[:-1]:
            value = receipt.get(name)
            if not isinstance(value, str) or not value.strip() or len(value) > 512:
                raise RuntimeStoreError(f"platform receipt {name} must be non-empty text")
        digest = receipt["answer_sha256"]
        if (len(digest) != 64
                or any(char not in "0123456789abcdef" for char in digest)):
            raise RuntimeStoreError("platform receipt answer_sha256 must be a SHA-256 digest")
        if type(receipt.get("correct")) is not bool:
            raise RuntimeStoreError("platform receipt correct must be a boolean")
