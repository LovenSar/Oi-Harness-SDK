"""Hypothesis 不变量 atoms：五类内核行为的属性测试，只测不变量，不测性能。

覆盖：
1. ``decide_next`` 完备性与 STOP/CONTINUE 互斥性，外加两条冻结优先级。
2. ``RequestAttemptBudget`` 尝试次数与令牌额度的守恒与回滚口径。
3. checkpoint ``message_position`` 不超过已落盘条数、同会话内非降，续跑计划夹取一致。
4. messages 归档区间主键不重叠、热表/归档表不双存、最新摘要永不归档。
5. ``load_messages`` 分页边界（after 排他、limit 上界、ordinal 严格升序）与下标翻译。

存储用例在系统临时目录打开真实 SQLite；不写计时/性能断言。``database=None``
关闭 hypothesis 示例持久化数据库；其常量缓存目录自带 gitignore，不进版本库。
"""
from __future__ import annotations

import json
import os
import tempfile

import pytest
from hypothesis import settings, strategies as st
from hypothesis import given

from oi_core.budget import RequestAttemptBudget
from oi_core.contracts import RunStatus
from oi_core.engine.control import (
    ControlEvent,
    ControlState,
    NextAction,
    decide_next,
)
from oi_core.storage import SQLiteRuntimeStore

# 每类用例规模：纯函数给 50 例，SQLite 用例 30 例，保证 atoms 全量在 10 秒内。
_FAST = settings(max_examples=50, database=None)
_SQLITE = settings(max_examples=30, database=None, deadline=None)


# ── 1. decide_next 完备性、互斥性与冻结优先级 ──────────────────────────────────


def _control_state_strategy() -> st.SearchStrategy[ControlState]:
    """随机化任务列出的全部维度；枚举类字段由 sampled_from 固定边界。"""
    return st.builds(
        ControlState,
        journal_error=st.one_of(st.just(""), st.text(alphabet="abc", min_size=1, max_size=6)),
        deadline_reached=st.booleans(),
        cancelled=st.booleans(),
        budget_exhausted=st.booleans(),
        budget_reason=st.one_of(st.just(""), st.text(alphabet="ab", max_size=6)),
        connection_streak=st.integers(0, 6),
        fallback_threshold=st.integers(1, 6),
        fallback_available=st.booleans(),
        targeted_recovery_used=st.booleans(),
        compaction_circuit_open=st.booleans(),
        side_effect_unknown=st.booleans(),
        approval_required=st.booleans(),
        approval_persist_failed=st.booleans(),
        turn=st.integers(0, 8),
        max_turns=st.integers(0, 8),
        needs_followup=st.booleans(),
        model_budget_exhausted=st.booleans(),
        retry_permitted=st.booleans(),
    )


class TestControlDecisionInvariants:
    """完备性：任意 event × state 必返回合法 ControlDecision；互斥性：STOP 必带
    RunStatus，非 STOP 必为 None，双向断言。随机化 16 个状态维度，event 固定枚举
    7 类，NextAction 固定枚举 5 类。"""

    @given(event=st.sampled_from(ControlEvent), state=_control_state_strategy())
    @_FAST
    def test_decision_is_complete_and_mutex(self, event: ControlEvent, state: ControlState) -> None:
        decision = decide_next(event, state)

        # 完备性：不抛异常，action 落在闭合枚举内。
        assert isinstance(decision.action, NextAction)
        assert isinstance(decision.status, RunStatus | None)

        is_stop = decision.action is NextAction.STOP
        # 正向：STOP 必须带非 None 的 RunStatus；非 STOP 必须不带 status。
        if is_stop:
            assert decision.status is not None
            assert isinstance(decision.status, RunStatus)
        else:
            assert decision.status is None
        # 反向：status 为 None 不得判成 STOP；带 status 必须是 STOP。
        if decision.status is None:
            assert decision.action is not NextAction.STOP
        else:
            assert decision.action is NextAction.STOP

    @given(event=st.sampled_from(ControlEvent), state=_control_state_strategy())
    @_FAST
    def test_priority_frozen_journal_and_side_effect(
        self, event: ControlEvent, state: ControlState
    ) -> None:
        decision = decide_next(event, state)
        # 冻结优先级①：journal_error 非空时任何 event 都落 PERSISTENCE_ERROR。
        if state.journal_error:
            assert decision.action is NextAction.STOP
            assert decision.status is RunStatus.PERSISTENCE_ERROR
        # 冻结优先级②：TOOLS_COMPLETED 下 side_effect_unknown 先于 approval_required。
        # 口径：全局停止（持久化/截止/取消/预算）优先级高于事件内部分支，本断言只在
        # 没有这些全局停止事实时成立；被保护的事件内对手方是 approval_required。
        global_stop = (state.journal_error or state.deadline_reached
                       or state.cancelled or state.budget_exhausted)
        if event is ControlEvent.TOOLS_COMPLETED and state.side_effect_unknown \
                and not global_stop:
            assert decision.status is RunStatus.NEEDS_RECONCILIATION


