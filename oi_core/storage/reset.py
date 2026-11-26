"""Explicit reset entry for sessions left in ``interrupted`` after a crash.

契约（与拍板一致，2026-11-26）：

- **只能显式调用**：本方法是 ``interrupted → idle`` 的唯一存储层出口；``begin_run``
  不做 not-idle 兜底，引擎兼容层也不是唯一入口。入口不自动触发、不被其他路径顺手调用。
- **fail-closed**：任一前置条件不满足即拒绝，事务回滚，库内状态与拒绝前逐字段一致；
  方法内不执行工具、不补消息、不改任何调用状态、不写 checkpoint（turn/position 快照
  原样保留）。
- **可复位的残留调用状态**：``not_started``（未派发）、``not_started_result_committed``
  （结果已记账的未派发）、``result_committed``（结果已提交）。其余调用状态一律拒绝，
  走对账或审批路径。

返回值字段：``ok``、``reason_code``（拒绝原因枚举；成功为 None）、``turn``、
``position``、``pending_not_started``（``not_started`` 的 call_id 列表，供调用方补派）、
``run_id``、``from_status``、``to_status``。

调用方拿到 ``ok=True`` 后的职责（本入口不代做）：

- **A（零调用残留）**：从本轮重跑即可；
- **B（``not_started`` 残留）**：把 ``pending_not_started`` 里的调用恰好补派一次；
- **D（``result_committed`` 残留）**：直接进下一轮，已提交结果不得重放。
"""
from __future__ import annotations

import json
import time
from typing import Any

from ..storage_common import RuntimeStoreError


# 阻塞复位的调用状态：存在即应走对账，不走复位。
_RESET_PREPARED_STATE = "prepared"
_RESET_BLOCKING_STATES = ("running", "executed", "unknown", "unknown_result_committed")
# 允许残留的调用状态：not_started / not_started_result_committed / result_committed
# （未派发，或结果已确定且已记账）；其余状态一律走对账。

# 拒绝原因枚举，调用方可按 code 区分每一条前置条件。
RESET_REASON_SESSION_NOT_FOUND = "session_not_found"
RESET_REASON_NOT_INTERRUPTED = "not_interrupted"
RESET_REASON_PREPARED_PENDING = "prepared_pending"
RESET_REASON_BLOCKING_INVOCATION = "blocking_invocation"
RESET_REASON_LEASE_BUSY = "lease_busy"
RESET_REASON_STATE_UNAVAILABLE = "state_unavailable"
RESET_REASON_RUN_UNAVAILABLE = "run_unavailable"


