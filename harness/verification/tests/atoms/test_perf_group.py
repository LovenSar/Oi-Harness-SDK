"""Performance-group atoms: pagination slice equivalence, pending-call equivalence.

确定性指标驱动：分页比对用切片等价，待定查询比对两个实现的结果集；不使用
wall time 阈值。存储用真实 SQLite（tmp_path），不打桩事务边界。
"""
from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from uuid import uuid4

import pytest

from fake_kit import FakeModel, FakeTool, MemoryJournal, assistant
from oi_core.contracts import RuntimeEvent
from oi_core.engine.adapters import RuntimeHooks
from oi_core.engine.runtime import AgentRuntime
from oi_core.extensions.hooks import HookRegistration
from oi_core.storage import SQLiteRuntimeStore


def _runtime(journal: MemoryJournal, batch_size: int = 1) -> AgentRuntime:
    return AgentRuntime(
        model=FakeModel([assistant("ok")]),
        tools=FakeTool(),
        messages=[{"role": "user", "content": "hi"}],
        journal=journal,
        event_batch_size=batch_size,
    )


@pytest.fixture
def path(tmp_path):
    return tmp_path / "perf.sqlite3"


@pytest.fixture
def store(path):
    db = SQLiteRuntimeStore(path)
    yield db
    db.close()


def _seed_messages(store, session: str, count: int) -> list[dict]:
    store.create_session(session, {"workspace": "/tmp"})
    messages = [{"role": "user", "content": f"m{i}"} for i in range(count)]
    store.append_messages(session, messages)
    return store.load_messages(session)


# ── C1：分页读取与全量切片等价 ────────────────────────────────────────────────


def test_pagination_matches_full_slice(store):
    """load_messages(after=X, limit=N) 必须等于全量结果的对应切片。"""
    full = _seed_messages(store, "s1", 20)

    # 单页分段拼接
    page_size = 7
    assembled: list[dict] = []
    after: int | None = None
    while True:
        page = store.load_messages("s1", after=after, limit=page_size)
        if not page:
            break
        assembled.extend(page)
        after = full.index(page[-1])
    assert assembled == full

    # 定点切片等价
    for after in (0, 3, 10, 19):
        for limit in (1, 5, 100):
            page = store.load_messages("s1", after=after, limit=limit)
            assert page == full[after + 1: after + 1 + limit]


def test_pagination_default_matches_full(store):
    """不传 after/limit 时行为与全量装载一致。"""
    full = _seed_messages(store, "s1", 12)
    assert store.load_messages("s1") == full


def test_pagination_rejects_bad_bounds(store):
    _seed_messages(store, "s1", 5)
    with pytest.raises(ValueError):
        store.load_messages("s1", after=-1)
    with pytest.raises(ValueError):
        store.load_messages("s1", limit=0)


def test_tail_matches_the_full_slice(store):
    """load_messages(last=N) 必须等于全量结果的尾部切片。"""
    full = _seed_messages(store, "s1", 20)
    for last in (1, 5, 20, 40):
        assert store.load_messages("s1", last=last) == full[-last:]


def test_tail_after_keeps_the_ordinal_window(store):
    """last 与 after 同时给出时，取 after 之后的尾部 N 条。"""
    full = _seed_messages(store, "s1", 20)
    assert store.load_messages("s1", after=4, last=3) == full[17:20]


def test_tail_rejects_bad_bounds(store):
    _seed_messages(store, "s1", 5)
    with pytest.raises(ValueError):
        store.load_messages("s1", last=0)
    with pytest.raises(ValueError):
        store.load_messages("s1", last=-1)
    with pytest.raises(ValueError):
        store.load_messages("s1", last=2, limit=2)


# ── E3：按状态查与全遍历结果集等价 ───────────────────────────────────────────


def _insert_invocations(db, session: str, rows: list[dict]) -> None:
    """直接注入调用账行，覆盖各状态；测试夹具，绕过公开状态机。"""
    for row in rows:
        db.execute(
            """INSERT INTO tool_invocations
               (run_id, call_id, ordinal, turn_id, name, arguments_json,
                domain, domain_operation_id, state, result_json)
               VALUES (?, ?, ?, ?, ?, ?, '', '', ?, ?)""",
            (row["run_id"], row["call_id"], row["ordinal"], "t1", row["name"],
             json.dumps(row["arguments"]), row["state"],
             json.dumps(row["result"])))