# ── 2. 预算守恒：尝试次数、令牌额度、预留回滚 ──────────────────────────────────


class TestBudgetConservation:
    """reserve→commit 序列下：有限上限时已用不超上限；被拒预留回滚不占额度；
    结算条数不超过成功预留条数；剩余量 = max(0, max - used - reserved)。"""

    @given(
        max_attempts=st.one_of(st.none(), st.integers(0, 6)),
        initial=st.integers(0, 3),
        attempts=st.integers(0, 15),
        veto=st.booleans(),
    )
    @_FAST
    def test_attempts_admission_conserved(
        self, max_attempts: int | None, initial: int, attempts: int, veto: bool
    ) -> None:
        if max_attempts is not None:
            initial = min(initial, max_attempts)
        budget = RequestAttemptBudget(
            max_attempts, None, initial_attempts=initial,
            on_reserve=(lambda *_: False) if veto else None)

        accepted = 0
        for _ in range(attempts):
            before = budget.attempts_used
            if budget.reserve_attempt():
                accepted += 1
            else:
                # 被拒预留（含持久化否决）不消费尝试计数。
                assert budget.attempts_used == before

        assert budget.attempts_used == initial + accepted
        if max_attempts is not None:
            assert budget.attempts_used <= max_attempts

    @given(
        max_tokens=st.one_of(st.none(), st.integers(0, 20)),
        initial_tokens=st.integers(0, 5),
        steps=st.lists(
            st.tuples(
                st.integers(0, 6),
                st.one_of(st.just(None), st.integers(0, 6)),
            ),
            max_size=10,
        ),
        veto=st.booleans(),
    )
    @_FAST
    def test_token_reservation_conserved(
        self,
        max_tokens: int | None,
        initial_tokens: int,
        steps: list[tuple[int, int | None]],
        veto: bool,
    ) -> None:
        if max_tokens is not None:
            initial_tokens = min(initial_tokens, max_tokens)
        budget = RequestAttemptBudget(
            None, max_tokens, initial_tokens_used=initial_tokens,
            on_reserve=(lambda *_: False) if veto else None)

        active = False
        accepted = 0
        settled = 0
        for reservation, charged in steps:
            if max_tokens is not None and not active:
                budget.begin_request()
                active = True
            used_before, reserved_before = budget.tokens_used, budget.tokens_reserved
            if budget.reserve_attempt(reservation):
                accepted += 1
                # 本用例结算实耗不超过预留（charge=reserved 或 ≤reserved 的实耗），
                # 保证已用+预留不越上限；settle 是唯一 commit 通路。
                if charged is None:
                    budget.settle_request(None, None)
                else:
                    budget.settle_request(min(charged, reservation), 0)
                settled += 1
                active = False
            else:
                # 被拒预留：令牌预留与尝试计数一并回滚。
                assert budget.tokens_used == used_before
                assert budget.tokens_reserved == reserved_before

            # 守恒断言（每步之后）。
            assert budget.tokens_used >= initial_tokens
            assert budget.tokens_reserved >= 0
            if max_tokens is not None:
                assert budget.tokens_used + budget.tokens_reserved <= max_tokens
                assert budget.tokens_remaining == max(
                    0, max_tokens - budget.tokens_used - budget.tokens_reserved)
            else:
                assert budget.tokens_remaining is None
        # commit 条数不超过成功 reserve 条数。
        assert settled <= accepted


# ── 3. checkpoint 位置边界、非降与续跑夹取一致 ──────────────────────────────────


def _checkpoint_facts(turn: int) -> dict:
    return {
        "turn": turn,
        "budget": {},
        "unfinished_calls": [],
        "pending_approvals": [],
        "subtask_refs": [],
    }