class SessionResetMixin:
    def reset_interrupted_session(self, session_id: str) -> dict[str, Any]:
        """Explicitly reset a crashed ``interrupted`` session back to ``idle``.

        前置条件（任一不满足即拒绝，不改任何状态）：

        1. **会话存在**：查 ``sessions`` 行；不存在返回
           :data:`RESET_REASON_SESSION_NOT_FOUND`。
        2. **状态必须是 ``interrupted``**：``idle`` / ``running`` /
           ``needs_reconciliation`` / ``waiting_approval`` 一律返回
           :data:`RESET_REASON_NOT_INTERRUPTED`（后两者归对账/审批路径，不归本入口）。
        3. **不存在 ``prepared`` 调用**：按 ``tool_invocations`` 经 ``runs`` 回连会话
           过滤；存在返回 :data:`RESET_REASON_PREPARED_PENDING`。
        4. **不存在对账类调用**：``running`` / ``executed`` / ``unknown`` /
           ``unknown_result_committed`` 任一存在，返回
           :data:`RESET_REASON_BLOCKING_INVOCATION`。其中 ``executed`` 是工具已执行、
           但结果批次尚未提交：复位后重跑会重复应用已知副作用，按 fail-closed 一并阻塞，
           走对账路径而不是本入口；A/B/D 三类崩溃不会残留 ``executed``。
        5. **能拿到跨进程会话租约**：``try_acquire`` 失败返回
           :data:`RESET_REASON_LEASE_BUSY`；所有复查在拿租约后的同一事务内重做，
           避免 TOCTOU。
        6. **会话至少关联一个 run**：查不到任何 ``runs`` 行返回
           :data:`RESET_REASON_RUN_UNAVAILABLE`（避免空 ``run_id`` 触发外键约束）。
        7. **turn/position 可推导**：推导失败返回
           :data:`RESET_REASON_STATE_UNAVAILABLE`。

        推导口径：

        - ``turn``：取最近一条 checkpoint 的 ``state.turn``，必须是非负整数；
          缺失、非整数或负数一律判推导失败。无快照取 0。快照存在但 ``state_json``
          损坏或非对象，判推导失败。
        - ``position``：取 ``messages`` 表当前最大 ``ordinal + 1``；空表为 0。

        成功时：会话 ``interrupted → idle``，写一条 ``session_reset`` 事件（载荷含
        ``from_status``、``to_status``、``run_id``、``turn``、``position``、
        ``pending_not_started``）；**不改 turn、不改 position、不动调用状态**。
        """
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id must be non-empty text")

        if not self._leases.try_acquire(session_id):
            return self._reject(RESET_REASON_LEASE_BUSY)
        try:
            with self._transaction() as db:
                row = db.execute(
                    "SELECT status FROM sessions WHERE id=?", (session_id,)).fetchone()
                if row is None:
                    return self._reject(RESET_REASON_SESSION_NOT_FOUND)
                from_status = row[0]
                if from_status != "interrupted":
                    return self._reject(RESET_REASON_NOT_INTERRUPTED, status=from_status)

                prepared = db.execute(
                    """SELECT 1 FROM tool_invocations i
                       JOIN runs r ON r.id=i.run_id
                       WHERE r.session_id=? AND i.state=? LIMIT 1""",
                    (session_id, _RESET_PREPARED_STATE)).fetchone()
                if prepared is not None:
                    return self._reject(RESET_REASON_PREPARED_PENDING)

                placeholders = ",".join("?" for _ in _RESET_BLOCKING_STATES)
                blocking = db.execute(
                    f"""SELECT 1 FROM tool_invocations i
                        JOIN runs r ON r.id=i.run_id
                        WHERE r.session_id=? AND i.state IN ({placeholders}) LIMIT 1""",
                    [session_id, *_RESET_BLOCKING_STATES]).fetchone()
                if blocking is not None:
                    return self._reject(RESET_REASON_BLOCKING_INVOCATION)

                pending_not_started = [
                    item["call_id"] for item in db.execute(
                        """SELECT i.call_id FROM tool_invocations i
                           JOIN runs r ON r.id=i.run_id
                           WHERE r.session_id=? AND i.state='not_started'
                           ORDER BY i.ordinal, i.call_id""",
                        (session_id,)).fetchall()]

                try:
                    turn = self._derive_reset_turn(db, session_id)
                except (RuntimeStoreError, TypeError, ValueError, json.JSONDecodeError):
                    return self._reject(RESET_REASON_STATE_UNAVAILABLE)
                position = db.execute(
                    "SELECT COALESCE(MAX(ordinal), -1)+1 FROM messages WHERE session_id=?",
                    (session_id,)).fetchone()[0]

                latest_run = db.execute(
                    "SELECT id FROM runs WHERE session_id=? "
                    "ORDER BY started_at DESC, id LIMIT 1",
                    (session_id,)).fetchone()
                if latest_run is None:
                    return self._reject(RESET_REASON_RUN_UNAVAILABLE)
                run_id = latest_run["id"]

                now = time.time()
                db.execute("UPDATE sessions SET status='idle', updated_at=? WHERE id=?",
                           (now, session_id))
                payload = {
                    "session_id": session_id,
                    "run_id": run_id,
                    "from_status": from_status,
                    "to_status": "idle",
                    "turn": turn,
                    "position": position,
                    "pending_not_started": pending_not_started,
                }
                self._append_event_tx(db, session_id, run_id, "", "session_reset",
                                      payload, now)
                return {"ok": True, "reason_code": None, "turn": turn,
                        "position": position, "pending_not_started": pending_not_started,
                        "run_id": run_id, "from_status": from_status, "to_status": "idle"}
        finally:
            self._leases.release(session_id)

    @staticmethod
    def _derive_reset_turn(db: Any, session_id: str) -> int:
        """Derive the resume turn from the latest checkpoint; 0 when no snapshot exists."""
        row = db.execute(
            "SELECT state_json FROM checkpoints WHERE session_id=? "
            "ORDER BY version DESC LIMIT 1", (session_id,)).fetchone()
        if row is None:
            return 0
        state = json.loads(row["state_json"])
        if not isinstance(state, dict):
            raise RuntimeStoreError("checkpoint state is not an object")
        turn = state.get("turn")
        if type(turn) is not int or turn < 0:
            raise RuntimeStoreError("checkpoint turn is not a non-negative integer")
        return turn

    @staticmethod
    def _reject(reason_code: str, *, status: str | None = None) -> dict[str, Any]:
        result: dict[str, Any] = {
            "ok": False, "reason_code": reason_code, "turn": None,
            "position": None, "pending_not_started": [], "run_id": "",
            "from_status": status, "to_status": None,
        }
        return result
