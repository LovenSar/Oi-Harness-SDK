"""C2 atoms: summary message persistence and the restart load contract.

Locks: a folded summary lands as one source='summary' message carrying its
folded range; resume loads the summary plus everything after that range while
the original history stays auditable via load_messages; an out-of-range end
is clamped and marked; persistence failure never stops the run.
"""
from __future__ import annotations

import pytest

from oi_core.context import SUMMARY_PREFIX
from oi_core.engine.runtime import AgentRuntime
from oi_core.storage import SQLiteRuntimeStore
from fake_kit import FakeModel, FakeTool, MemoryJournal, assistant


def _open_store(tmp_path):
    db = SQLiteRuntimeStore(tmp_path / "store.sqlite3")
    db.create_session("s1", {"workspace": "/tmp"})
    db.begin_run("s1", "r1", [{"role": "user", "content": "initial"}])
    return db


def _append(db, content: str, *, source: str = "runtime", scope=None) -> None:
    message: dict[str, object] = {"role": "assistant", "content": content}
    if scope is not None:
        message["_summary_scope"] = scope
    db.append_messages("s1", [message], run_id="r1", source=source)


def test_resume_loads_summary_and_after_range_original_stays_auditable(tmp_path):
    """摘要 + 区间之后；load_messages 全量保留原文供审计。"""
    db = _open_store(tmp_path)
    try:
        for index in range(1, 5):
            _append(db, f"m{index}")
        _append(db, SUMMARY_PREFIX + " 早期要点", source="summary",
                scope={"start": 0, "end": 2})
        _append(db, "m6")

        resumed = db.load_messages_for_resume("s1")
        resumed_contents = [m["content"] for m in resumed]
        assert SUMMARY_PREFIX + " 早期要点" in resumed_contents
        assert "m3" in resumed_contents and "m4" in resumed_contents and "m6" in resumed_contents
        assert "m1" not in resumed_contents and "m2" not in resumed_contents

        audit = db.load_messages("s1")
        audit_contents = [m["content"] for m in audit]
        assert "m1" in audit_contents and "m2" in audit_contents
    finally:
        db.close()


def test_resume_without_summary_is_full_load(tmp_path):
    """没有摘要消息时，resume 口径等同今天的全量装载。"""
    db = _open_store(tmp_path)
    try:
        _append(db, "m1")
        _append(db, "m2")
        assert db.load_messages_for_resume("s1") == db.load_messages("s1")
    finally:
        db.close()


def test_resume_clamps_out_of_range_end_and_marks_it(tmp_path):
    """scope.end 超过实际最大 ordinal 时夹取，并在摘要消息上留痕 clamped。"""
    db = _open_store(tmp_path)
    try:
        _append(db, "m1")
        _append(db, "m2")
        _append(db, SUMMARY_PREFIX + " 早期要点", source="summary",
                scope={"start": 0, "end": 99})

        resumed = db.load_messages_for_resume("s1")
        assert len(resumed) == 1
        summary = resumed[0]
        assert summary["content"] == SUMMARY_PREFIX + " 早期要点"
        assert summary["_summary_scope"]["clamped"] is True
        assert summary["_summary_scope"]["end"] == 99
    finally:
        db.close()


def test_persist_summary_message_writes_scope_and_verbatim_text():
    """运行时辅助把摘要原文与折叠区间落盘，不改写压缩结果。"""
    journal = MemoryJournal()
    runtime = AgentRuntime(
        model=FakeModel([assistant("ok")]), tools=FakeTool(),
        messages=[{"role": "user", "content": "hi"}], journal=journal,
    )
    summary_text = SUMMARY_PREFIX + " 早期要点"
    request_messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": summary_text},
    ]
    runtime._persist_summary_message(
        request_messages, {"folded_ordinal_start": 0, "folded_ordinal_end": 2})

    persisted = journal.messages[-1]
    assert persisted["content"] == summary_text
    assert persisted["_summary_scope"] == {"start": 0, "end": 2}


