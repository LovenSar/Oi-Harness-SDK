"""Message and tool-call ledger for one runtime store."""
from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any, Iterable, Mapping
from uuid import uuid4

if TYPE_CHECKING:
    import sqlite3

from ..storage_common import RuntimeStoreError, encode_json as _json


def _basename(path: str) -> str:
    if not isinstance(path, str) or not path:
        return ""
    return path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def _invocation_state(result: Any) -> str:
    if result.side_effect_unknown:
        return "unknown"
    if result.status in {"approval_required", "blocked", "rejected", "not_started"}:
        return "not_started"
    if result.status == "cancelled" and result.error == "not started":
        return "not_started"
    return "executed"




class MessageLedgerMixin:
    def list_sessions(self, limit: int = 200) -> list[dict[str, Any]]:
        """List sessions for the read-only session browser, newest first."""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("session limit must be from 1 to 1000")
        with self._lock:
            rows = self._db.execute(
                "SELECT s.id, s.status, s.created_at, s.updated_at, s.metadata_json, "
                "(SELECT COUNT(*) FROM messages m WHERE m.session_id=s.id) AS message_count, "
                "(SELECT COUNT(*) FROM runs r WHERE r.session_id=s.id) AS run_count, "
                "(SELECT i.text FROM session_inputs i WHERE i.session_id=s.id "
                " ORDER BY i.ordinal DESC LIMIT 1) AS last_input "
                "FROM sessions s ORDER BY s.updated_at DESC LIMIT ?", (limit,)).fetchall()
        sessions = []
        for row in rows:
            try:
                metadata = json.loads(row["metadata_json"] or "{}")
            except (TypeError, ValueError) as exc:
                raise RuntimeStoreError(
                    f"session {row['id']} has corrupt metadata") from exc
            workspace = metadata.get("workspace", "") if isinstance(metadata, dict) else ""
            sessions.append({
                "session_id": row["id"], "status": row["status"],
                "created_at": row["created_at"], "updated_at": row["updated_at"],
                "workspace": workspace,
                "workspace_name": _basename(workspace),
                "message_count": row["message_count"], "run_count": row["run_count"],
                "last_input": (row["last_input"] or "")[:120],
            })
        return sessions

    def get_tool_invocation(self, run_id: str, call_id: str) -> dict[str, Any] | None:
        """Return one tool invocation with its arguments and result."""
        with self._lock:
            row = self._db.execute(
                "SELECT call_id,ordinal,turn_id,name,arguments_json,arguments_parse_status,"
                "state,result_json,"
                "started_at,completed_at FROM tool_invocations "
                "WHERE run_id=? AND call_id=?", (run_id, call_id)).fetchone()
        if row is None:
            return None
        try:
            return {"call_id": row["call_id"], "ordinal": row["ordinal"],
                    "turn_id": row["turn_id"], "name": row["name"],
                    "arguments": json.loads(row["arguments_json"]),
                    "arguments_parse_status": row["arguments_parse_status"],
                    "state": row["state"],
                    "result": json.loads(row["result_json"]) if row["result_json"] else None,
                    "started_at": row["started_at"], "completed_at": row["completed_at"]}
        except (TypeError, ValueError) as exc:
            raise RuntimeStoreError(f"tool invocation {call_id} is corrupt") from exc

    def load_messages(self, session_id: str, *, after: int | None = None,
                       limit: int | None = None, last: int | None = None
                       ) -> list[dict[str, Any]]:
        """Load durable messages ordered by ordinal, optionally paged by ordinal.

        输入 session 标识；``after`` 只返回 ordinal 大于该值的行，``limit`` 限制条数；
        两者默认 None 等同全量装载。``last`` 取尾部 N 条（仍按 ordinal 升序返回），
        用于只读视图投影最近的消息而不必全量装载；它与 ``limit`` 互斥。
        前置：session 存在。易误解点：分页按 DB ordinal
        而非请求下标；``after`` 是排他下界。返回消息 dict 列表，按 ordinal 升序。
        """
        if after is not None and (type(after) is not int or after < 0):
            raise ValueError("after must be a non-negative integer")
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ValueError("limit must be a positive integer")
        if last is not None:
            if type(last) is not int or last < 1:
                raise ValueError("last must be a positive integer")
            if limit is not None:
                raise ValueError("pass either limit or last, not both")
        clauses = ["session_id=?"]
        params: list[Any] = [session_id]
        if after is not None:
            clauses.append("ordinal > ?")
            params.append(after)
        order = "DESC" if last is not None else "ASC"
        sql = ("SELECT message_json FROM messages WHERE "
               + " AND ".join(clauses) + f" ORDER BY ordinal {order}")
        if last is not None:
            sql += " LIMIT ?"
            params.append(last)
        elif limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self._lock:
            rows = self._db.execute(sql, params).fetchall()
        if last is not None:
            rows = list(reversed(rows))
        try:
            return [json.loads(row[0]) for row in rows]
        except (TypeError, ValueError) as exc:
            raise RuntimeStoreError(f"session {session_id} has corrupt message data") from exc

    def message_ordinal_at(self, session_id: str, index: int) -> int | None:
        """Return the DB ordinal at request-list position ``index``, or None if out of range.

        职责：把请求副本的 enumerate 下标翻译成 messages 表真实 ordinal。输入 session
        标识、0 基列表下标；返回 ordinal 或 None。前置：session 存在。易误解点：请求
        视图与落盘行在存在未落盘注入消息时会错位，必须以 DB ``ORDER BY ordinal OFFSET``
        为准，不能按下标假设对齐；下标超出已落盘条数时返回 None，由调用方夹取留痕。
        """
        if type(index) is not int or index < 0:
            raise ValueError("message index must be a non-negative integer")
        with self._lock:
            row = self._db.execute(
                "SELECT ordinal FROM messages WHERE session_id=? "
                "ORDER BY ordinal LIMIT 1 OFFSET ?", (session_id, index)).fetchone()
        return row["ordinal"] if row is not None else None

    def message_max_ordinal(self, session_id: str) -> int:
        """Return the largest durable ordinal for the session, or -1 when empty."""
        with self._lock:
            return self._db.execute(
                "SELECT COALESCE(MAX(ordinal), -1) FROM messages WHERE session_id=?",
                (session_id,)).fetchone()[0]

    def load_messages_for_resume(self, session_id: str) -> list[dict[str, Any]]:
        """Restart load: latest summary message plus everything after its folded range.

        职责：重启时装载历史。输入 session 标识；返回消息 dict 列表，按 ordinal 升序。
        前置：session 存在。易误解点：messages/DB 是权威，摘要只裁剪被折叠区间；没有
        source='summary' 消息时等同全量 load_messages。摘要 ``_summary_scope.end``
        大于实际最大 ordinal 时夹取到最大值，并在该摘要消息上标
        ``_summary_scope.clamped=True`` 留痕。原文仍可经 load_messages 全量审计读取，
        本方法不删除任何行。
        """
        with self._lock:
            summary = self._db.execute(
                "SELECT ordinal, message_json FROM messages "
                "WHERE session_id=? AND source='summary' ORDER BY ordinal DESC LIMIT 1",
                (session_id,)).fetchone()
            if summary is None:
                return self.load_messages(session_id)
            try:
                summary_msg = json.loads(summary["message_json"])
            except (TypeError, ValueError) as exc:
                raise RuntimeStoreError("session has corrupt summary message") from exc
            scope = summary_msg.get("_summary_scope") if isinstance(summary_msg, dict) else None
            end = scope.get("end") if isinstance(scope, Mapping) else None
            actual_max = self._db.execute(
                "SELECT COALESCE(MAX(ordinal), -1) FROM messages WHERE session_id=?",
                (session_id,)).fetchone()[0]
            if type(end) is not int or end < -1:
                end = actual_max
            clamped = end > actual_max
            if clamped:
                end = actual_max
            rows = self._db.execute(
                "SELECT ordinal, message_json FROM messages WHERE session_id=? "
                "AND (ordinal=? OR ordinal>?) ORDER BY ordinal",
                (session_id, summary["ordinal"], end)).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            try:
                item = json.loads(row["message_json"])
            except (TypeError, ValueError) as exc:
                raise RuntimeStoreError(f"session {session_id} has corrupt message data") from exc
            if row["ordinal"] == summary["ordinal"] and clamped:
                if isinstance(item, dict) and isinstance(item.get("_summary_scope"), dict):
                    item["_summary_scope"]["clamped"] = True
            result.append(item)
        return result

    def list_pending_invocations(self, session_id: str,
                                  states: Iterable[str],
                                  task_id: str | None = None) -> list[dict[str, Any]]:
        """Return invocations in the given states for the session, joined through runs.

        职责：按状态直接 SQL 过滤待定调用，替代「所有 run × 所有调用」全遍历。输入
        session 标识、状态字符串集合；返回与 ``list_tool_invocations`` 同构的 dict
        列表。前置：session 存在。易误解点：状态集合由调用方按对账口径传入；本方法
        不做结果哈希校验，只按状态筛行，结果集必须与全遍历等价。
        """
        state_list = list(dict.fromkeys(states))
        if not state_list:
            return []
        if task_id is not None and not isinstance(task_id, str):
            raise RuntimeStoreError("task_id must be text or None")
        placeholders = ",".join("?" for _ in state_list)
        # 空 task_id 是旧版 begin_run 的兼容记录。新运行都绑定任务，只有兼容记录
        # 才允许回落到 session 级语义。
        task_clause = " AND (r.task_id=? OR r.task_id='' OR r.task_id IS NULL)" if task_id is not None else ""
        params: list[Any] = [session_id]
        if task_id is not None:
            params.append(task_id)
        params.extend(state_list)
        with self._lock:
            rows = self._db.execute(
                f"""SELECT i.run_id, i.call_id, i.ordinal, i.turn_id, i.name,
                            i.arguments_json, i.arguments_parse_status, i.state, i.result_json
                    FROM tool_invocations i
                    JOIN runs r ON r.id=i.run_id
                    WHERE r.session_id=?{task_clause} AND i.state IN ({placeholders})
                    ORDER BY i.ordinal, i.call_id""",
                params).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            try:
                result.append({
                    "run_id": row["run_id"], "call_id": row["call_id"],
                    "ordinal": row["ordinal"], "turn_id": row["turn_id"],
                    "name": row["name"],
                    "arguments": json.loads(row["arguments_json"]),
                    "arguments_parse_status": row["arguments_parse_status"],
                    "state": row["state"],
                    "result": json.loads(row["result_json"]) if row["result_json"] else None,
                })
            except (TypeError, ValueError) as exc:
                raise RuntimeStoreError(f"run {row['run_id']} has corrupt tool invocation data") from exc
        return result

    def append_messages(self, session_id: str, messages: Iterable[Mapping[str, Any]], *,
                        run_id: str | None = None, source: str = "runtime") -> None:
        encoded = [_json(dict(message)) for message in messages]
        if not encoded:
            return
        now = time.time()
        with self._transaction() as db:
            session = db.execute("SELECT status FROM sessions WHERE id=?", (session_id,)).fetchone()
            if session is None:
                raise RuntimeStoreError(f"unknown session {session_id}")
            if run_id is None and session["status"] != "idle":
                raise RuntimeStoreError("cannot append messages while session is not idle")
            if run_id is not None:
                self._require_running_run(db, session_id, run_id)
            ordinal = db.execute("SELECT COALESCE(MAX(ordinal), -1)+1 FROM messages WHERE session_id=?",
                                 (session_id,)).fetchone()[0]
            db.executemany("INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?)",
                           [(session_id, ordinal + offset, run_id, source, message, now)
                            for offset, message in enumerate(encoded)])
            db.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now, session_id))

    def begin_run(self, session_id: str, run_id: str,
                  initial_messages: Iterable[Mapping[str, Any]] = (), *,
                  input_id: str | None = None,
                  task_id: str = "") -> None:
        now = time.time()
        messages = [dict(message) for message in initial_messages]
        encoded_messages = [_json(message) for message in messages]
        if not isinstance(task_id, str):
            raise RuntimeStoreError("run task id must be text")
        if not self._leases.try_acquire(session_id):
            raise RuntimeStoreError("session already has an active process owner")
        try:
            with self._transaction() as db:
                row = db.execute("SELECT status FROM sessions WHERE id=?", (session_id,)).fetchone()
                if row is None:
                    raise RuntimeStoreError(f"unknown session {session_id}")
                if row[0] != "idle":
                    raise RuntimeStoreError(f"session is not ready to run (status={row[0]})")
                if input_id is not None:
                    pending = db.execute("""SELECT kind,text,status FROM session_inputs
                        WHERE input_id=? AND session_id=?""", (input_id, session_id)).fetchone()
                    if (pending is None or pending["status"] != "pending" or
                            pending["kind"] not in {"active", "queue"} or
                            not any(message.get("role") == "user" and
                                    message.get("content") == pending["text"]
                                    for message in messages)):
                        raise RuntimeStoreError("active input is missing or does not match the run")
                if task_id:
                    task = db.execute(
                        "SELECT session_id FROM tasks WHERE id=?", (task_id,)).fetchone()
                    if task is None or task["session_id"] != session_id:
                        raise RuntimeStoreError(
                            "run task does not exist or belongs to another session")
                db.execute("""INSERT INTO runs
                    (id, session_id, task_id, status, started_at, ended_at, outcome_json)
                    VALUES(?, ?, ?, 'running', ?, NULL, NULL)""",
                           (run_id, session_id, task_id, now))
                db.execute("UPDATE sessions SET status='running', updated_at=? WHERE id=?",
                           (now, session_id))
                ordinal = db.execute(
                    "SELECT COALESCE(MAX(ordinal), -1)+1 FROM messages WHERE session_id=?",
                    (session_id,)).fetchone()[0]
                db.executemany("INSERT INTO messages VALUES (?, ?, ?, 'user', ?, ?)",
                               [(session_id, ordinal + i, run_id, value, now)
                                for i, value in enumerate(encoded_messages)])
                if input_id is not None:
                    consumed = db.execute("UPDATE session_inputs SET status='consumed',run_id=?, "
                                          "updated_at=? WHERE input_id=? AND status='pending'",
                                          (run_id, now, input_id))
                    if consumed.rowcount != 1:
                        raise RuntimeStoreError("active request changed while its run was starting")
                self._append_event_tx(
                    db, session_id, run_id, "", "run_started",
                    {"session_id": session_id, "run_id": run_id, "task_id": task_id,
                     "turn": 0}, now)
        except Exception:
            self._leases.release(session_id)
            raise

    def commit_model_response(self, session_id: str, run_id: str, turn_id: str,
                              response: Any) -> None:
        encoded_messages = [_json(dict(item)) for item in response.history_items]
        calls = response.tool_calls
        now = time.time()
        with self._transaction() as db:
            self._require_running_run(db, session_id, run_id)
            ordinal = db.execute("SELECT COALESCE(MAX(ordinal), -1)+1 FROM messages WHERE session_id=?",
                                 (session_id,)).fetchone()[0]
            db.executemany("INSERT INTO messages VALUES (?, ?, ?, 'model', ?, ?)",
                           [(session_id, ordinal + i, run_id, value, now)
                            for i, value in enumerate(encoded_messages)])
            call_ordinal = db.execute(
                "SELECT COALESCE(MAX(ordinal), -1)+1 FROM tool_invocations WHERE run_id=?",
                (run_id,)).fetchone()[0]
            db.executemany("""INSERT INTO tool_invocations
                (run_id, call_id, ordinal, turn_id, name, arguments_json,
                 arguments_parse_status, domain, domain_operation_id, state)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'prepared')""",
                           [(run_id, call.id, call_ordinal + index, turn_id, call.name,
                              _json(dict(call.arguments)),
                              "error" if call.argument_error else "success",
                              call.domain,
                             call.domain_operation_id) for index, call in enumerate(calls)])
            db.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now, session_id))

    def domain_operation_bindings(self, run_id: str) -> list[dict[str, Any]]:
        """List durable links from shared calls to the domain ledger that owns effects."""
        with self._lock:
            run = self._db.execute("SELECT session_id FROM runs WHERE id=?", (run_id,)).fetchone()
            if run is None:
                raise RuntimeStoreError(f"unknown run {run_id}")
            rows = self._db.execute("""SELECT call_id,name,domain,domain_operation_id,state
                FROM tool_invocations WHERE run_id=? AND domain<>''
                ORDER BY ordinal,call_id""", (run_id,)).fetchall()
        return [{"session_id": run["session_id"], "run_id": run_id,
                 "call_id": row["call_id"], "name": row["name"],
                 "domain": row["domain"],
                 "operation_id": row["domain_operation_id"], "state": row["state"]}
                for row in rows]

    def start_tool_calls(self, run_id: str, calls: Iterable[Any]) -> None:
        now = time.time()
        with self._transaction() as db:
            for call in calls:
                cursor = db.execute("""UPDATE tool_invocations SET state='running', started_at=?
                    WHERE run_id=? AND call_id=? AND state='prepared'""",
                                    (now, run_id, call.id))
                if cursor.rowcount != 1:
                    raise RuntimeStoreError(f"tool call {call.id} was not prepared exactly once")

    def finish_tool_call(self, run_id: str, result: Any) -> None:
        now = time.time()
        state = _invocation_state(result)
        payload = _json(result.to_payload())
        with self._transaction() as db:
            cursor = db.execute("""UPDATE tool_invocations SET state=?, result_json=?,
                completed_at=? WHERE run_id=? AND call_id=? AND state IN ('prepared','running')""",
                                (state, payload, now, run_id, result.call_id))
            if cursor.rowcount != 1:
                raise RuntimeStoreError(f"tool result {result.call_id} has no pending invocation")
            if state in {"executed", "unknown"}:
                approval_status = "consumed"
                resumed_run_id = run_id
            elif result.status == "cancelled" and result.error == "not started":
                approval_status = "pending"
                approved_by = None
                resumed_run_id = run_id
            elif result.status == "not_started":
                approval_status = "pending"
                approved_by = None
                resumed_run_id = run_id
            else:
                approval_status = "invalidated"
                resumed_run_id = run_id
            db.execute("""UPDATE approval_requests SET status=?,
                approved_by=CASE WHEN ?='pending' THEN NULL ELSE approved_by END,
                resumed_run_id=?,
                updated_at=? WHERE resumed_run_id=? AND call_id=? AND status='approved'""",
                       (approval_status, approval_status, resumed_run_id, now, run_id,
                        result.call_id))

    def commit_tool_results(self, session_id: str, run_id: str, results: Iterable[Any],
                            messages: Iterable[Mapping[str, Any]]) -> None:
        results = list(results)
        encoded_messages = [_json(dict(message)) for message in messages]
        now = time.time()
        with self._transaction() as db:
            self._require_running_run(db, session_id, run_id)
            for result in results:
                prior_state = _invocation_state(result)
                final_state = {
                    "unknown": "unknown_result_committed",
                    "not_started": "not_started_result_committed",
                    "executed": "result_committed",
                }[prior_state]
                cursor = db.execute("""UPDATE tool_invocations SET state=?
                    WHERE run_id=? AND call_id=? AND state=?""",
                                    (final_state, run_id, result.call_id, prior_state))
                if cursor.rowcount != 1:
                    raise RuntimeStoreError(
                        f"tool result {result.call_id} is not durably recorded")
            ordinal = db.execute("SELECT COALESCE(MAX(ordinal), -1)+1 FROM messages WHERE session_id=?",
                                 (session_id,)).fetchone()[0]
            db.executemany("INSERT INTO messages VALUES (?, ?, ?, 'tool_result', ?, ?)",
                           [(session_id, ordinal + i, run_id, value, now)
                            for i, value in enumerate(encoded_messages)])

    def finish_run(self, session_id: str, run_id: str, status: str,
                   outcome: Mapping[str, Any]) -> None:
        now = time.time()
        with self._transaction() as db:
            self._require_running_run(db, session_id, run_id)
            db.execute("""UPDATE approval_requests SET status='pending',approved_by=NULL,
                resumed_run_id=?,updated_at=? WHERE resumed_run_id=? AND status='approved'
                AND NOT EXISTS (SELECT 1 FROM tool_invocations i
                    WHERE i.run_id=? AND i.call_id=approval_requests.call_id
                    AND i.state IN ('running','executed','unknown','unknown_result_committed'))""",
                       (run_id, now, run_id, run_id))
            unresolved = db.execute("""SELECT 1 FROM tool_invocations
                WHERE run_id=? AND state IN ('running','unknown','unknown_result_committed') LIMIT 1""",
                                    (run_id,)).fetchone()
            pending = db.execute("""SELECT 1 FROM tool_invocations
                WHERE run_id=? AND state IN ('prepared','executed') LIMIT 1""",
                                 (run_id,)).fetchone()
            retryable_approval = db.execute("""SELECT 1 FROM approval_requests a
                JOIN tool_invocations i ON i.run_id=a.resumed_run_id AND i.call_id=a.call_id
                WHERE a.session_id=? AND a.status='pending' AND i.run_id=?
                  AND i.state='prepared' LIMIT 1""",
                                           (session_id, run_id)).fetchone()
            final_status = ("needs_reconciliation" if unresolved else
                            "waiting_approval" if pending and retryable_approval else
                            "interrupted" if pending else status)
            db.execute("UPDATE runs SET status=?, ended_at=?, outcome_json=? WHERE id=?",
                       (final_status, now, _json(dict(outcome)), run_id))
            pending_approval = db.execute("""SELECT 1 FROM approval_requests
                WHERE session_id=? AND status IN ('pending','approved') LIMIT 1""",
                                          (session_id,)).fetchone() is not None
            session_status = ("waiting_approval" if pending_approval and
                              final_status not in {"needs_reconciliation", "interrupted"}
                              else final_status if final_status in
                              {"needs_reconciliation", "interrupted", "waiting_approval"}
                              else "idle")
            db.execute("UPDATE sessions SET status=?, updated_at=? WHERE id=?",
                       (session_status, now, session_id))
            self._append_event_tx(
                db, session_id, run_id, "", "run_finished",
                {"session_id": session_id, "run_id": run_id, "status": final_status,
                 "outcome": dict(outcome)}, now)
        self._leases.release(session_id)

    def list_runs(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            if self._db.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone() is None:
                raise RuntimeStoreError(f"unknown session {session_id}")
            rows = self._db.execute(
                "SELECT id,status,started_at,ended_at,outcome_json FROM runs "
                "WHERE session_id=? ORDER BY started_at,id", (session_id,)
            ).fetchall()
        try:
            return [{"run_id": row["id"], "status": row["status"],
                     "started_at": row["started_at"], "ended_at": row["ended_at"],
                     "outcome": json.loads(row["outcome_json"])
                     if row["outcome_json"] else None}
                    for row in rows]
        except (TypeError, ValueError) as exc:
            raise RuntimeStoreError(f"session {session_id} has corrupt run data") from exc

    def list_tool_invocations(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM tool_invocations WHERE run_id=? ORDER BY ordinal",
                                    (run_id,)).fetchall()
        try:
            return [{"call_id": row["call_id"], "ordinal": row["ordinal"],
                     "turn_id": row["turn_id"],
                     "name": row["name"], "arguments": json.loads(row["arguments_json"]),
                     "arguments_parse_status": row["arguments_parse_status"],
                     "state": row["state"],
                     "result": json.loads(row["result_json"]) if row["result_json"] else None}
                    for row in rows]
        except (TypeError, ValueError) as exc:
            raise RuntimeStoreError(f"run {run_id} has corrupt tool invocation data") from exc

    @staticmethod
    def _require_running_run(db: sqlite3.Connection, session_id: str, run_id: str) -> None:
        row = db.execute("SELECT session_id, status FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None or row["session_id"] != session_id or row["status"] != "running":
            raise RuntimeStoreError("runtime journal run is not active")
