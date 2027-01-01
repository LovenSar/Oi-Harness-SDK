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

from ..budget import RequestAttemptBudget
from ..storage_common import RuntimeStoreError, encode_json as _json

CHECKPOINT_SCHEMA_VERSION = 1
_CHECKPOINT_LIST_FIELDS = ("unfinished_calls", "pending_approvals", "subtask_refs")
# 历史版本保留条数；最新一条始终保留，超出的旧版在 save 同事务内裁掉。
DEFAULT_CHECKPOINT_RETENTION = 50
# 阻塞续跑的调用状态：与 recovery.py 的 has_unknown 口径一致。结果未决的调用
# 不能在新进程里直接续跑，必须先对账；not_started（未派发）不在此列，可重放。
_BLOCKING_INVOCATION_STATES = ("running", "unknown", "unknown_result_committed")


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

    def load_latest_checkpoint(self, session_id: str,
                               task_id: str | None = None) -> dict[str, Any] | None:
        """Return the newest validated checkpoint for a session/task, or None."""
        # 空 task_id 是旧版 begin_run 的兼容记录。新运行都绑定任务，只有兼容记录
        # 才允许回落到 session 级语义。
        task_clause = " AND (r.task_id=? OR r.task_id='' OR r.task_id IS NULL)" if task_id is not None else ""
        params: list[Any] = [session_id]
        if task_id is not None:
            params.append(task_id)
        with self._lock:
            row = self._db.execute("""SELECT version, run_id, state_json, created_at
                FROM checkpoints c LEFT JOIN runs r ON r.id=c.run_id
                WHERE c.session_id=?""" + task_clause +
                                   " ORDER BY c.version DESC LIMIT 1", params).fetchone()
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

    def latest_checkpoint_for_resume(self, session_id: str,
                                     task_id: str | None = None) -> dict[str, Any] | None:
        """E2 assembly: load latest checkpoint and clamp its position to durable rows.

        输入 session 标识；返回带恢复提示的 dict 或 None。冲突规则（E2-⑤）：
        messages/DB 是权威，checkpoint 的 position 只是提示；当记录位置大于实际
        落盘条数时夹取到实际值，``position_clamped`` 置 True 供上层留痕。未完成调用
        与待审批不在此推导，恢复时按 tool_invocations / approval_requests 反查。
        """
        latest = self.load_latest_checkpoint(session_id, task_id=task_id)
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

    # ── E2 结构化续跑计划 ──────────────────────────────────────────────

    @staticmethod
    def _coerce_counter(value: Any) -> int:
        """把 checkpoint 预算计数字段折算为非负整数；缺失/非法按 0 处理。"""
        if value is None:
            return 0
        try:
            number = int(value)
        except (TypeError, ValueError):
            return 0
        return number if number >= 0 else 0

    @staticmethod
    def _coerce_limit(value: Any) -> int | None:
        """把 checkpoint 预算上限字段折算为非负整数；缺失/非法按 None（不限）处理。"""
        if value is None:
            return None
        try:
            number = int(value)
        except (TypeError, ValueError):
            return None
        return number if number >= 0 else None

    @classmethod
    def _resume_budget(cls, budget: Mapping[str, Any] | None) -> RequestAttemptBudget:
        """把 checkpoint 预算快照折算成新建的 RequestAttemptBudget，reserved 恒为 0。

        职责：checkpoint 是唯一持久化的预算来源；恢复时已用计数作为初始值，在途
        预留额度随崩溃消失，不复原（A4）。输入 checkpoint 的 ``budget`` dict 或
        None；输出 :class:`RequestAttemptBudget`。前置：字段为非负整数、None 或缺失。
        易误解点：① 历史两种计数键名都认（``attempts_used`` / ``request_attempts``、
        ``tokens_used``）；② 计数缺失按 0，上限缺失传 None 表示不限；③ 本方法不新建
        第二套持久预留账，也不回写 checkpoint。
        脏数据夹取：checkpoint 里已用计数大于有限上限（崩溃前记账错位/手工改库）时，
        按「恢复不中断」口径把已用计数夹到上限，而不是构造一个已超上限的预算；上限
        为 None（不限）时不夹取。构造器只校验非负、不夹取，故夹取在本折算层完成。
        """
        budget = budget if isinstance(budget, Mapping) else {}
        max_attempts = cls._coerce_limit(budget.get("max_attempts"))
        max_tokens = cls._coerce_limit(budget.get("max_tokens"))
        attempts_used = cls._coerce_counter(
            budget.get("attempts_used", budget.get("request_attempts")))
        tokens_used = cls._coerce_counter(budget.get("tokens_used"))
        if max_attempts is not None:
            attempts_used = min(attempts_used, max_attempts)
        if max_tokens is not None:
            tokens_used = min(tokens_used, max_tokens)
        return RequestAttemptBudget(
            max_attempts, max_tokens,
            initial_attempts=attempts_used,
            initial_tokens_used=tokens_used)

    def _pending_approvals_for_resume(self, session_id: str,
                                      task_id: str | None = None) -> list[dict[str, str]]:
        """按审批账反查待审批请求；checkpoint 里的 id 列表不作结论依据。

        职责：恢复决策的待审批口径以 ``approval_requests`` 状态机为准。输入 session
        标识；返回 ``{run_id, call_id, tool_name}`` 列表。前置：session 标识非空；
        按 E2 新顺序，本方法在读取 latest checkpoint 之前调用，不依赖快照是否存在，
        无快照时调用方在账本反查之后再判 None。易误解点：只认 ``pending`` 状态；
        approved/rejected/consumed/invalidated 均不阻塞续跑。
        """
        task_clause = " AND (r.task_id=? OR r.task_id='' OR r.task_id IS NULL)" if task_id is not None else ""
        params: list[Any] = [session_id]
        if task_id is not None:
            params.append(task_id)
        with self._lock:
            rows = self._db.execute(
                """SELECT a.run_id, a.call_id, a.tool_name FROM approval_requests a
                   JOIN runs r ON r.id=a.run_id
                   WHERE a.session_id=?""" + task_clause + " AND a.status='pending' "
                   "ORDER BY a.created_at, a.call_id",
                params).fetchall()
        return [{"run_id": row["run_id"], "call_id": row["call_id"],
                 "tool_name": row["tool_name"]} for row in rows]

    def build_resume_plan(self, session_id: str,
                          task_id: str | None = None) -> dict[str, Any] | None:
        """E2 装配：先跑权威账本校验链，再把 checkpoint 降级为 turn/预算/position 提示。

        职责：重启时构造结构化续跑计划，供 TaskDriver 决定是否装配 runtime。顺序严格
        按模块 docstring E2：① messages/DB 是权威（position 已由
        :meth:`latest_checkpoint_for_resume` 按落盘条数夹取）；② 按
        ``tool_invocations`` / ``approval_requests`` 反查未完成调用与待审批；③ 再读
        latest checkpoint，只带 turn/budget/position 提示；④ 预算 reserved=0。
        输入：session 标识。输出：无快照返回 None（走旧全量装载通路）；否则 dict：
        ``status``（``resumable`` / ``needs_reconciliation`` /
        ``waiting_approval``）、``run_id``、``version``、``turn``、``position``、
        ``message_count``、``position_clamped``、``budget``（折算好的
        :class:`RequestAttemptBudget`）、``unfinished_calls``（调用账反查的未决调用）、
        ``pending_approvals``（审批账反查的待审批）、``run_status``、``error_kind``、
        ``error``（检查点结果元数据，缺失时为空字符串）、``checkpoint``（原始 latest
        dict，仅冗余提示）。
        前置：session 标识为非空字符串；不存在的 session 按无快照处理返回 None。
        易误解点：checkpoint 内的 id 列表只作提示，状态结论以两张调用/审批账为准；
        本方法只读不写，不改既有结果校验链；不固化任何领域或平台字段。
        实现顺序与 E2 契约一致：先按两张账反查未决调用与待审批（结论不依赖快照行），
        再读 latest checkpoint 取 turn/预算/position 提示；账本查询在前，快照读取在后。
        """
        # ② 先跑权威账本校验链：未决调用与待审批一律反查调用账/审批账。
        query_pending = getattr(self, "list_pending_invocations", None)
        if callable(query_pending):
            unfinished = [
                {"run_id": call["run_id"], "call_id": call["call_id"],
                 "name": call["name"], "state": call["state"]}
                for call in query_pending(session_id, _BLOCKING_INVOCATION_STATES,
                                          task_id=task_id)
            ]
        else:
            # 兼容旧桩：无按状态查方法时，未决清单留空，状态决策只依赖审批账。
            unfinished = []
        pending_approvals = self._pending_approvals_for_resume(session_id, task_id=task_id)

        # ③ 再读 latest checkpoint，只作 turn/budget/position 冗余提示。
        latest = self.latest_checkpoint_for_resume(session_id, task_id=task_id)
        if latest is None:
            return None
        state = latest["state"]

        if unfinished:
            status = "needs_reconciliation"
        elif pending_approvals:
            status = "waiting_approval"
        else:
            status = "resumable"

        turn = state.get("turn")
        turn = turn if isinstance(turn, int) and turn >= 0 else None
        return {
            "status": status,
            "run_id": latest["run_id"],
            "version": latest["version"],
            "turn": turn,
            "position": state["message_position"],
            "message_count": latest["message_count"],
            "position_clamped": latest["position_clamped"],
            "budget": self._resume_budget(state.get("budget")),
            "unfinished_calls": unfinished,
            "pending_approvals": pending_approvals,
            "run_status": state.get("run_status", ""),
            "error_kind": state.get("error_kind", ""),
            "error": state.get("error", ""),
            "checkpoint": latest,
        }
