"""Durable runtime and UI event log used by the session store."""
from __future__ import annotations

import json
import time
from typing import Any, Mapping
from uuid import uuid4

from .diagnostics import (
    TASK_DIAGNOSTIC_EVENT_KINDS,
    _safe_payload,
    safe_diagnostic_identifier,
    task_diagnostic_identity,
)
from ..storage_common import RuntimeStoreError, encode_json as _json


class EventLogMixin:
    def append_event(self, event: Any) -> Any:
        from dataclasses import replace

        now = time.time()
        with self._transaction() as db:
            self._require_running_run(db, event.session_id, event.run_id)
            sequence = db.execute("SELECT COALESCE(MAX(sequence), 0)+1 FROM events WHERE session_id=?",
                                  (event.session_id,)).fetchone()[0]
            db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (event.session_id, sequence, event.event_id, event.run_id,
                        event.turn_id, event.kind, _json(dict(event.payload)), now))
        return replace(event, sequence=sequence)

    def append_events(self, events: list[Any]) -> list[Any]:
        """Persist a batch of runtime events in one transaction with contiguous sequences.

        职责：批量落盘运行时事件，替代逐条 BEGIN/COMMIT。输入同一会话/运行的事件
        列表；返回回填连续 sequence 的事件列表。前置：每条事件所属 run 均在运行中。
        易误解点：序列在同一事务内从当前 MAX 起连续分配，不预占跨事务号段；批量内
        任一事件校验失败整批回滚，不留空洞。调用方负责关键 kind 不走本批量缓冲。
        """
        from dataclasses import replace

        if not events:
            return []
        now = time.time()
        session_id = events[0].session_id
        with self._transaction() as db:
            base = db.execute(
                "SELECT COALESCE(MAX(sequence), 0) FROM events WHERE session_id=?",
                (session_id,)).fetchone()[0]
            rows: list[tuple[Any, ...]] = []
            persisted: list[Any] = []
            for offset, event in enumerate(events):
                self._require_running_run(db, event.session_id, event.run_id)
                sequence = base + offset + 1
                rows.append((event.session_id, sequence, event.event_id, event.run_id,
                             event.turn_id, event.kind, _json(dict(event.payload)), now))
                persisted.append(replace(event, sequence=sequence))
            db.executemany("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
        return persisted

    def _append_event_tx(self, db: Any, session_id: str, run_id: str | None, turn_id: str,
                         kind: str, payload: Mapping[str, Any],
                         now: float) -> dict[str, Any]:
        """Insert one event inside an already-open transaction, without a running-run check.

        供状态变更生命周期事件与已验证的 TaskDriver 诊断使用：事件必须随事务一起提交
        或回滚，因此不走 ``append_event`` 的运行中 run 校验。调用方必须在事务内验证引用；
        普通 ``append_event`` 的运行状态限制保持不变。
        """
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError("event kind must be non-empty text")
        sequence = db.execute(
            "SELECT COALESCE(MAX(sequence), 0)+1 FROM events WHERE session_id=?",
            (session_id,)).fetchone()[0]
        event_id = uuid4().hex
        stored_run_id = run_id or None
        db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (session_id, sequence, event_id, stored_run_id, turn_id, kind,
                    _json(dict(payload)), now))
        return {"event_id": event_id, "session_id": session_id,
                "run_id": stored_run_id or "",
                "sequence": sequence, "kind": kind, "payload": dict(payload),
                "created_at": now}

    def append_run_event(self, session_id: str, run_id: str, kind: str,
                         payload: Mapping[str, Any]) -> dict[str, Any]:
        """Append a domain event after its runtime run has finished."""
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError("event kind must be non-empty text")
        encoded = _json(dict(payload))
        event_id = uuid4().hex
        now = time.time()
        with self._transaction() as db:
            row = db.execute("SELECT session_id,status FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None or row["session_id"] != session_id:
                raise RuntimeStoreError("domain event references an unknown run")
            if row["status"] == "running":
                raise RuntimeStoreError("domain event cannot precede runtime run completion")
            sequence = db.execute(
                "SELECT COALESCE(MAX(sequence), 0)+1 FROM events WHERE session_id=?",
                (session_id,),
            ).fetchone()[0]
            db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (session_id, sequence, event_id, run_id, "", kind, encoded, now))
        return {"event_id": event_id, "session_id": session_id, "run_id": run_id,
                "sequence": sequence, "kind": kind, "payload": dict(payload),
                "created_at": now}

    def append_task_diagnostic(self, session_id: str, task_id: str,
                               generation: int, kind: str,
                               payload: Mapping[str, Any], *,
                               run_id: str | None = None) -> dict[str, Any]:
        """Append one allowlisted task diagnostic against an existing task generation.

        Driver diagnostics share the session event sequence. Task references are validated in
        the same transaction as the append; historical generations remain valid after takeover.
        """
        if type(session_id) is not str or not session_id:
            raise ValueError("session_id must be non-empty text")
        if type(task_id) is not str or not task_id:
            raise ValueError("task_id must be non-empty text")
        if type(generation) is not int or not 1 <= generation <= 1_000_000_000:
            raise ValueError("generation must be a positive integer")
        if type(kind) is not str or kind not in TASK_DIAGNOSTIC_EVENT_KINDS:
            raise ValueError("unsupported task diagnostic event")
        safe_payload = _safe_payload(kind, payload)
        if run_id is not None and not safe_diagnostic_identifier(run_id):
            raise ValueError("run_id must be a safe identifier")

        now = time.time()
        with self._transaction() as db:
            if db.execute(
                    "SELECT 1 FROM sessions WHERE id=?", (session_id,)
            ).fetchone() is None:
                raise RuntimeStoreError("task diagnostic references an unknown session")
            task = db.execute(
                "SELECT session_id,generation FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
            if task is None or task["session_id"] != session_id:
                raise RuntimeStoreError("task diagnostic references an unknown task")
            if generation > task["generation"]:
                raise RuntimeStoreError("task diagnostic references a future generation")

            stored_run_id: str | None = None
            if run_id is not None:
                run = db.execute(
                    "SELECT session_id,task_id FROM runs WHERE id=?", (run_id,)
                ).fetchone()
                if (run is None or run["session_id"] != session_id
                        or run["task_id"] not in {"", task_id}):
                    raise RuntimeStoreError("task diagnostic run belongs to another task")
                stored_run_id = run_id

            source_run_id = safe_payload.get("source_run_id")
            if source_run_id:
                source = db.execute(
                    "SELECT session_id,task_id FROM runs WHERE id=?", (source_run_id,)
                ).fetchone()
                if (source is None or source["session_id"] != session_id
                        or source["task_id"] not in {"", task_id}):
                    safe_payload.pop("source_run_id", None)

            task_trace_id, public_task_id = task_diagnostic_identity(session_id, task_id)
            event_payload = {
                "task_trace_id": task_trace_id,
                "task_id": public_task_id,
                "generation": generation,
                **safe_payload,
            }
            return self._append_event_tx(
                db, session_id, stored_run_id, "", kind, event_payload, now)

    def get_domain_results_marker(self, run_id: str) -> dict[str, Any] | None:
        """Return the persisted results-applied marker for a run, or None.

        职责：D3 短路缓存读取。输入 run_id；返回 ``{run_id, applied_count, digest,
        applied_at}`` 或 None。前置：run 已存在。易误解点：digest 只对「被应用调用
        集合 + 结果指纹」做摘要，不复制调用明细；标记命中只代表该 run 的应用结论可
        复用，invocation 状态仍由调用账 fail-closed 校验。
        """
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("run_id must be non-empty text")
        with self._lock:
            row = self._db.execute(
                "SELECT run_id, applied_count, digest, applied_at "
                "FROM run_domain_results_applied WHERE run_id=?",
                (run_id,)).fetchone()
        if row is None:
            return None
        return {"run_id": row["run_id"], "applied_count": row["applied_count"],
                "digest": row["digest"], "applied_at": row["applied_at"]}

    def upsert_domain_results_marker(self, run_id: str, applied_count: int,
                                     digest: str) -> None:
        """Persist (or refresh) the results-applied marker for a run in one transaction.

        输入 run_id、已应用调用数、稳定摘要；无返回。前置：run 存在、digest 为非空
        十六进制摘要。易误解点：这是校验通过后的物化缓存，不是新的对账账；重复写入
        同一 run 覆盖旧标记，不产生历史版本。
        """
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("run_id must be non-empty text")
        if type(applied_count) is not int or applied_count < 0:
            raise ValueError("applied_count must be a non-negative integer")
        if not isinstance(digest, str) or not digest:
            raise ValueError("marker digest must be non-empty text")
        now = time.time()
        with self._transaction() as db:
            db.execute("""INSERT INTO run_domain_results_applied
                (run_id, applied_count, digest, applied_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    applied_count=excluded.applied_count, digest=excluded.digest,
                    applied_at=excluded.applied_at""",
                       (run_id, applied_count, digest, now))

    def list_events(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT sequence,event_id,run_id,turn_id,kind,payload_json,created_at "
                "FROM events WHERE session_id=? ORDER BY sequence", (session_id,),
            ).fetchall()
        try:
            return [{"sequence": row["sequence"], "event_id": row["event_id"],
                     "run_id": row["run_id"] or "", "turn_id": row["turn_id"],
                     "kind": row["kind"], "payload": json.loads(row["payload_json"]),
                     "created_at": row["created_at"]} for row in rows]
        except (TypeError, ValueError) as exc:
            raise RuntimeStoreError(f"session {session_id} has corrupt event data") from exc

    @staticmethod
    def _append_ui_event_tx(db, session_id: str, event: Mapping[str, Any],
                            created: float) -> dict[str, Any]:
        if db.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone() is None:
            raise RuntimeStoreError(f"unknown session {session_id}")
        sequence = db.execute(
            "SELECT COALESCE(MAX(sequence), 0)+1 FROM ui_events WHERE session_id=?",
            (session_id,),
        ).fetchone()[0]
        db.execute("INSERT INTO ui_events VALUES (?, ?, ?, ?)",
                   (session_id, sequence, _json(dict(event)), created))
        db.execute("UPDATE sessions SET updated_at=? WHERE id=?", (created, session_id))
        return {**dict(event), "session_id": session_id, "sequence": sequence}

    def append_ui_event(self, session_id: str, event: Mapping[str, Any]) -> dict[str, Any]:
        """Persist a UI event before publishing it to connected clients."""
        created = time.time()
        with self._transaction() as db:
            return self._append_ui_event_tx(db, session_id, event, created)

    def latest_ui_event_sequence(self, session_id: str) -> int:
        """Return the durable event high watermark without replaying history."""
        with self._lock:
            if self._db.execute("SELECT 1 FROM sessions WHERE id=?",
                                 (session_id,)).fetchone() is None:
                raise RuntimeStoreError(f"unknown session {session_id}")
            row = self._db.execute(
                "SELECT COALESCE(MAX(sequence), 0) FROM ui_events WHERE session_id=?",
                (session_id,),
            ).fetchone()
        return int(row[0])

    def ui_events_after(self, session_id: str, after: int = 0,
                        limit: int = 500) -> dict[str, Any]:
        if type(after) is not int or after < 0:
            raise ValueError("event cursor must be a non-negative integer")
        if type(limit) is not int or not 1 <= limit <= 2000:
            raise ValueError("event limit must be from 1 to 2000")
        with self._lock:
            if self._db.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone() is None:
                raise RuntimeStoreError(f"unknown session {session_id}")
            latest = self._db.execute(
                "SELECT COALESCE(MAX(sequence), 0) FROM ui_events WHERE session_id=?",
                (session_id,),
            ).fetchone()[0]
            if after > latest:
                after = 0
            rows = self._db.execute(
                "SELECT sequence,event_json FROM ui_events WHERE session_id=? AND sequence>? "
                "ORDER BY sequence LIMIT ?", (session_id, after, limit + 1),
            ).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        events = []
        for row in rows:
            try:
                payload = json.loads(row["event_json"])
            except (TypeError, ValueError) as exc:
                raise RuntimeStoreError("runtime UI event is corrupt") from exc
            if not isinstance(payload, dict):
                raise RuntimeStoreError("runtime UI event is not an object")
            events.append({**payload, "session_id": session_id, "sequence": row["sequence"]})
        cursor = rows[-1]["sequence"] if rows else after
        return {"events": events, "cursor": cursor, "has_more": has_more}

