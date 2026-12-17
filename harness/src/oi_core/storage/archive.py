"""Cold-data archive and store optimization for the runtime journal.

职责边界（务必先读）：
- 归档是「搬运」，不是删除。任何一行在「归档表已写入且计数核对通过」之前，绝不从热表
  移除；搬运与核对在同一事务内完成。归档只影响磁盘占用与重启加载量，**不替代**
  context_window 裁剪——上下文撑爆由压缩/窗口策略控制，两者独立。
- 默认不自动归档：本模块所有入口都需显式调用；库打开与正常 run 不得搬运任何数据。
- 归档边界刻意保守：messages 只接受调用方显式给出的 DB ordinal 上界，内部再取
  与 checkpoint position、实际最大 ordinal 的最小值；不自动从摘要 ``_summary_scope.end``
  推导（该口径在 C2 折叠区间下标上仍有错位风险，修复前不作为权威边界）。
"""
from __future__ import annotations

import time
from typing import Any, Iterable, Mapping

from ..storage_common import RuntimeStoreError

# 与 adapters.ctf.ctf_journal.RESULT_STATES 对齐的已应用调用状态；
# storage 层不反向依赖 journal，这里显式复制同一闭合集合，新增状态需两处同步。
_APPLIED_STATES = {
    "result_committed", "unknown_result_committed",
    "not_started_result_committed", "reconciled_result_committed",
}

# 各归档表的热表、归档表与原始列（顺序与建表语句一致，复制时逐列对应）。
_MESSAGE_COLUMNS = ["session_id", "ordinal", "run_id", "source", "message_json", "created_at"]
_EVENT_COLUMNS = ["session_id", "sequence", "event_id", "run_id", "turn_id", "kind",
                  "payload_json", "created_at"]
_INVOCATION_COLUMNS = ["run_id", "call_id", "ordinal", "turn_id", "name", "arguments_json",
                       "arguments_parse_status", "domain", "domain_operation_id", "state", "result_json",
                       "started_at", "completed_at"]

_ARCHIVE_SPECS: dict[str, dict[str, Any]] = {
    "messages": {"hot": "messages", "archive": "messages_archive", "columns": _MESSAGE_COLUMNS},
    "events": {"hot": "events", "archive": "events_archive", "columns": _EVENT_COLUMNS},
    "tool_invocations": {"hot": "tool_invocations", "archive": "tool_invocations_archive",
                         "columns": _INVOCATION_COLUMNS},
}


def _checkpoint_position(db, session_id: str) -> int:
    """Latest checkpoint's clamped message_position; 0 when no snapshot exists."""
    row = db.execute(
        "SELECT state_json FROM checkpoints WHERE session_id=? ORDER BY version DESC LIMIT 1",
        (session_id,)).fetchone()
    if row is None:
        return 0
    try:
        state = __import__("json").loads(row["state_json"])
    except (TypeError, ValueError):
        return 0
    position = state.get("message_position", 0) if isinstance(state, dict) else 0
    return position if type(position) is int and position >= 0 else 0


def _latest_summary_ordinal(db, session_id: str) -> int | None:
    """Ordinal of the newest summary message; it must never be archived."""
    row = db.execute(
        "SELECT ordinal FROM messages WHERE session_id=? AND source='summary' "
        "ORDER BY ordinal DESC LIMIT 1", (session_id,)).fetchone()
    return row["ordinal"] if row is not None else None


def _safe_message_boundary(db, session_id: str, before_ordinal: int | None) -> int | None:
    """Exclusive DB-ordinal upper bound for message archiving, conservatively clamped.

    输入显式 before_ordinal（DB ordinal，排他上界）。安全上限取三者最小：调用方上界、
    最新 checkpoint position、实际最大 ordinal+1。未给 before_ordinal 时返回 None，
    表示 messages 不参与归档。易误解点：checkpoint position 是已落盘条数口径，不是
    消息下标；这里直接比对 DB ordinal，避免 C2 折叠区间下标错位。
    """
    actual_max = db.execute(
        "SELECT COALESCE(MAX(ordinal), -1) FROM messages WHERE session_id=?",
        (session_id,)).fetchone()[0]
    if before_ordinal is None:
        return None
    if type(before_ordinal) is not int or before_ordinal < 0:
        raise ValueError("before_ordinal must be a non-negative integer")
    checkpoint_pos = _checkpoint_position(db, session_id)
    return min(before_ordinal, checkpoint_pos, actual_max + 1)


