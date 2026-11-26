"""Checkpoint snapshots stored beside a session.

契约（A1-A4 / E2，2026-11-26 拍板）：

- **A1 接入点**：checkpoint 由 runtime 在四个时机落盘——每 10 轮、审批等待前、
  工具批完成后、run 结束前；本模块只负责持久化与读取，不判断触发时机。
- **A2 只存 id 引用**：``unfinished_calls`` / ``pending_approvals`` /
  ``subtask_refs`` 一律存字符串 id 列表，**不复制调用明细**（参数、结果、状态）。
  明细的权威是 ``tool_invocations`` / ``approval_requests`` 状态机，恢复时按
  ``run_id + call_id`` 反查。在 checkpoint 里再存一份调用状态就是第三套账，会与
  调用账漂移，本组禁止。
- **A3 位置由存储层盖章**：``message_position`` 必须在 save 的**同一事务**里用
  messages 表已落盘条数盖章，禁止用运行时内存里的 ``len(messages)``——崩溃瞬间
  内存可能比库里多一条，按内存计数恢复会越界。runtime 只传语义事实（turn、预算
  快照、id 列表、子任务引用），``message_position`` 与 ``schema_version`` 由
  store 补齐后再校验。
- **A4 版本有上限、预算契约明确**：checkpoints 表只增不减，但每次 save 在同一
  事务内裁剪历史版本，只保留最近 ``retention`` 条（默认 50，且最新一条必留）。
  ``tokens_reserved`` **没有恢复接口**：重启后在途请求不存在，预留额度一律按 0
  处理；恢复预算走 ``RequestAttemptBudget(initial_attempts=, initial_tokens_used=)``
  已有的折算通路，不新造一套持久化预留。
- **E2 恢复顺序**：① 先装载 messages（messages/DB 是权威）；② 跑结果应用与
  绑定校验链（``tool_invocations`` / ``approval_requests`` 反查未完成调用与待
  审批）；③ 再读 latest checkpoint，只带出 turn/budget/position 等冗余提示；
  ④ 恢复预算（reserved=0）。顺序不能反过来：绑定比较与结果校验必须先有消息与
  调用账，checkpoint 只是加速提示，不参与权威结论。冲突规则：**messages/DB 是
  权威**，checkpoint 只提供提示；若 position 大于实际已落盘条数，夹取到实际值并
  留痕（见 :meth:`CheckpointMixin.latest_checkpoint_for_resume`）。
- **幂等**：checkpoint 与消息不在同一业务事务；每次 save 生成新 version，读取
  永远取最新，重复 save 不改变恢复语义。不要把 checkpoint 塞进消息事务。
- **失败不静默**：save 失败由上层 runtime 捕获——checkpoint 是冗余的恢复加速，
  不是权威数据，不得中断 run；但必须留一条独立事件，不能与 journal_error 混淆。
"""
from __future__ import annotations

import json
import time
from typing import Any, Mapping

from ..storage_common import RuntimeStoreError, encode_json as _json

CHECKPOINT_SCHEMA_VERSION = 1
_CHECKPOINT_LIST_FIELDS = ("unfinished_calls", "pending_approvals", "subtask_refs")
# 历史版本保留条数；最新一条始终保留，超出的旧版在 save 同事务内裁掉。
DEFAULT_CHECKPOINT_RETENTION = 50


def validate_checkpoint_state(state: Mapping[str, Any]) -> None:
    """Require the recoverable fields a later run can trust.

    输入为 store 补齐后的 checkpoint dict；前置：三律字段已存在。易误解点：
    列表里只允许非空字符串 id，不接受 dict 明细（A2）。
    """
    if state.get("schema_version") != CHECKPOINT_SCHEMA_VERSION:
        raise RuntimeStoreError("checkpoint schema_version is missing or unsupported")
    missing = [key for key in ("message_position", *_CHECKPOINT_LIST_FIELDS, "budget")
               if key not in state]
    if missing:
        raise RuntimeStoreError("checkpoint missing " + ", ".join(missing))
    position = state["message_position"]
    if type(position) is not int or position < 0:
        raise RuntimeStoreError("checkpoint message_position must be a non-negative integer")
    for key in _CHECKPOINT_LIST_FIELDS:
        value = state[key]
        if not isinstance(value, list):
            raise RuntimeStoreError(f"checkpoint {key} must be a list")
        if any(not isinstance(item, str) or not item for item in value):
            raise RuntimeStoreError(f"checkpoint {key} must hold non-empty string ids")
    if not isinstance(state["budget"], dict):
        raise RuntimeStoreError("checkpoint budget must be an object")


