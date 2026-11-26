"""Interrupted-run recovery for a session store."""
from __future__ import annotations

import json
import time
from typing import Any

from ..storage_common import RuntimeStoreError, encode_json as _json


class RecoveryMixin:
    def recover_interrupted(self, session_id: str | None = None) -> list[dict[str, Any]]:
        """Classify stale runs only after acquiring their cross-process session lease."""
        if session_id is not None and (not isinstance(session_id, str) or not session_id):
            raise ValueError("session_id must be non-empty text")
        with self._lock:
            if session_id is not None and self._db.execute(
                    "SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone() is None:
                raise RuntimeStoreError(f"unknown session {session_id}")
            if session_id is None:
                rows = self._db.execute(
                    "SELECT id,session_id FROM runs WHERE status='running' ORDER BY started_at"
                ).fetchall()
            else:
                rows = self._db.execute(
                    "SELECT id,session_id FROM runs WHERE status='running' AND session_id=?",
                    (session_id,),
                ).fetchall()

        recovered: list[dict[str, Any]] = []
        for row in rows:
            run_id, owner_session = row["id"], row["session_id"]
            if not self._leases.try_acquire(owner_session):
                continue
            try:
                now = time.time()
                with self._transaction() as db:
                    current = db.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()
                    if current is None or current["status"] != "running":
                        continue
                    running_calls = db.execute(
                        "SELECT call_id,name FROM tool_invocations WHERE run_id=? AND state='running'",
                        (run_id,),
                    ).fetchall()
                    for call in running_calls:
                        payload = _json({
                            "call_id": call["call_id"], "name": call["name"], "output": "",
                            "status": "unknown", "error": "process stopped during tool execution",
                            "side_effect_unknown": True, "artifact_uri": "",
                            "exit_code": None,
                        })
                        db.execute("""UPDATE tool_invocations SET state='unknown', result_json=?,
                            completed_at=COALESCE(completed_at, ?)
                            WHERE run_id=? AND call_id=? AND state='running'""",
                                   (payload, now, run_id, call["call_id"]))
                    prepared_calls = db.execute(
                        "SELECT call_id,name FROM tool_invocations WHERE run_id=? AND state='prepared'",
                        (run_id,),
                    ).fetchall()
                    for call in prepared_calls:
                        payload = _json({
                            "call_id": call["call_id"], "name": call["name"], "output": "",
                            "status": "not_started", "error": "process stopped before tool dispatch",
                            "side_effect_unknown": False, "artifact_uri": "",
                            "exit_code": None,
                        })
                        db.execute("""UPDATE tool_invocations SET state='not_started', result_json=?,
                            completed_at=COALESCE(completed_at, ?)
                            WHERE run_id=? AND call_id=? AND state='prepared'""",
                                   (payload, now, run_id, call["call_id"]))
                    # executed 但结果批尚未提交：崩溃点在 finish_tool_call 之后、
                    # commit_tool_results 之前，副作用是否落账无法确认，改判为
                    # unknown_result_committed，落入既有对账通道；原状态在载荷留痕。
                    executed_calls = db.execute(
                        "SELECT call_id,name,result_json FROM tool_invocations "
                        "WHERE run_id=? AND state='executed'",
                        (run_id,),
                    ).fetchall()
                    reclassified: list[dict[str, Any]] = []
                    for call in executed_calls:
                        prior: dict[str, Any] = {}
                        if call["result_json"]:
                            try:
                                parsed = json.loads(call["result_json"])
                                if isinstance(parsed, dict):
                                    prior = parsed
                            except (TypeError, ValueError):
                                prior = {}
                        reason = "process stopped before result batch committed; side effect unknown"
                        prior_error = prior.get("error")
                        prior_error = prior_error if isinstance(prior_error, str) else ""
                        prior_status = prior.get("status")
                        prior_status = prior_status if isinstance(prior_status, str) else ""
                        prior_side_effect = prior.get("side_effect_unknown")
                        prior_side_effect = bool(prior_side_effect)
                        # output/artifact_uri/exit_code/side_effect_unknown 为改判前
                        # 历史值，原样保留；original_error/original_status 独立留痕，
                        # 与改判 reason 互不覆盖。
                        payload = _json({
                            "call_id": call["call_id"], "name": call["name"],
                            "output": prior.get("output", ""),
                            "status": "unknown", "error": prior_error,
                            "side_effect_unknown": prior_side_effect,
                            "artifact_uri": prior.get("artifact_uri", ""),
                            "exit_code": prior.get("exit_code"),
                            "original_state": "executed",
                            "original_status": prior_status,
                            "original_error": prior_error,
                            "reclassified_reason": reason,
                        })
                        db.execute("""UPDATE tool_invocations
                            SET state='unknown_result_committed', result_json=?,
                            completed_at=COALESCE(completed_at, ?)
                            WHERE run_id=? AND call_id=? AND state='executed'""",
                                   (payload, now, run_id, call["call_id"]))
                        reclassified.append({
                            "call_id": call["call_id"], "name": call["name"],
                            "original_state": "executed",
                            "new_state": "unknown_result_committed",
                            "reason": reason,
                        })
                    db.execute("""UPDATE approval_requests AS a
                        SET status='pending',approved_by=NULL,resumed_run_id=?,updated_at=?
                        WHERE resumed_run_id=? AND status='approved' AND NOT EXISTS (
                            SELECT 1 FROM tool_invocations i WHERE i.run_id=?
                            AND i.call_id=a.call_id AND i.state IN
                                ('running','executed','unknown','unknown_result_committed'))""",
                               (run_id, now, run_id, run_id))
                    db.execute("""UPDATE approval_requests SET status='consumed',updated_at=?
                        WHERE resumed_run_id=? AND status='approved'
                        AND call_id IN (SELECT call_id FROM tool_invocations
                            WHERE run_id=? AND state='unknown')""",
                               (now, run_id, run_id))
                    has_unknown = db.execute(
                        "SELECT 1 FROM tool_invocations WHERE run_id=? "
                        "AND state IN ('running','unknown','unknown_result_committed') LIMIT 1",
                        (run_id,),
                    ).fetchone() is not None
                    pending_approval = db.execute("""SELECT 1 FROM approval_requests
                        WHERE session_id=? AND status='pending' LIMIT 1""",
                                                  (owner_session,)).fetchone() is not None
                    state = ("needs_reconciliation" if has_unknown else
                             "waiting_approval" if pending_approval else "interrupted")
                    outcome = _json({
                        "recovered": True,
                        "reason": "session owner lease was available",
                        "uncertain_calls": [call["call_id"] for call in running_calls]
                        + [item["call_id"] for item in reclassified],
                    })
                    db.execute("UPDATE runs SET status=?, ended_at=?, outcome_json=? WHERE id=?",
                               (state, now, outcome, run_id))
                    db.execute("UPDATE sessions SET status=?, updated_at=? WHERE id=?",
                               (state, now, owner_session))
                    if reclassified:
                        self._append_event_tx(
                            db, owner_session, run_id, "", "needs_reconciliation",
                            {"run_id": run_id,
                             "calls": [item["call_id"] for item in reclassified],
                             "reclassified": reclassified,
                             "reason": "interrupted before result batch committed"},
                            now)
                    recovered.append({"run_id": run_id, "session_id": owner_session,
                                      "status": state})
            finally:
                self._leases.release(owner_session)
        return recovered