def _where_messages(db, session_id: str, safe_ordinal: int | None,
                    before_time: float | None) -> tuple[str, list[Any]]:
    """Build the conservative messages predicate; newest summary is always excluded.

    未给显式 before_ordinal 时 safe_ordinal 为 None，谓词永假：messages 不参与归档，
    避免在 C2 折叠区间口径修好前自动推导边界。
    """
    if safe_ordinal is None:
        return "1=0", []
    clauses = ["session_id=?"]
    params: list[Any] = [session_id]
    if safe_ordinal is not None:
        clauses.append("ordinal < ?")
        params.append(safe_ordinal)
        summary_ordinal = _latest_summary_ordinal(db, session_id)
        if summary_ordinal is not None:
            clauses.append("ordinal <> ?")
            params.append(summary_ordinal)
    if before_time is not None:
        clauses.append("created_at < ?")
        params.append(before_time)
    return " AND ".join(clauses), params


def _count_rows(db, table: str, where: str, params: list[Any]) -> int:
    return db.execute(f"SELECT COUNT(*) FROM {table} AS hot WHERE {where}",
                      params).fetchone()[0]


class ArchiveMixin:
    """Cold-data archive, reversible restore, and store optimization."""

    def archive_cold_data(self, session_id: str, *, before_ordinal: int | None = None,
                          before_time: float | None = None,
                          kinds: Iterable[str] | None = None,
                          dry_run: bool = True) -> dict[str, Any]:
        """Plan or execute conservative cold-data archiving for one session.

        输入 session 标识；``before_ordinal`` 为显式 DB ordinal 排他上界（仅 messages
        使用，不给则 messages 不搬）；``before_time`` 为显式 created_at 上界；``kinds``
        限定归档表名子集；``dry_run`` 默认 True 只返回计划、不写库。
        前置：session 存在。事件与调用归档要求所属 run 已有 D3 结果应用标记，否则拒绝。
        易误解点：归档不碰 runs/sessions 的最新一条与未完成 run；本方法不读环境变量、
        不在 import 时求值任何阈值。
        """
        if kinds is not None:
            unknown = [k for k in kinds if k not in _ARCHIVE_SPECS]
            if unknown:
                raise ValueError(f"unknown archive kind: {unknown}")
        selected = list(kinds) if kinds is not None else list(_ARCHIVE_SPECS)
        with self._lock:
            if self._db.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone() is None:
                raise RuntimeStoreError(f"unknown session {session_id}")
            plan = self._plan_archive(session_id, selected, before_ordinal, before_time)
            if dry_run:
                return {"dry_run": True, **plan}
            archived = self._execute_archive(plan["plans"],
                                            plan["boundary"]["safe_ordinal"],
                                            session_id, before_time)
            return {"dry_run": False, **plan, "archived": archived}

    def _plan_archive(self, session_id: str, kinds: list[str],
                      before_ordinal: int | None, before_time: float | None) -> dict[str, Any]:
        """Compute candidate counts and boundary values without writing anything."""
        safe_ordinal = _safe_message_boundary(self._db, session_id, before_ordinal)
        boundary = {"before_ordinal": before_ordinal, "safe_ordinal": safe_ordinal,
                    "checkpoint_position": _checkpoint_position(self._db, session_id),
                    "latest_summary_ordinal": _latest_summary_ordinal(self._db, session_id)}
        plans: dict[str, Any] = {}
        rejected: list[dict[str, str]] = []
        for kind in kinds:
            spec = _ARCHIVE_SPECS[kind]
            where, params = self._archive_predicate(kind, spec, session_id,
                                                    safe_ordinal, before_time)
            count = _count_rows(self._db, spec["hot"], where, params)
            plans[kind] = {"candidate": count, "archive_table": spec["archive"]}
            if kind in {"events", "tool_invocations"}:
                missing = self._runs_without_marker(kind, spec["hot"], session_id)
                if missing:
                    rejected.append({"kind": kind, "reason": "run lacks D3 results-applied marker",
                                     "runs": missing})
        return {"boundary": boundary, "plans": plans, "rejected": rejected}

    def _archive_predicate(self, kind: str, spec: Mapping[str, Any], session_id: str,
                           safe_ordinal: int | None,
                           before_time: float | None) -> tuple[str, list[Any]]:
        """Build the hot-table WHERE clause for a kind, with D3 marker precondition."""
        if kind == "messages":
            return _where_messages(self._db, session_id, safe_ordinal, before_time)
        clauses = ["session_id=?"] if kind == "events" else []
        params: list[Any] = [session_id] if kind == "events" else []
        marker_join = ("EXISTS (SELECT 1 FROM run_domain_results_applied m "
                       "WHERE m.run_id=hot.run_id)")
        if kind == "events":
            clauses.append(marker_join)
            if before_time is not None:
                clauses.append("created_at < ?")
                params.append(before_time)
        else:
            clauses.append("hot.run_id IN (SELECT id FROM runs WHERE session_id=?)")
            params.append(session_id)
            clauses.append("state IN (%s)" % ",".join("?" for _ in _APPLIED_STATES))
            params.extend(sorted(_APPLIED_STATES))
            clauses.append(marker_join)
        return " AND ".join(clauses), params

    def _runs_without_marker(self, kind: str, hot: str, session_id: str) -> list[str]:
        """List run ids referenced by hot rows that have no D3 marker (for rejection log)."""
        if kind == "events":
            rows = self._db.execute(
                "SELECT DISTINCT hot.run_id FROM events hot WHERE hot.session_id=? "
                "AND hot.run_id IS NOT NULL "
                "AND NOT EXISTS (SELECT 1 FROM run_domain_results_applied m "
                "WHERE m.run_id=hot.run_id)", (session_id,)).fetchall()
        else:
            rows = self._db.execute(
                "SELECT DISTINCT hot.run_id FROM tool_invocations hot "
                "JOIN runs r ON r.id=hot.run_id WHERE r.session_id=? "
                "AND NOT EXISTS (SELECT 1 FROM run_domain_results_applied m "
                "WHERE m.run_id=hot.run_id)", (session_id,)).fetchall()
        return [row["run_id"] for row in rows]

    def _execute_archive(self, plans: Mapping[str, Any], safe_ordinal: int | None,
                         session_id: str, before_time: float | None) -> dict[str, int]:
        """Move candidates to archive tables in one transaction; verify counts before delete.

        事务内顺序：读出候选行 → 写入归档表 → 核对归档新增数等于候选数 → 删除热表行。
        任一步计数不符即回滚，热表行不会先于归档写入被移除。
        """
        now = time.time()
        archived: dict[str, int] = {}
        with self._transaction() as db:
            for kind in plans:
                spec = _ARCHIVE_SPECS[kind]
                where, params = self._archive_predicate(kind, spec, session_id,
                                                        safe_ordinal, before_time)
                cols = spec["columns"]
                rows = db.execute(f"SELECT {', '.join(cols)} FROM {spec['hot']} AS hot "
                                  f"WHERE {where}", params).fetchall()
                if not rows:
                    archived[kind] = 0
                    continue
                placeholders = ", ".join("?" for _ in cols)
                archive_cols = ", ".join(cols + ["archived_at"])
                changes_before = db.total_changes
                db.executemany(
                    f"INSERT INTO {spec['archive']} ({archive_cols}) "
                    f"VALUES ({placeholders}, ?)",
                    [tuple(row[c] for c in cols) + (now,) for row in rows])
                # 核对本次写入条数：用 total_changes 增量，不按 archived_at 过滤。
                # archived_at 是秒级浮点时间戳，Windows 上 time.time() 分辨率约 15ms，
                # 同一 tick 内的连续归档会共用同一时间戳，按时间戳计数会把上一次的行
                # 也数进来，导致误判计数不符并回滚整笔事务。
                inserted = db.total_changes - changes_before
                if inserted != len(rows):
                    raise RuntimeStoreError(
                        f"archive count mismatch for {kind}: candidate {len(rows)} "
                        f"archived {inserted}; rolled back")
                self._delete_hot_rows(db, spec, cols, rows)
                archived[kind] = len(rows)
        return archived

    @staticmethod
    def _delete_hot_rows(db, spec: Mapping[str, Any], cols: list[str],
                         rows: list[Any]) -> None:
        """Delete archived hot rows by primary key after the archive write verified."""
        hot = spec["hot"]
        pk = ["session_id", "ordinal"] if hot == "messages" else (
            ["session_id", "sequence"] if hot == "events" else ["run_id", "call_id"])
        for row in rows:
            db.execute(f"DELETE FROM {hot} WHERE " +
                       " AND ".join(f"{c}=?" for c in pk),
                       [row[c] for c in pk])

    def restore_archive(self, table: str, limit: int | None = None) -> int:
        """Move archived rows back to the hot table; values are copied byte-for-byte.

        输入归档表所属 kind；``limit`` 限制本次恢复条数。已存在于热表的同主键行跳过，
        不覆盖。返回实际恢复行数。易误解点：恢复只回填归档副本，不改写任何结果状态。

        原缺陷：事务末尾无条件 ``DELETE FROM <archive>``，热表已存在而同主键被跳过的
        行，其归档旧副本会被一并删掉，属于数据丢失。修法：只收集本次成功回填行的主键，
        按主键精确删除归档副本；被跳过行的归档副本原样保留。返回值口径不变（实际恢复
        行数）。
        确定性：读取按自然主键排序（messages: session_id, ordinal；events:
        session_id, sequence；tool_invocations: run_id, call_id）。``limit`` 窗口成员
        必须由确定性排序决定；否则同一 limit 在不同存储布局（rowid/页顺序）下可能恢复
        不同行，跳过与回填结果不可复现。
        """
        if table not in _ARCHIVE_SPECS:
            raise ValueError(f"unknown archive table: {table}")
        spec = _ARCHIVE_SPECS[table]
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ValueError("limit must be a positive integer")
        restored = 0
        restored_keys: list[list[Any]] = []
        pk = ["session_id", "ordinal"] if spec["hot"] == "messages" else (
            ["session_id", "sequence"] if spec["hot"] == "events"
            else ["run_id", "call_id"])
        with self._transaction() as db:
            cols = spec["columns"]
            sql = (f"SELECT {', '.join(cols)} FROM {spec['archive']} "
                   f"ORDER BY {', '.join(pk)}")
            if limit is not None:
                sql += f" LIMIT {int(limit)}"
            rows = db.execute(sql).fetchall()
            placeholders = ", ".join("?" for _ in cols)
            for row in rows:
                exists = db.execute(
                    f"SELECT 1 FROM {spec['hot']} WHERE " +
                    " AND ".join(f"{c}=?" for c in pk),
                    [row[c] for c in pk]).fetchone()
                if exists is None:
                    db.execute(f"INSERT INTO {spec['hot']} ({', '.join(cols)}) "
                               f"VALUES ({placeholders})",
                               tuple(row[c] for c in cols))
                    restored += 1
                    restored_keys.append([row[c] for c in pk])
            # 只清本次已成功回填的行；跳过行的归档副本保留在归档表中。
            for key in restored_keys:
                db.execute(f"DELETE FROM {spec['archive']} WHERE " +
                           " AND ".join(f"{c}=?" for c in pk), key)
        return restored

    def optimize_store(self, *, analyze: bool = False) -> dict[str, Any]:
        """Run PRAGMA optimize after archiving/close; ANALYZE only when explicitly asked.

        不与事务混用；WAL autocheckpoint 保持默认不动。返回前后 page_count /
        freelist_count 供确定性指标断言，不做 wall time 阈值。
        """
        def metrics() -> dict[str, int]:
            return {
                "page_count": self._db.execute("PRAGMA page_count").fetchone()[0],
                "freelist_count": self._db.execute("PRAGMA freelist_count").fetchone()[0],
            }
        before = metrics()
        self._db.execute("PRAGMA optimize")
        if analyze:
            self._db.execute("ANALYZE")
        after = metrics()
        return {"before": before, "after": after, "analyze": analyze}