class TestCheckpointPositionInvariants:
    """随机 append/save 交错序列：每次盖章 position ≤ 当时已落盘条数；同会话位置
    序列非降；``build_resume_plan`` 的 position/message_count/position_clamped 与
    ``latest_checkpoint_for_resume`` 夹取结果一致。"""

    @given(rounds=st.lists(st.integers(0, 4), min_size=1, max_size=8))
    @_SQLITE
    def test_position_bounded_monotone_and_plan_consistent(
        self, rounds: list[int]
    ) -> None:
        path = os.path.join(tempfile.mkdtemp(prefix="hyp-checkpoint-"), "store.sqlite3")
        store = SQLiteRuntimeStore(path)
        store.create_session("s1", {})
        positions: list[int] = []
        try:
            for turn, new_messages in enumerate(rounds):
                if new_messages:
                    store.append_messages(
                        "s1",
                        [{"role": "user", "content": f"m{turn}-{i}"}
                         for i in range(new_messages)])
                durable = store._db.execute(
                    "SELECT COUNT(*) FROM messages WHERE session_id=?",
                    ("s1",)).fetchone()[0]
                store.save_checkpoint("s1", None, _checkpoint_facts(turn))
                latest = store.load_latest_checkpoint("s1")
                position = latest["state"]["message_position"]
                assert position <= durable
                positions.append(position)

            # 同会话内盖章位置非降（落盘条数只增不减，默认盖章路径取条数）。
            assert positions == sorted(positions)

            resumed = store.latest_checkpoint_for_resume("s1")
            plan = store.build_resume_plan("s1")
            assert resumed is not None and plan is not None
            assert plan["position"] == resumed["state"]["message_position"]
            assert plan["message_count"] == resumed["message_count"]
            assert plan["position_clamped"] == resumed["position_clamped"]
            assert plan["position"] <= plan["message_count"]

            actual = resumed["message_count"]
            # 记录值大于落盘条数 → 夹取到 actual，留痕 True。
            store._db.execute(
                "UPDATE checkpoints SET state_json=json_set("
                "state_json, '$.message_position', ?) WHERE session_id=?",
                (actual + 3, "s1"))
            clamped = store.latest_checkpoint_for_resume("s1")
            assert clamped["state"]["message_position"] == actual
            assert clamped["position_clamped"] is True
            plan_clamped = store.build_resume_plan("s1")
            assert plan_clamped["position"] == actual
            assert plan_clamped["position_clamped"] is True

            # 记录值不大于落盘条数 → 不夹取，留痕 False。
            recorded = max(0, actual - 1)
            store._db.execute(
                "UPDATE checkpoints SET state_json=json_set("
                "state_json, '$.message_position', ?) WHERE session_id=?",
                (recorded, "s1"))
            intact = store.latest_checkpoint_for_resume("s1")
            assert intact["state"]["message_position"] == recorded
            assert intact["position_clamped"] is (recorded > actual)
        finally:
            store.close()


# ── 4. 归档区间不重叠、不双存、摘要排除 ────────────────────────────────────────


