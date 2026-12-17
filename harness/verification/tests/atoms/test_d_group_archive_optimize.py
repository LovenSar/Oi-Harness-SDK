"""D1/D2 atoms: reversible cold-data archive, conservative boundaries, optimize.

Real SQLite in tmp_path. Archive is a move: counts are checked inside one
transaction before hot rows are deleted; restore copies values byte-for-byte.
"""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from adapters.ctf.ctf_journal import CTFRunJournal, CTFJournalError
from oi_core.contracts import ModelResponse, ToolCall, ToolResult
from oi_core.storage import SQLiteRuntimeStore


def _seed_store(path, session: str = "s1", run: str = "r1", call_id: str = "c1",
                history: list[str] | None = None):
    """One finished committed run plus optional idle-history messages."""
    store = SQLiteRuntimeStore(path)
    store.create_session(session, {"workspace": "/tmp"})
    store.begin_run(session, run, [{"role": "user", "content": "hi"}])
    call = ToolCall(call_id, "bash", {"command": "true"})
    store.commit_model_response(
        session, run, "t1",
        ModelResponse(text="a", tool_calls=(call,), history_items=()))
    store.start_tool_calls(run, [call])
    result = ToolResult(call_id, "bash", "ok")
    store.finish_tool_call(run, result)
    store.commit_tool_results(
        session, run, [result], [{"role": "user", "content": "[tool result] ok"}])
    store.finish_run(session, run, "completed", {"ok": True})
    for text in history or []:
        store.append_messages(session, [{"role": "user", "content": text}])
    return store


def _count(store: SQLiteRuntimeStore, table: str) -> int:
    with store._lock:
        return store._db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _all_rows(store: SQLiteRuntimeStore, table: str) -> list[tuple]:
    with store._lock:
        rows = store._db.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
    return [tuple(row) for row in rows]


def _digest(store: SQLiteRuntimeStore, run_id: str) -> str:
    return CTFRunJournal._run_applied_digest(store.list_tool_invocations(run_id))


def test_dry_run_plans_without_writing(tmp_path):
    store = _seed_store(tmp_path / "r.sqlite3", history=["m1", "m2", "m3"])
    before = _count(store, "messages")
    plan = store.archive_cold_data("s1", before_ordinal=10, dry_run=True)
    assert plan["dry_run"] is True
    assert _count(store, "messages") == before
    assert _count(store, "messages_archive") == 0
    assert plan["plans"]["messages"]["candidate"] >= 0
    store.close()


def test_message_archive_then_restore_byte_identical(tmp_path):
    store = _seed_store(tmp_path / "r.sqlite3", history=["m1", "m2", "m3", "m4"])
    store.save_checkpoint("s1", "r1", {
        "message_position": _count(store, "messages"),
        "unfinished_calls": [], "pending_approvals": [], "subtask_refs": [],
        "budget": {},
    })
    before_rows = _all_rows(store, "messages")
    before_resume = store.load_messages_for_resume("s1")

    plan = store.archive_cold_data("s1", before_ordinal=3, dry_run=False)
    archived = plan["archived"]["messages"]
    assert archived >= 1
    assert _count(store, "messages") == len(before_rows) - archived
    assert _count(store, "messages_archive") == archived

    restored = store.restore_archive("messages")
    assert restored == archived
    assert _all_rows(store, "messages") == before_rows
    assert store.load_messages_for_resume("s1") == before_resume
    store.close()


def test_events_archive_requires_d3_marker(tmp_path):
    store = _seed_store(tmp_path / "r.sqlite3")
    invocation = store.get_tool_invocation("r1", "c1")
    result_hash = CTFRunJournal._result_sha256(invocation["result"])
    store.append_run_event(
        "s1", "r1", CTFRunJournal.RESULTS_APPLIED_EVENT,
        {"call_ids": ["c1"], "result_sha256": {"c1": result_hash}})

    no_marker = store.archive_cold_data("s1", kinds=["events"], dry_run=True)
    assert no_marker["plans"]["events"]["candidate"] == 0
    assert any(item["kind"] == "events" for item in no_marker["rejected"])

    store.upsert_domain_results_marker("r1", 1, _digest(store, "r1"))
    with_marker = store.archive_cold_data("s1", kinds=["events"], dry_run=True)
    # 带 D3 标记后可归档的事件：run_started、run_finished、结果应用事件共 3 条。
    assert with_marker["plans"]["events"]["candidate"] == 3
    store.close()


