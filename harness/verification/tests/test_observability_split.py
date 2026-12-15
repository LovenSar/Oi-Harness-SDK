"""Regressions for the split trace summaries, row folding, and paging.

The summary tests pin the empty, partial, and complete metric shapes that the
old monolithic branches produced. The paging tests pin both boundaries of the
tail/forward split: exclusive ``after`` cursors, trim at ``limit``, and the
``has_more``/``has_older`` flags of the two trace sources. The row tests pin
the field names and null semantics of the folded rows.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from oi_core.observability import trace_stream as ts


def _event(seq: int, kind: str, *, turn=None, turn_id: str = "t1",
           payload=None, time: float = 1.0) -> dict:
    return {
        "seq": seq, "time": time, "type": ts.RUNTIME_TYPE.get(kind, kind),
        "kind": kind, "turn": turn, "step": 1 if turn is not None else None,
        "turnId": turn_id, "lane": 0, "summary": "", "data": dict(payload or {}),
    }


def _seed_runtime_db(path: Path,
                     events: list[tuple[int, str, dict]]) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript(
        """CREATE TABLE sessions(id TEXT PRIMARY KEY, status TEXT, metadata_json TEXT,
           created_at REAL, updated_at REAL);
        CREATE TABLE runs(id TEXT PRIMARY KEY, session_id TEXT, task_id TEXT, status TEXT,
           started_at REAL, ended_at REAL, outcome_json TEXT);
        CREATE TABLE events(session_id TEXT, sequence INTEGER, event_id TEXT UNIQUE,
           run_id TEXT, turn_id TEXT, kind TEXT, payload_json TEXT, created_at REAL,
           PRIMARY KEY(session_id, sequence));""")
    conn.execute("INSERT INTO sessions VALUES ('s1','running','{}',1.0,1.0)")
    conn.execute("INSERT INTO runs VALUES ('r1','s1','','running',1.0,NULL,NULL)")
    for seq, kind, payload in events:
        conn.execute(
            "INSERT INTO events VALUES (?,?,?,?,?,?,?,?)",
            ("s1", seq, f"e{seq}", "r1", "t1", kind,
             json.dumps(payload), float(seq)))
    conn.commit()
    conn.close()
    return path


def _seed_empty_runtime_db(path: Path) -> Path:
    _seed_runtime_db(path, [])
    return path


def _seed_router_db(path: Path, rows: list[tuple[int, str, dict]]) -> Path:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE events(seq INTEGER PRIMARY KEY, kind TEXT, "
        "payload_json TEXT, created_at REAL)")
    for seq, kind, payload in rows:
        conn.execute("INSERT INTO events VALUES (?,?,?,?)",
                     (seq, kind, json.dumps(payload), float(seq)))
    conn.commit()
    conn.close()
    return path


# ── 摘要：空指标、部分指标、完整指标 ────────────────────────────────────────


def test_model_started_summary_empty_partial_and_complete_metrics():
    assert ts._runtime_summary("model_started", {}) == \
        "模型请求 · 0 条消息 · ~? tokens"
    assert ts._runtime_summary(
        "model_started", {"message_count": 4}) == \
        "模型请求 · 4 条消息 · ~? tokens"
    assert ts._runtime_summary(
        "model_started",
        {"message_count": 4, "estimated_request_tokens": 900}) == \
        "模型请求 · 4 条消息 · ~900 tokens"


def test_model_completed_summary_empty_partial_and_complete_metrics():
    assert ts._runtime_summary("model_completed", {}) == \
        "模型回复 · 0 → 0 tokens · completed"
    assert ts._runtime_summary(
        "model_completed", {"input_tokens": 900}) == \
        "模型回复 · 900 → 0 tokens · completed"
    assert ts._runtime_summary(
        "model_completed", {"input_tokens": 900, "output_tokens": 120,
                            "finish_reason": "stop"}) == \
        "模型回复 · 900 → 120 tokens · stop"


def test_model_completed_summary_prefers_reasoning_over_text():
    base = "模型回复 · 10 → 2 tokens · completed"
    assert ts._runtime_summary(
        "model_completed", {"input_tokens": 10, "output_tokens": 2,
                            "reasoning": "why"}) == base + " · 思考 why"
    assert ts._runtime_summary(
        "model_completed", {"input_tokens": 10, "output_tokens": 2,
                            "text": "checking"}) == base + " · checking"


def test_tool_summaries_empty_partial_and_complete_payloads():
    assert ts._runtime_summary("tool_started", {}) == "tool"
    assert ts._runtime_summary("tool_started", {"name": "bash"}) == "bash"
    assert ts._runtime_summary(
        "tool_started", {"name": "bash", "arguments": "id"}) == "bash · id"
    assert ts._runtime_summary("tool_completed", {}) == "tool · completed"
    assert ts._runtime_summary(
        "tool_completed", {"name": "bash", "status": "failed"}) == "bash · failed"
    assert ts._runtime_summary(
        "tool_completed", {"name": "bash", "status": "completed",
                           "arguments": "id", "output_preview": "uid=0"}) == \
        "bash · completed · id · uid=0"


def test_router_summary_empty_partial_and_complete_metrics():
    assert ts._router_summary("commander_requested", {}) == \
        "指挥官请求 · 0 题 · model"
    assert ts._router_summary(
        "commander_requested", {"model": "m1"}) == "指挥官请求 · 0 题 · m1"
    assert ts._router_summary(
        "commander_requested",
        {"challenge_codes": ["C1", "C2"], "model": "m1"}) == \
        "指挥官请求 · 2 题 · m1"
    assert ts._router_summary("router_commander_merge", {}) == \
        "决策合并 · 接受 0 · 拒绝 0"
    assert ts._router_summary(
        "router_commander_merge", {"accepted": [{}, {}]}) == \
        "决策合并 · 接受 2 · 拒绝 0"
    assert ts._router_summary(
        "router_commander_merge",
        {"accepted": [{}, {}], "rejected": [{}]}) == "决策合并 · 接受 2 · 拒绝 1"


def test_router_worker_and_generic_summaries_keep_fallbacks():
    assert ts._router_summary("worker_started", {}) == "worker_started"
    assert ts._router_summary(
        "worker_started", {"challenge_code": "C1"}) == "C1"
    assert ts._router_summary(
        "worker_started",
        {"challenge_code": "C1", "worker_id": "w1"}) == "C1 · w1"
    assert ts._router_summary(
        "worker_started", {"challenge_code": "C1", "worker_id": "w1",
                           "hypothesis": "reverse"}) == "C1 · w1 · 任务 reverse"
    assert ts._router_summary(
        "router_decision", {"challenge": "C2", "worker_id": "w1",
                            "status": "running", "reason": "progress"}) == \
        "C2 · w1 · running · progress"
    assert ts._router_summary("router_decision", {}) == "router_decision"


def test_error_and_unknown_kinds_keep_dispatch_precedence():
    assert ts._runtime_summary("guard_stop", {"reason": "stop now"}) == "stop now"
    assert ts._runtime_summary("mystery_kind", {}) == "mystery_kind"
    assert ts._runtime_summary("turn_limit", {"limit": 5}) == "轮次上限 · 5"


# ── 行折叠：字段名与空值语义 ────────────────────────────────────────────────


def test_runtime_rows_expose_exact_fields_and_null_durations():
    events = [
        _event(1, "model_started", turn=1,
               payload={"estimated_request_tokens": 900}),
        _event(2, "model_completed", turn=1,
               payload={"input_tokens": 900, "output_tokens": 120,
                        "duration_seconds": 2.5}),
        _event(3, "tool_started", payload={"call_id": "c1", "name": "bash"}),
        _event(4, "tool_completed", payload={"call_id": "c1", "name": "bash",
                                             "status": "completed"}),
        _event(5, "answer", payload={"text": "done"}),
        _event(6, "run_started", payload={}),
        _event(7, "run_finished", payload={"status": "completed"}),
    ]

    rows = ts.runtime_trace_rows(events)

    assert [row["kind"] for row in rows] == \
        ["message", "tool", "message", "system", "system"]
    assert [row["index"] for row in rows] == [1, 2, 3, 4, 5]
    model, tool = rows[0], rows[1]
    assert set(model) == {
        "rowId", "kind", "text", "phase", "turn", "step", "startedAt",
        "timeSeconds", "isError", "sourceSeq", "data", "input", "output",
        "resultSeq", "index",
    }
    assert model["timeSeconds"] == 2.5
    assert model["phase"] == "end"
    assert set(tool) == {
        "rowId", "kind", "text", "phase", "turn", "step", "startedAt",
        "timeSeconds", "isError", "callId", "sourceSeq", "data", "result",
        "resultSeq", "outputChars", "index",
    }
    assert tool["timeSeconds"] is None
    assert tool["callId"] == "c1"
    assert tool["result"] == "completed"
    answer = rows[2]
    assert set(answer) == {
        "rowId", "kind", "text", "turn", "step", "startedAt", "timeSeconds",
        "isError", "sourceSeq", "data", "index",
    }
    assert answer["timeSeconds"] is None
    assert rows[3]["phase"] == "start"
    assert rows[4]["phase"] == "end"
    assert rows[4]["isError"] is False


def test_runtime_rows_flag_context_and_error_kinds():
    rows = ts.runtime_trace_rows([
        _event(1, "run_stopped", payload={"reason": "budget"}),
        _event(2, "guard_stop", payload={"reason": "policy"}),
        _event(3, "context_compacted", payload={"trigger": "auto"}),
        _event(4, "ctf_action", payload={"action": "submit"}),
    ])

    assert [row["kind"] for row in rows] == \
        ["context", "system", "compacted", "context"]
    assert [row["isError"] for row in rows] == [True, True, False, False]
    assert "phase" not in rows[0]
    assert "phase" not in rows[3]


def test_runtime_rows_skip_non_mapping_without_consuming_index():
    events = [None, 7, _event(1, "answer", payload={"text": "ok"}), "bad"]
    rows = ts.runtime_trace_rows(events)

    assert len(rows) == 1
    assert rows[0]["index"] == 1
    assert rows[0]["sourceSeq"] == 1


# ── 分页边界 ────────────────────────────────────────────────────────────────


def test_runtime_page_tail_exact_limit_has_no_older(tmp_path):
    db = _seed_runtime_db(tmp_path / "runtime.sqlite3", [
        (1, "answer", {"text": "a"}), (2, "answer", {"text": "b"}),
        (3, "answer", {"text": "c"}),
    ])

    page = ts.runtime_trace_page(db, "s1", 0, 3)

    assert [event["seq"] for event in page["events"]] == [1, 2, 3]
    assert page["cursor"] == 3
    assert page["has_older"] is False
    assert page["has_more"] is False


def test_runtime_page_tail_overflow_trims_oldest_and_sets_flags(tmp_path):
    db = _seed_runtime_db(tmp_path / "runtime.sqlite3", [
        (i, "answer", {"text": str(i)}) for i in range(1, 5)
    ])

    page = ts.runtime_trace_page(db, "s1", 0, 3)

    assert [event["seq"] for event in page["events"]] == [2, 3, 4]
    assert page["cursor"] == 4
    assert page["has_older"] is True
    assert page["has_more"] is False


def test_runtime_page_forward_boundary_uses_exclusive_after(tmp_path):
    db = _seed_runtime_db(tmp_path / "runtime.sqlite3", [
        (i, "answer", {"text": str(i)}) for i in range(1, 6)
    ])

    page = ts.runtime_trace_page(db, "s1", 2, 2)
    at_last = ts.runtime_trace_page(db, "s1", 5, 2)

    assert [event["seq"] for event in page["events"]] == [3, 4]
    assert page["cursor"] == 4
    assert page["has_more"] is True
    assert at_last["events"] == []
    assert at_last["rows"] == []
    assert at_last["cursor"] == 5
    assert at_last["has_more"] is False


def test_runtime_page_beyond_last_seq_keeps_cursor_unchanged(tmp_path):
    db = _seed_runtime_db(tmp_path / "runtime.sqlite3", [
        (1, "answer", {"text": "a"}),
    ])

    page = ts.runtime_trace_page(db, "s1", 99, 10)

    assert page["available"] is True
    assert page["events"] == []
    assert page["cursor"] == 99
    assert page["has_more"] is False
    assert page["has_older"] is False


def test_runtime_page_limit_zero_clamps_to_one(tmp_path):
    db = _seed_runtime_db(tmp_path / "runtime.sqlite3", [
        (1, "answer", {"text": "a"}), (2, "answer", {"text": "b"}),
    ])

    page = ts.runtime_trace_page(db, "s1", 0, 0)

    assert [event["seq"] for event in page["events"]] == [2]
    assert page["has_older"] is True


def test_runtime_page_empty_session_returns_empty_envelope(tmp_path):
    db = _seed_empty_runtime_db(tmp_path / "runtime.sqlite3")

    page = ts.runtime_trace_page(db, "s1", 0, 10)

    assert page == {
        "available": True, "source": "worker", "session_id": "s1",
        "events": [], "rows": [], "trace_ids": [], "cursor": 0,
        "has_more": False, "has_older": False,
    }


def test_runtime_page_missing_journal_and_session_are_unavailable(tmp_path):
    missing = ts.runtime_trace_page(tmp_path / "absent.sqlite3", "s1", 7, 10)
    assert missing["available"] is False
    assert missing["reason"] == "journal_missing"
    assert missing["cursor"] == 7
    assert missing["events"] == [] and missing["rows"] == []

    db = _seed_runtime_db(tmp_path / "runtime.sqlite3", [])
    unknown = ts.runtime_trace_page(db, "nope", 0, 10)
    assert unknown["available"] is False
    assert unknown["reason"] == "session_missing"


def test_router_page_tail_and_forward_boundaries(tmp_path):
    db = _seed_router_db(tmp_path / "board.sqlite3", [
        (i, "router_decision", {"action": f"a{i}"}) for i in range(1, 4)
    ])

    exact = ts.router_trace_page(db, 0, 3)
    trimmed = ts.router_trace_page(db, 0, 2)
    forward = ts.router_trace_page(db, 1, 2)
    at_last = ts.router_trace_page(db, 3, 2)

    assert [event["seq"] for event in exact["events"]] == [1, 2, 3]
    assert exact["has_older"] is False
    assert [event["seq"] for event in trimmed["events"]] == [2, 3]
    assert trimmed["has_older"] is True
    assert trimmed["cursor"] == 3
    assert [event["seq"] for event in forward["events"]] == [2, 3]
    assert forward["has_more"] is False
    assert at_last["events"] == []
    assert at_last["cursor"] == 3


def test_router_page_empty_board_envelope(tmp_path):
    db = _seed_router_db(tmp_path / "board.sqlite3", [])

    page = ts.router_trace_page(db, 0, 10)

    assert page == {
        "available": True, "source": "router", "events": [], "rows": [],
        "cursor": 0, "has_more": False, "has_older": False,
    }


def test_runtime_page_trace_ids_are_sorted_and_deduplicated(tmp_path):
    db = _seed_runtime_db(tmp_path / "runtime.sqlite3", [
        (1, "answer", {"text": "a", "trace_id": "b"}),
        (2, "answer", {"text": "b", "trace_id": "a"}),
        (3, "answer", {"text": "c", "trace_id": "b"}),
        (4, "answer", {"text": "d"}),
    ])

    page = ts.runtime_trace_page(db, "s1", 0, 10)

    assert page["trace_ids"] == ["a", "b"]