def test_pending_query_matches_full_traversal(store):
    from adapters.ctf.ctf_journal import CTFRunJournal

    store.create_session("s1", {"workspace": "/tmp"})
    store.begin_run("s1", "r1")
    store.finish_run("s1", "r1", "completed", {})
    store.begin_run("s1", "r2")
    store.finish_run("s1", "r2", "completed", {})
    rows = [
        {"run_id": "r1", "call_id": "u1", "ordinal": 0, "name": "bash",
         "arguments": {"a": 1}, "state": "unknown", "result": {"status": "unknown"}},
        {"run_id": "r1", "call_id": "u2", "ordinal": 1, "name": "read",
         "arguments": {"a": 2}, "state": "unknown_result_committed",
         "result": {"status": "unknown_result_committed"}},
        {"run_id": "r1", "call_id": "x1", "ordinal": 2, "name": "bash",
         "arguments": {"a": 3}, "state": "executed", "result": {"status": "done"}},
        {"run_id": "r2", "call_id": "u3", "ordinal": 0, "name": "scan",
         "arguments": {"a": 4}, "state": "unknown", "result": {"status": "unknown"}},
        {"run_id": "r2", "call_id": "x2", "ordinal": 1, "name": "scan",
         "arguments": {"a": 5}, "state": "not_started", "result": {"status": "blocked"}},
    ]
    _insert_invocations(store._db, "s1", rows)

    pending = CTFRunJournal._pending_calls(store, "s1")
    got = {(item["run_id"], item["call_id"]) for item in pending}

    # 手工全遍历口径：与旧实现相同的状态集合。
    expected = {("r1", "u1"), ("r1", "u2"), ("r2", "u3")}
    assert got == expected

    # 逐字段与全遍历回退口径对齐。
    for item in pending:
        ref = next(r for r in rows if r["run_id"] == item["run_id"]
                   and r["call_id"] == item["call_id"])
        assert item["tool_name"] == ref["name"]
        assert item["arguments"] == ref["arguments"]


def test_store_batch_events_contiguous(tmp_path):
    """存储层批量插入：单事务分配连续 sequence，无空洞、不重复。"""
    store = SQLiteRuntimeStore(tmp_path / "batch.sqlite3")
    try:
        store.create_session("s1", {"workspace": "/tmp"})
        store.begin_run("s1", "r1")
        events = [
            RuntimeEvent(event_id=f"e{i}", session_id="s1", run_id="r1",
                         turn_id="", sequence=0, kind="model_started", payload={"i": i})
            for i in range(5)
        ]
        persisted = store.append_events(events)
        seqs = [e.sequence for e in persisted]
        # begin_run 同事务先写 run_started（seq 1），批量事件从 2 起连续。
        assert seqs == [2, 3, 4, 5, 6]
        rows = store.list_events("s1")
        assert [r["sequence"] for r in rows] == [1, 2, 3, 4, 5, 6]
    finally:
        store.close()


# ── B1/B2：事件批量、序列连续、关键直写与失败降级 ──────────────────────────────


def test_concurrent_event_sequence_is_unique_without_journal():
    events = []
    barrier = threading.Barrier(4)
    runtime = AgentRuntime(FakeModel([assistant()]), FakeTool(), [],
                           hooks=RuntimeHooks(on_event=events.append))

    def event_id():
        barrier.wait(timeout=3)
        return str(uuid4())

    runtime._uuid_factory = event_id
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(runtime.emit_event, "fixture_event", index=i) for i in range(4)]
        for future in futures:
            future.result()

    assert sorted(event.sequence for event in events) == [1, 2, 3, 4]


def test_default_batch_size_writes_one_per_event():
    """默认 batch_size=1：逐条落库，sequence 从 1 起连续，与现状逐字节等价。"""
    journal = MemoryJournal()
    rt = _runtime(journal)
    rt._emit("model_started", turn=1)
    rt._emit("model_completed", turn=1)
    rt._emit("run_summary", status="completed")

    assert [e.kind for e in journal.events] == ["model_started", "model_completed", "run_summary"]
    assert [e.sequence for e in journal.events] == [1, 2, 3]
    assert rt._dropped_events == 0