def test_messages_need_explicit_ordinal_boundary(tmp_path):
    store = _seed_store(tmp_path / "r.sqlite3", history=["m1", "m2", "m3"])
    plan = store.archive_cold_data("s1", dry_run=True)
    assert plan["plans"]["messages"]["candidate"] == 0
    assert plan["boundary"]["safe_ordinal"] is None
    store.close()


def test_invocations_archive_only_committed_with_marker(tmp_path):
    store = _seed_store(tmp_path / "r.sqlite3")
    no_marker = store.archive_cold_data("s1", kinds=["tool_invocations"], dry_run=True)
    assert no_marker["plans"]["tool_invocations"]["candidate"] == 0
    store.upsert_domain_results_marker("r1", 1, _digest(store, "r1"))
    marked = store.archive_cold_data("s1", kinds=["tool_invocations"], dry_run=True)
    assert marked["plans"]["tool_invocations"]["candidate"] == 1
    store.close()


def test_invocations_archive_only_moves_requested_session(tmp_path):
    path = tmp_path / "r.sqlite3"
    _seed_store(path, session="s1", run="r1").close()
    store = _seed_store(path, session="s2", run="r2")
    try:
        for run_id in ("r1", "r2"):
            store.upsert_domain_results_marker(run_id, 1, _digest(store, run_id))
        kinds = ["tool_invocations"]
        plan = store.archive_cold_data("s1", kinds=kinds, dry_run=True)
        assert plan["plans"]["tool_invocations"]["candidate"] == 1
        actual = store.archive_cold_data("s1", kinds=kinds, dry_run=False)
        assert actual["archived"]["tool_invocations"] == 1
        assert [row[:2] for row in _all_rows(store, "tool_invocations")] == [("r2", "c1")]
        assert [row[:2] for row in _all_rows(store, "tool_invocations_archive")] == [("r1", "c1")]
    finally:
        store.close()


def test_invocation_argument_parse_status_survives_archive_restore(tmp_path):
    store = _seed_store(tmp_path / "r.sqlite3")
    try:
        store._db.execute(
            "UPDATE tool_invocations SET arguments_parse_status='error' "
            "WHERE run_id='r1' AND call_id='c1'")
        store.upsert_domain_results_marker("r1", 1, _digest(store, "r1"))

        archived = store.archive_cold_data(
            "s1", kinds=["tool_invocations"], dry_run=False)

        assert archived["archived"]["tool_invocations"] == 1
        assert store._db.execute(
            "SELECT arguments_parse_status FROM tool_invocations_archive "
            "WHERE run_id='r1' AND call_id='c1'").fetchone()[0] == "error"
        assert store.restore_archive("tool_invocations") == 1
        assert store.get_tool_invocation("r1", "c1")[
            "arguments_parse_status"] == "error"
    finally:
        store.close()


def test_optimize_records_deterministic_metrics(tmp_path):
    store = _seed_store(tmp_path / "r.sqlite3")
    metrics = store.optimize_store()
    assert metrics["before"]["page_count"] >= 0
    assert metrics["after"]["page_count"] >= 0
    assert metrics["before"]["freelist_count"] >= 0
    assert metrics["analyze"] is False
    store.close()