def test_message_ordinal_at_maps_index_to_durable_ordinal(tmp_path):
    """下标→ordinal 映射：请求视图多出未落盘注入时按下标直比会错位。"""
    db = _open_store(tmp_path)
    try:
        _append(db, "m1")
        _append(db, "m2")
        _append(db, "m3")
        # DB ordinal: hi=0, m1=1, m2=2, m3=3；越界下标返回 None。
        assert db.message_ordinal_at("s1", 0) == 0
        assert db.message_ordinal_at("s1", 2) == 2
        assert db.message_ordinal_at("s1", 9) is None
        assert db.message_max_ordinal("s1") == 3
    finally:
        db.close()


def test_persist_translates_offset_index_to_db_ordinal_and_resume_keeps_tail(tmp_path):
    """折叠下标翻译为 DB ordinal；resume 按 ordinal 裁剪，尾部不多裁。

    DB 行序：hi=0, m1=1, m2=2, m3=3。provenance 下标 1/2 经 OFFSET 映射到真实
    ordinal 1/2；若按下标与 ordinal 混比会错位，翻译后裁剪以 DB ordinal 为准。
    """
    db = _open_store(tmp_path)
    try:
        _append(db, "m1")
        _append(db, "m2")
        _append(db, "m3")
        runtime = AgentRuntime(
            model=FakeModel([assistant("ok")]), tools=FakeTool(),
            messages=[{"role": "user", "content": "hi"}], journal=db, session_id="s1",
        )
        runtime.run_id = "r1"  # 复用已 begin 的 run，通过 append_messages 的运行校验
        summary_text = SUMMARY_PREFIX + " 早期要点"
        runtime._persist_summary_message(
            [{"role": "user", "content": "hi"},
             {"role": "assistant", "content": summary_text}],
            {"folded_ordinal_start": 1, "folded_ordinal_end": 2})

        persisted = db.load_messages("s1")[-1]
        scope = persisted["_summary_scope"]
        assert scope["start"] == 1
        assert scope["end"] == 2
        assert "scope_partial" not in scope

        resumed = [m["content"] for m in db.load_messages_for_resume("s1")]
        assert summary_text in resumed
        assert "m3" in resumed          # 尾部未被多裁
        assert "m1" not in resumed and "m2" not in resumed
    finally:
        db.close()


def test_persist_clamps_out_of_range_index_and_marks_partial(tmp_path):
    """下标超出已落盘条数时夹取到最大 ordinal，并标 scope_partial 留痕。"""
    db = _open_store(tmp_path)
    try:
        _append(db, "m1")
        _append(db, "m2")  # DB ordinal: hi=0, m1=1, m2=2
        runtime = AgentRuntime(
            model=FakeModel([assistant("ok")]), tools=FakeTool(),
            messages=[{"role": "user", "content": "hi"}], journal=db, session_id="s1",
        )
        runtime.run_id = "r1"
        runtime._persist_summary_message(
            [{"role": "user", "content": "hi"},
             {"role": "assistant", "content": SUMMARY_PREFIX + " 要点"}],
            {"folded_ordinal_start": 9, "folded_ordinal_end": 9})
        persisted = db.load_messages("s1")[-1]
        scope = persisted["_summary_scope"]
        assert scope["start"] == 2 and scope["end"] == 2
        assert scope["scope_partial"] is True
    finally:
        db.close()


def test_persist_summary_failure_does_not_stop_run_and_leaves_trace():
    """落盘失败不抛断 run，发独立 summary_persist_failed 事件留痕。"""
    journal = MemoryJournal(fail_on="append_messages")
    runtime = AgentRuntime(
        model=FakeModel([assistant("ok")]), tools=FakeTool(),
        messages=[{"role": "user", "content": "hi"}], journal=journal,
    )
    request_messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": SUMMARY_PREFIX + " 早期要点"},
    ]
    # 不得抛出；失败只留痕。
    runtime._persist_summary_message(
        request_messages, {"folded_ordinal_start": 0, "folded_ordinal_end": 2})

    kinds = [event.kind for event in journal.events]
    assert "summary_persist_failed" in kinds