def test_buffered_noncritical_delivered_at_flush():
    """批量开启：非关键先入缓冲（末可见），关键事件先刷缓冲再直写。"""
    journal = MemoryJournal()
    rt = _runtime(journal, batch_size=3)
    rt._emit("model_started", turn=1)
    rt._emit("model_completed", turn=1)
    # 缓冲期间非关键尚未落库。
    assert journal.events == []
    # 关键事件触发缓冲 flush，随后直写关键事件。
    rt._emit("runtime_error", category="x")

    kinds = [e.kind for e in journal.events]
    assert kinds == ["model_started", "model_completed", "runtime_error"]
    assert [e.sequence for e in journal.events] == [1, 2, 3]


def test_critical_event_visible_immediately():
    """关键事件在 _emit 返回前已落库；hook 立即收到。"""
    journal = MemoryJournal()
    received: list[str] = []
    hooks = RuntimeHooks()
    hooks.register("on_event", HookRegistration("test", lambda e: received.append(e.kind)))
    rt = AgentRuntime(
        model=FakeModel([assistant("ok")]), tools=FakeTool(),
        messages=[{"role": "user", "content": "hi"}], journal=journal,
        hooks=hooks, event_batch_size=4,
    )
    rt._emit("runtime_error", category="x")

    assert any(e.kind == "runtime_error" for e in journal.events)
    assert received == ["runtime_error"]


def test_noncritical_buffer_failure_counts_without_journal_error():
    """批量 flush 失败：非关键整批丢弃计数，不污染 _journal_error。"""
    journal = MemoryJournal(fail_on="append_events")
    rt = _runtime(journal, batch_size=3)
    rt._emit("model_started", turn=1)
    rt._emit("model_completed", turn=1)
    rt._flush_event_buffer()

    assert rt._dropped_events == 2
    assert rt._journal_error == ""
    assert journal.events == []


def test_critical_write_failure_sets_journal_error():
    """关键事件直写失败按 fail-closed 记入 _journal_error。"""
    journal = MemoryJournal(fail_on="append_event")
    rt = _runtime(journal)
    rt._emit("runtime_error", category="x")

    assert rt._journal_error != ""
    assert journal.events == []


def test_batch_reduces_write_round_trips():
    """确定性计数：批量开启后落库事务轮次（append_events 调用）显著少于事件数。"""
    # 默认逐条：4 个事件对应 4 次逐条写。
    single = MemoryJournal()
    rt_single = _runtime(single, batch_size=1)
    for _ in range(4):
        rt_single._emit("model_started")
    assert single.append_event_calls == 4
    assert single.append_events_calls == 0

    # 批量开启：4 个非关键事件合并为 1 次批量写。
    grouped = MemoryJournal()
    rt_grouped = _runtime(grouped, batch_size=4)
    for _ in range(4):
        rt_grouped._emit("model_started")
    rt_grouped._flush_event_buffer()
    assert grouped.append_events_calls == 1
    assert grouped.append_event_calls == 0


def test_sequence_contiguous_after_mixed_batch():
    """混合批量：多次 flush 后库内 sequence 单调、无空洞、不重复。"""
    journal = MemoryJournal()
    rt = _runtime(journal, batch_size=2)
    for kind in ("model_started", "tool_started", "tool_completed", "model_completed"):
        rt._emit(kind)
    rt._flush_event_buffer()

    seqs = [e.sequence for e in journal.events]
    assert seqs == sorted(seqs)
    assert len(seqs) == len(set(seqs))
    assert seqs == list(range(1, len(seqs) + 1))


def test_history_not_mutated_by_estimate_or_assembly():
    """估算与装配不得改写运行时历史；运行后初始条目内容保持快照一致。"""
    from oi_core.engine import adapters

    initial = [{"role": "user", "content": "hi"}] + [
        {"role": "assistant", "content": f"m{i}"} for i in range(20)
    ]
    snapshot = deepcopy(initial)
    rt = AgentRuntime(
        model=FakeModel([assistant("done")]), tools=FakeTool(),
        messages=[dict(m) for m in initial], context_window_tokens=128000,
    )
    adapters.enable_deepcopy_stats()
    adapters.reset_deepcopy_stats()
    try:
        rt.run()
        assert rt.messages[:len(initial)] == snapshot
        # 确定性计数器可读（次数 + 字节量），不依赖 wall time。
        stats = adapters.get_deepcopy_stats()
        assert stats["calls"] >= 1
        assert stats["bytes"] >= 0
    finally:
        adapters.disable_deepcopy_stats()
        adapters.reset_deepcopy_stats()