def test_restore_keeps_archive_copy_of_rows_already_present_in_hot_messages(tmp_path):
    """任务2：messages 部分行热表已存在时跳过回填，归档副本保留；只清本次恢复的 N-M 行。"""
    store = _seed_store(tmp_path / "r.sqlite3", history=["m1", "m2", "m3", "m4"])
    store.save_checkpoint("s1", "r1", {
        "message_position": _count(store, "messages"),
        "unfinished_calls": [], "pending_approvals": [], "subtask_refs": [],
        "budget": {},
    })
    plan = store.archive_cold_data("s1", before_ordinal=3, dry_run=False)
    archived = plan["archived"]["messages"]
    assert archived >= 2

    archive_rows = _all_rows(store, "messages_archive")
    assert len(archive_rows) == archived
    # 模拟热表已存在其中 1 行：把第一条归档副本按同主键直接插回热表。
    overlap = archive_rows[0]
    with store._lock:
        store._db.execute(
            "INSERT INTO messages (session_id, ordinal, run_id, source, "
            "message_json, created_at) VALUES (?, ?, ?, ?, ?, ?)", overlap[:6])

    restored = store.restore_archive("messages")
    # N=archived，M=1 跳过；返回 N-M，归档表只留被跳过的那 1 行。
    assert restored == archived - 1
    assert _count(store, "messages_archive") == 1
    remaining = _all_rows(store, "messages_archive")
    assert tuple(remaining[0][:6]) == tuple(overlap[:6])
    store.close()