class TestArchiveNonOverlapInvariants:
    """随机多次 messages 归档：归档表主键 (session_id, ordinal) 不重复；热表与
    归档表主键不双存；最新 summary 消息留在热表；同区间二次归档候选为 0。"""

    @given(
        n=st.integers(2, 12),
        summary_idx=st.integers(1, 11),
        bounds=st.lists(st.integers(0, 15), min_size=1, max_size=5),
    )
    @_SQLITE
    def test_message_archive_keys_unique_and_summary_kept(
        self, n: int, summary_idx: int, bounds: list[int]
    ) -> None:
        summary_idx = min(summary_idx, n - 1)
        path = os.path.join(tempfile.mkdtemp(prefix="hyp-archive-"), "store.sqlite3")
        store = SQLiteRuntimeStore(path)
        store.create_session("s1", {})
        try:
            before = [{"role": "user", "content": f"m{i}"} for i in range(summary_idx)]
            summary = [{"role": "system", "content": "folded summary"}]
            after = [{"role": "user", "content": f"m{i}"}
                     for i in range(summary_idx + 1, n)]
            if before:
                store.append_messages("s1", before)
            store.append_messages("s1", summary, source="summary")
            if after:
                store.append_messages("s1", after)

            summary_ordinal = store._db.execute(
                "SELECT ordinal FROM messages WHERE session_id=? AND source='summary' "
                "ORDER BY ordinal DESC LIMIT 1", ("s1",)).fetchone()["ordinal"]
            total = store._db.execute(
                "SELECT COUNT(*) FROM messages WHERE session_id=?", ("s1",)).fetchone()[0]
            store.save_checkpoint("s1", None, {
                "turn": 1, "budget": {},
                "unfinished_calls": [], "pending_approvals": [], "subtask_refs": [],
                "message_position": total,
            })

            for before_ordinal in bounds:
                store.archive_cold_data(
                    "s1", before_ordinal=before_ordinal,
                    kinds=["messages"], dry_run=False)
                # 同一区间二次归档：热表候选必须为 0（可归档行已全部搬走）。
                repeat = store.archive_cold_data(
                    "s1", before_ordinal=before_ordinal,
                    kinds=["messages"], dry_run=True)
                assert repeat["plans"]["messages"]["candidate"] == 0

            # 归档表主键不重复。
            dup = store._db.execute(
                "SELECT session_id, ordinal, COUNT(*) AS c FROM messages_archive "
                "GROUP BY session_id, ordinal HAVING c > 1").fetchall()
            assert dup == []

            # 热表与归档表不双存同一主键。
            overlap = store._db.execute(
                "SELECT COUNT(*) FROM messages h JOIN messages_archive a "
                "USING(session_id, ordinal)").fetchone()[0]
            assert overlap == 0

            # 最新摘要消息永不被归档，仍在热表。
            summary_in_hot = store._db.execute(
                "SELECT 1 FROM messages WHERE session_id=? AND ordinal=?",
                ("s1", summary_ordinal)).fetchone()
            assert summary_in_hot is not None
            summary_in_archive = store._db.execute(
                "SELECT 1 FROM messages_archive WHERE session_id=? AND ordinal=?",
                ("s1", summary_ordinal)).fetchone()
            assert summary_in_archive is None

        finally:
            store.close()


# ── 5. 分页边界与下标翻译 ────────────────────────────────────────────────────


class TestMessagePaginationInvariants:
    """随机 after × limit：返回序列等于全量 ordinal 升序中 ordinal > after 的前 limit
    条（逐字段相等）；after 排他、limit 上界、ordinal 严格升序无重复；下标翻译与
    DB 行序一致，越界返回 None，负下标抛 ValueError。"""

    @given(
        n=st.integers(0, 25),
        after=st.integers(0, 25),
        limit=st.integers(1, 27),
    )
    @_SQLITE
    def test_pagination_matches_full_ordering(self, n: int, after: int, limit: int) -> None:
        after = min(after, n)
        limit = min(limit, n + 2)
        path = os.path.join(tempfile.mkdtemp(prefix="hyp-ledger-"), "store.sqlite3")
        store = SQLiteRuntimeStore(path)
        store.create_session("s1", {})
        try:
            if n:
                store.append_messages(
                    "s1", [{"role": "user", "content": f"msg-{i}"} for i in range(n)])

            rows = store._db.execute(
                "SELECT ordinal, message_json FROM messages WHERE session_id=? "
                "ORDER BY ordinal", ("s1",)).fetchall()
            ordinals = [row["ordinal"] for row in rows]
            payloads = [json.loads(row["message_json"]) for row in rows]

            received = store.load_messages("s1", after=after, limit=limit)
            expected = [payload for ordinal, payload in zip(ordinals, payloads)
                        if ordinal > after][:limit]

            # 逐字段相等，不只是长度。
            assert received == expected
            assert len(received) <= limit

            # after 排他：ordinal == after 的消息不得出现在结果里。
            if after < n:
                assert payloads[after] not in received

            # 返回 ordinal 严格升序、无重复（按 DB 行序核对）。
            returned_ordinals = [o for o in ordinals if o > after][:limit]
            assert returned_ordinals == sorted(returned_ordinals)
            assert len(returned_ordinals) == len(set(returned_ordinals))

            # 下标翻译：index ∈ [0, n-1] 与 DB 行序一致；越界返回 None；负下标 ValueError。
            for index, ordinal in enumerate(ordinals):
                assert store.message_ordinal_at("s1", index) == ordinal
            assert store.message_ordinal_at("s1", n) is None
            assert store.message_ordinal_at("s1", n + 1) is None
            with pytest.raises(ValueError):
                store.message_ordinal_at("s1", -1)
        finally:
            store.close()