class CheckpointMixin:
    def _message_count(self, db: Any, session_id: str) -> int:
        """Return durable message rows for the session inside an open transaction."""
        return db.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id=?", (session_id,)
        ).fetchone()[0]

    def save_checkpoint(self, session_id: str, *args: Any, run_id: str | None = None,
                        state: Mapping[str, Any] | None = None,
                        retention: int = DEFAULT_CHECKPOINT_RETENTION) -> int:
        """Persist one checkpoint version and prune older versions in one transaction.

        输入：session 标识、本次 run_id、语义事实 dict；``retention`` 为保留条数。
        兼容三种历史调用形式：新三参 ``save(sid, run_id, state)``、旧两参
        ``save(sid, state)``、旧三参 ``save(sid, state, run_id=rid)``——第二位置参数
        为 Mapping 时按 state 识别，关键字 run_id 保留。前置：session 已存在。
        补齐 schema_version 与 message_position 后再校验；返回新版本号。
        易误解点：position 不取内存历史长度，只认库里的 ordinal 计数；调用方自填的
        position 会被防御性夹取到落盘条数上限（A3）。
        """
        if len(args) > 2:
            raise RuntimeStoreError("save_checkpoint takes at most two positional arguments")
        if len(args) == 2:
            run_id, state = args
        elif len(args) == 1:
            arg = args[0]
            if isinstance(arg, Mapping):
                state = arg
            else:
                run_id = arg
        if not isinstance(state, Mapping):
            raise RuntimeStoreError("checkpoint state must be an object")
        if type(retention) is not int or retention < 1:
            retention = DEFAULT_CHECKPOINT_RETENTION
        now = time.time()
        snapshot = dict(state)
        snapshot.setdefault("schema_version", CHECKPOINT_SCHEMA_VERSION)
        with self._transaction() as db:
            if db.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone() is None:
                raise RuntimeStoreError(f"unknown session {session_id}")
            durable_count = self._message_count(db, session_id)
            if "message_position" not in snapshot:
                # A3：同事务内用已落盘条数盖章，禁止读运行时内存长度。
                snapshot["message_position"] = durable_count
            else:
                # A3 防御性夹取：自填 position 不得超过实际落盘条数，下限为 0。
                snapshot["message_position"] = max(
                    0, min(int(snapshot["message_position"]), durable_count))
            validate_checkpoint_state(snapshot)
            version = db.execute(
                "SELECT COALESCE(MAX(version), 0)+1 FROM checkpoints WHERE session_id=?",
                (session_id,)).fetchone()[0]
            db.execute("INSERT INTO checkpoints VALUES (?, ?, ?, ?, ?)",
                       (session_id, version, run_id, _json(snapshot), now))
            # A4：同事务裁剪历史，只留最近 retention 条；最新一条必在保留范围内。
            cutoff = version - retention
            if cutoff >= 1:
                db.execute("DELETE FROM checkpoints WHERE session_id=? AND version<=?",
                           (session_id, cutoff))
            return version

    def load_latest_checkpoint(self, session_id: str) -> dict[str, Any] | None:
        """Return the newest validated checkpoint for the session, or None."""
        with self._lock:
            row = self._db.execute("""SELECT version, run_id, state_json, created_at
                FROM checkpoints WHERE session_id=? ORDER BY version DESC LIMIT 1""",
                                   (session_id,)).fetchone()
        if row is None:
            return None
        try:
            state = json.loads(row["state_json"])
            if not isinstance(state, dict):
                raise ValueError("checkpoint state must be an object")
            validate_checkpoint_state(state)
        except (TypeError, ValueError, RuntimeStoreError) as exc:
            raise RuntimeStoreError("latest checkpoint is corrupt") from exc
        return {"version": row["version"], "run_id": row["run_id"],
                "state": state, "created_at": row["created_at"]}

    def latest_checkpoint_for_resume(self, session_id: str) -> dict[str, Any] | None:
        """E2 assembly: load latest checkpoint and clamp its position to durable rows.

        输入 session 标识；返回带恢复提示的 dict 或 None。冲突规则（E2-⑤）：
        messages/DB 是权威，checkpoint 的 position 只是提示；当记录位置大于实际
        落盘条数时夹取到实际值，``position_clamped`` 置 True 供上层留痕。未完成调用
        与待审批不在此推导，恢复时按 tool_invocations / approval_requests 反查。
        """
        latest = self.load_latest_checkpoint(session_id)
        if latest is None:
            return None
        with self._lock:
            actual = self._message_count(self._db, session_id)
        recorded = latest["state"].get("message_position", 0)
        clamped = max(0, min(recorded, actual))
        latest["state"]["message_position"] = clamped
        latest["message_count"] = actual
        latest["position_clamped"] = clamped != recorded
        return latest