def test_restore_keeps_archive_copy_of_rows_already_present_in_hot_events(tmp_path):
    """任务2：events 部分重叠时跳过行归档副本保留；已恢复行按主键清出归档表。"""
    store = _seed_store(tmp_path / "r.sqlite3")
    invocation = store.get_tool_invocation("r1", "c1")
    result_hash = CTFRunJournal._result_sha256(invocation["result"])
    store.append_run_event(
        "s1", "r1", CTFRunJournal.RESULTS_APPLIED_EVENT,
        {"call_ids": ["c1"], "result_sha256": {"c1": result_hash}})
    store.upsert_domain_results_marker("r1", 1, _digest(store, "r1"))

    plan = store.archive_cold_data("s1", kinds=["events"], dry_run=False)
    assert plan["archived"]["events"] == 3
    archive_rows = _all_rows(store, "events_archive")
    assert len(archive_rows) == 3
    # 热表已存在同主键事件：把归档副本插回热表，restore 应跳过它。
    overlap = archive_rows[0]
    with store._lock:
        store._db.execute(
            "INSERT INTO events (session_id, sequence, event_id, run_id, turn_id, "
            "kind, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            overlap[:8])

    restored = store.restore_archive("events")
    # 3 条归档行中 1 条主键已在热表被跳过，其余 2 条回填，归档表只留跳过的 1 条。
    assert restored == 2
    assert _count(store, "events_archive") == 1
    store.close()


def test_consecutive_archives_in_same_clock_tick_do_not_collide(tmp_path):
    """同一时间刻度内的连续归档不能互相误判计数。

    原缺陷：归档计数用 ``SELECT COUNT(*) ... WHERE archived_at=?`` 核对。``archived_at``
    是秒级浮点时间戳，Windows 上 ``time.time()`` 分辨率约 15ms，同一刻度内的两次
    归档共用同一时间戳，第二次会把上一次的行也数进来，误报「计数不符」并回滚整笔
    事务。修法：改用 ``total_changes`` 增量核对本次写入条数。

    这里把归档模块的 ``time.time`` 钉成同一值，强制复现「同一刻度」这一前提，
    否则要靠真实时钟碰运气，测不出来。
    """
    store = _seed_store(tmp_path / "r.sqlite3", history=["m1", "m2", "m3", "m4"])
    store.save_checkpoint("s1", "r1", {
        "message_position": _count(store, "messages"),
        "unfinished_calls": [], "pending_approvals": [], "subtask_refs": [],
        "budget": {},
    })
    try:
        with patch("oi_core.storage.archive.time.time", return_value=1000.0):
            first = store.archive_cold_data("s1", before_ordinal=3, dry_run=False)
            assert first["archived"]["messages"] >= 1
            # 同一时间戳下第二次归档：计数必须各自独立，不能把上一次的行算进来。
            second = store.archive_cold_data("s1", before_ordinal=5, dry_run=False)
        assert second["archived"]["messages"] >= 1
        assert _count(store, "messages_archive") == (
            first["archived"]["messages"] + second["archived"]["messages"])
    finally:
        store.close()


def test_archive_and_restore_events_roundtrip(tmp_path):
    store = _seed_store(tmp_path / "r.sqlite3")
    invocation = store.get_tool_invocation("r1", "c1")
    result_hash = CTFRunJournal._result_sha256(invocation["result"])
    store.append_run_event(
        "s1", "r1", CTFRunJournal.RESULTS_APPLIED_EVENT,
        {"call_ids": ["c1"], "result_sha256": {"c1": result_hash}})
    store.upsert_domain_results_marker("r1", 1, _digest(store, "r1"))

    plan = store.archive_cold_data("s1", kinds=["events"], dry_run=False)
    assert plan["archived"]["events"] == 3
    assert _count(store, "events") == 0
    assert _count(store, "events_archive") == 3
    restored = store.restore_archive("events")
    assert restored == 3
    assert _count(store, "events") == 3
    store.close()


def test_combined_events_invocations_archive_restart_passes_without_reconciliation(tmp_path):
    """A5：events+invocations 归档后重启，invocations 回填热表使 D3 标记命中短路，
    组合场景不误判 needs_reconciliation。"""
    store = _seed_store(tmp_path / "r.sqlite3")
    invocation = store.get_tool_invocation("r1", "c1")
    result_hash = CTFRunJournal._result_sha256(invocation["result"])
    store.append_run_event(
        "s1", "r1", CTFRunJournal.RESULTS_APPLIED_EVENT,
        {"call_ids": ["c1"], "result_sha256": {"c1": result_hash}})
    digest = _digest(store, "r1")
    store.upsert_domain_results_marker("r1", 1, digest)
    store.save_checkpoint("s1", "r1", {
        "turn": 1, "budget": {},
        "unfinished_calls": [], "pending_approvals": [], "subtask_refs": [],
    })

    plan = store.archive_cold_data(
        "s1", kinds=["events", "tool_invocations"], dry_run=False)
    assert plan["archived"]["events"] == 3
    assert plan["archived"]["tool_invocations"] == 1
    # 调用明细按需回填热表；事件留在归档表，由 D3 物化标记替代替换链扫描。
    assert store.restore_archive("tool_invocations") == 1
    # 已回填的 1 行从调用归档表清出；本场景无热表重叠行，归档调用表应为空。
    assert _count(store, "tool_invocations_archive") == 0
    assert _count(store, "events") == 0
    assert _count(store, "events_archive") == 3

    # 模拟重启：重开连接，先跑中断恢复，再跑结果应用物化校验链。
    store.close()
    store = SQLiteRuntimeStore(tmp_path / "r.sqlite3")
    store.recover_interrupted("s1")
    # 重开后热表事件仍为空：事件未被 restore 回填，替换链只能靠标记短路。
    assert _count(store, "events") == 0
    CTFRunJournal._require_domain_results_applied(store, "s1")

    # 标记命中短路：热表调用摘要与标记 digest 一致，标记未被回退扫描改写。
    assert store.get_domain_results_marker("r1")["digest"] == digest
    restored_inv = store.get_tool_invocation("r1", "c1")
    assert CTFRunJournal._result_sha256(restored_inv["result"]) == result_hash

    # 已知边界（非生产链回读）：生产校验链的 list_events 只读热表 events，不读
    # events_archive；下面这条手工 SELECT 仅证明归档副本载荷在搬运后未损坏，
    # 不代表生产 _require_domain_results_applied 会回读归档事件做校验。
    archived_event = store._db.execute(
        "SELECT payload_json FROM events_archive WHERE run_id=? AND kind=?",
        ("r1", CTFRunJournal.RESULTS_APPLIED_EVENT)).fetchone()
    assert archived_event is not None
    payload = json.loads(archived_event["payload_json"])
    assert payload["call_ids"] == ["c1"]
    assert payload["result_sha256"]["c1"] == result_hash

    # 组合场景不误判 needs_reconciliation：调用账/审批账无未决项，计划可续跑。
    resume_plan = store.build_resume_plan("s1")
    assert resume_plan is not None
    assert resume_plan["status"] == "resumable"
    store.close()


def test_archived_combo_without_marker_fails_closed_after_restart(tmp_path):
    """A5 反向对照：同一归档组合布局、热表调用回填但标记缺失时，回退扫描读不到热表
    事件，必须 fail-closed 报错；由此反证上一用例通过来自标记短路，而非扫描宽容。"""
    store = _seed_store(tmp_path / "r.sqlite3")
    invocation = store.get_tool_invocation("r1", "c1")
    result_hash = CTFRunJournal._result_sha256(invocation["result"])
    store.append_run_event(
        "s1", "r1", CTFRunJournal.RESULTS_APPLIED_EVENT,
        {"call_ids": ["c1"], "result_sha256": {"c1": result_hash}})
    digest = _digest(store, "r1")
    store.upsert_domain_results_marker("r1", 1, digest)

    store.archive_cold_data(
        "s1", kinds=["events", "tool_invocations"], dry_run=False)
    assert store.restore_archive("tool_invocations") == 1
    # 重开前抹掉物化标记：模拟标记缺失，强制校验链回退全量事件扫描。
    store.close()
    store = SQLiteRuntimeStore(tmp_path / "r.sqlite3")
    store.recover_interrupted("s1")
    store._db.execute("DELETE FROM run_domain_results_applied WHERE run_id=?", ("r1",))
    assert _count(store, "events") == 0
    with pytest.raises(CTFJournalError):
        CTFRunJournal._require_domain_results_applied(store, "s1")
    store.close()


def test_restore_limit_with_overlap_keeps_skipped_and_outside_rows(tmp_path):
    """任务4：limit 与热表重叠行同时出现——窗口内跳过行保留归档、窗口内可回填行清出，
    窗口外行未触碰；返回值只计本次实际回填行数。"""
    store = _seed_store(tmp_path / "r.sqlite3", history=["m1", "m2", "m3", "m4"])
    store.save_checkpoint("s1", "r1", {
        "message_position": _count(store, "messages"),
        "unfinished_calls": [], "pending_approvals": [], "subtask_refs": [],
        "budget": {},
    })
    plan = store.archive_cold_data("s1", before_ordinal=5, dry_run=False)
    archived = plan["archived"]["messages"]
    assert archived == 5

    archive_rows = _all_rows(store, "messages_archive")
    by_ordinal = {row[1]: row for row in archive_rows}
    assert set(by_ordinal) == {0, 1, 2, 3, 4}
    # 热表已存在 ordinal 0（落在 LIMIT=2 窗口内）：回填时跳过该行。
    overlap = by_ordinal[0]
    with store._lock:
        store._db.execute(
            "INSERT INTO messages (session_id, ordinal, run_id, source, "
            "message_json, created_at) VALUES (?, ?, ?, ?, ?, ?)", overlap[:6])

    restored = store.restore_archive("messages", limit=2)
    # 窗口 ordinal 0 跳过、ordinal 1 回填；ordinal 2/3/4 超出 LIMIT 未触碰。
    assert restored == 1
    remaining = {row[1] for row in _all_rows(store, "messages_archive")}
    assert remaining == {0, 2, 3, 4}
    # 热表：重叠行 ordinal 0 保留，回填行 ordinal 1 回到热表；窗口外行仍只在归档表；
    # ordinal 5 是工具结果消息，本就不在归档窗口内，留在热表。
    hot_ordinals = {row[1] for row in _all_rows(store, "messages")}
    assert hot_ordinals == {0, 1, 5}
    store.close()

    # 确定性排序：另一相同布局的新库，LIMIT=2 窗口仍取主键最小的 ordinal 0、1，
    # 归档剩余 2、3、4；窗口成员不依赖 rowid/存储布局。
    other = _seed_store(tmp_path / "other.sqlite3", history=["m1", "m2", "m3", "m4"])
    other.save_checkpoint("s1", "r1", {
        "message_position": _count(other, "messages"),
        "unfinished_calls": [], "pending_approvals": [], "subtask_refs": [],
        "budget": {},
    })
    other.archive_cold_data("s1", before_ordinal=5, dry_run=False)
    assert other.restore_archive("messages", limit=2) == 2
    assert {row[1] for row in _all_rows(other, "messages_archive")} == {2, 3, 4}
    assert {row[1] for row in _all_rows(other, "messages")} == {0, 1, 5}
    other.close()
