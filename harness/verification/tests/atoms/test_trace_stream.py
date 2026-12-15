"""Trace stream atoms: validity, robustness, deterministic efficiency.

The row-folding, filtering and tree helpers are exercised on in-memory event
dicts; page-level tests build a read-only sqlite journal in ``tmp_path``. No
network, no real clock, no env-var side effects.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from oi_core.observability import trace_stream as ts


def _event(seq: int, kind: str, *, turn=None, turn_id: str = "t1",
           call_id: str = "", run_id: str = "r1", payload=None,
           time: float = 1.0) -> dict:
    """Build one normalized event dict shaped like ``_runtime_event`` output."""
    payload = dict(payload or {})
    if call_id:
        payload.setdefault("call_id", call_id)
    return {
        "seq": seq, "time": time, "type": ts.RUNTIME_TYPE.get(kind, kind),
        "kind": kind, "turn": turn, "step": 1 if turn is not None else None,
        "turnId": turn_id, "run_id": run_id, "lane": 0, "summary": "",
        "data": payload,
    }


def _seed_runtime_db(path: Path, events: list[tuple[int, str, dict, str]]) -> Path:
    """Create a minimal runtime journal; events are (sequence, kind, payload, turn_id)."""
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
    for seq, kind, payload, turn_id in events:
        conn.execute(
            "INSERT INTO events VALUES (?,?,?,?,?,?,?,?)",
            ("s1", seq, f"e{seq}", "r1", turn_id, kind,
             json.dumps(payload), float(seq)))
    conn.commit()
    conn.close()
    return path


def _seed_router_db(path: Path, rows: list[tuple[int, str, dict]]) -> Path:
    """Create a minimal router board; rows are (seq, kind, payload)."""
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


# ── 有效：行折叠、编号与过滤 ─────────────────────────────────────────────────


def test_rows_pair_model_start_and_end_into_one_message_row():
    """model_started/model_completed 配成一条 message 行，结束段回填时长与 token。"""
    events = [
        _event(1, "model_started", turn=1, payload={"estimated_request_tokens": 900}),
        _event(2, "model_completed", turn=1, payload={
            "input_tokens": 900, "output_tokens": 120, "duration_seconds": 2.5}),
    ]

    rows = ts.runtime_trace_rows(events)

    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "message"
    assert row["phase"] == "end"
    assert row["timeSeconds"] == 2.5
    assert row["input"] == 900
    assert row["output"] == 120
    assert row["index"] == 1


def test_rows_pair_tool_call_and_result_into_one_tool_row():
    """tool_started/tool_completed 配成一条 tool 行，回填状态、时长与输出字符数。"""
    events = [
        _event(1, "tool_started", call_id="c1", payload={"name": "bash"}),
        _event(2, "tool_completed", call_id="c1", payload={
            "name": "bash", "status": "completed", "duration_seconds": 1.25,
            "output_chars": 42}),
    ]

    rows = ts.runtime_trace_rows(events)

    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "tool"
    assert row["callId"] == "c1"
    assert row["phase"] == "end"
    assert row["timeSeconds"] == 1.25
    assert row["result"] == "completed"
    assert row["outputChars"] == 42
    assert row["isError"] is False


def test_unclosed_tool_keeps_null_duration_and_start_phase():
    """只有 started 没有 completed 的工具行保持开始段，不臆造时长。"""
    rows = ts.runtime_trace_rows(
        [_event(1, "tool_started", call_id="c2", payload={"name": "bash"})])

    assert len(rows) == 1
    row = rows[0]
    assert row["phase"] == "start"
    assert row["timeSeconds"] is None
    assert "result" not in row


def test_rows_index_is_dense_one_based():
    """混合事件折叠后，行号从 1 连续编号，不跳号不复用。"""
    events = [
        _event(1, "model_started", turn=1),
        _event(2, "tool_started", call_id="c1"),
        _event(3, "tool_completed", call_id="c1", payload={"status": "completed"}),
        _event(4, "answer", payload={"text": "done"}),
    ]

    rows = ts.runtime_trace_rows(events)

    assert [row["index"] for row in rows] == list(range(1, len(rows) + 1))


def test_router_rows_number_one_per_event_and_classify_error():
    """router 每行一条事件，error 类标记 isError，行号从 1 开始。"""
    events = [
        {"seq": 1, "time": 1.0, "kind": "worker_started", "rowKind": "worker",
         "summary": "worker-1", "data": {}},
        {"seq": 2, "time": 2.0, "kind": "router_directive_failed", "rowKind": "error",
         "summary": "disk full", "data": {"error": "disk full"}},
    ]

    rows = ts.router_trace_rows(events)

    assert [row["index"] for row in rows] == [1, 2]
    assert rows[0]["isError"] is False
    assert rows[1]["isError"] is True


def test_events_for_trace_filters_by_trace_id():
    """按 trace_id 过滤；缺 trace_id 的旧数据不参与匹配。"""
    events = [
        _event(1, "model_started", payload={"trace_id": "a"}),
        _event(2, "tool_completed", payload={"trace_id": "b"}),
        _event(3, "answer", payload={}),
    ]

    matched = ts.events_for_trace(events, "a")

    assert [event["seq"] for event in matched] == [1]


def test_trace_tree_groups_by_run_and_links_child():
    """同链路事件按 run_id 归组，子 run 凭 parent_run_id 标记 is_child。"""
    events = [
        _event(1, "model_started", run_id="r1", payload={"trace_id": "t"}),
        _event(2, "subagent_started", run_id="r2",
               payload={"trace_id": "t", "parent_run_id": "r1"}),
    ]

    tree = ts.runtime_trace_tree(events, "t")

    assert set(tree["runs"]) == {"r1", "r2"}
    assert tree["runs"]["r1"]["is_child"] is False
    assert tree["runs"]["r2"]["is_child"] is True
    assert len(tree["runs"]["r1"]["events"]) == 1


def test_runtime_page_trims_to_limit_and_reports_cursor(tmp_path):
    """首页取尾部 limit 条并标记 has_older；after 游标之后继续，序号不重复。"""
    events = [(i, "model_started", {"turn": i}, "t1") for i in range(1, 6)]
    db = _seed_runtime_db(tmp_path / "runtime.sqlite3", events)

    tail = ts.runtime_trace_page(db, "s1", 0, 2)
    forward = ts.runtime_trace_page(db, "s1", 2, 2)

    assert [event["seq"] for event in tail["events"]] == [4, 5]
    assert tail["has_older"] is True
    assert tail["cursor"] == 5
    # after 为已知序号：返回 sequence 大于它的事件，旧游标之前的条目不重复出现。
    assert [event["seq"] for event in forward["events"]] == [3, 4]


def test_router_page_trims_to_limit(tmp_path):
    """router 页同样按 limit 裁尾部，cursor 指向最后一条序号。"""
    rows = [(i, "router_decision", {"action": f"a{i}"}) for i in range(1, 4)]
    db = _seed_router_db(tmp_path / "board.sqlite3", rows)

    page = ts.router_trace_page(db, 0, 2)

    assert [event["seq"] for event in page["events"]] == [2, 3]
    assert page["cursor"] == 3
    assert page["has_older"] is True


# ── 鲁棒：畸形事件、缺字段、超长载荷、重复 id、坏 JSON ──────────────────────


def test_rows_tolerates_non_mapping_and_malformed_entries():
    """None/整数等非 Mapping 条目与畸形 Mapping 一并跳过，折叠不崩、不静默错。"""
    events = [
        None,
        1,
        _event(1, "tool_completed", payload={"call_id": "c1"}),
        {"seq": 2, "kind": "answer", "data": "not-a-mapping", "time": 1.0},
        {"seq": 3},
    ]

    rows = ts.runtime_trace_rows(events)

    # 仅可识别的 completed/answer 成行；脏条目被跳过且不占行号。
    assert len(rows) == 2
    assert [row["index"] for row in rows] == [1, 2]


def test_router_rows_tolerates_non_mapping_entries():
    """router 行折叠跳过 None/整数等非 Mapping 条目，不崩且有效行号连续。"""
    events = [
        None,
        7,
        {"seq": 1, "time": 1.0, "kind": "worker_started", "rowKind": "worker",
         "summary": "worker-1", "data": {}},
    ]

    rows = ts.router_trace_rows(events)

    assert len(rows) == 1
    assert rows[0]["index"] == 1


def test_rows_tolerates_missing_payload_fields():
    """completed 缺状态/时长/call_id 时回退默认值，时长为 None 而不是抛错。"""
    rows = ts.runtime_trace_rows(
        [_event(1, "tool_completed", payload={})])

    assert len(rows) == 1
    row = rows[0]
    assert row["callId"] is None
    assert row["timeSeconds"] is None
    assert row["result"] == "completed"


def test_rows_bounds_overlong_payload_text():
    """超长 reasoning/text 被预览截断，summary 有长度上限，不随载荷膨胀。"""
    events = [
        _event(1, "model_completed", payload={"reasoning": "x" * 5000}),
        _event(2, "answer", payload={"text": "y" * 5000}),
    ]

    rows = ts.runtime_trace_rows(events)

    for row in rows:
        assert len(row["text"]) <= 161


def test_duplicate_call_id_does_not_raise_and_rows_are_enumerable():
    """重复 call_id 的 started 不抛异常，产出的行集合可枚举、终态可解释。"""
    events = [
        _event(1, "tool_started", call_id="c1", payload={"name": "bash"}),
        _event(2, "tool_started", call_id="c1", payload={"name": "bash"}),
        _event(3, "tool_completed", call_id="c1", payload={"status": "failed"}),
    ]

    rows = ts.runtime_trace_rows(events)

    assert len(rows) >= 1
    assert all(row["kind"] == "tool" for row in rows)
    assert any(row["isError"] for row in rows)


def test_page_decodes_corrupt_payload_json_gracefully(tmp_path):
    """库内 payload_json 为非法 JSON 时页面可用，data 回退空对象，不崩。"""
    db = tmp_path / "runtime.sqlite3"
    _seed_runtime_db(db, [(1, "answer", {"text": "ok"}, "t1")])
    conn = sqlite3.connect(db)
    conn.execute("UPDATE events SET payload_json='{broken' WHERE sequence=1")
    conn.commit()
    conn.close()

    page = ts.runtime_trace_page(db, "s1", 0, 10)

    assert page["available"] is True
    assert page["events"][0]["data"] == {}
    # answer 分支无正文时摘要回退空串，而不是抛出或塞入原始坏 JSON。
    assert page["events"][0]["summary"] == ""


@pytest.mark.parametrize("value,expected", [
    (None, ts.DEFAULT_LIMIT), ("x", ts.DEFAULT_LIMIT),
    (-5, 1), (0, 1), (100000, ts.MAX_LIMIT),
])
def test_bounded_limit_clamps_invalid_inputs(value, expected):
    """非法 limit 回默认，越界夹到 [1, MAX_LIMIT]。"""
    assert ts._bounded_limit(value) == expected


@pytest.mark.parametrize("value,expected", [
    (None, 0), ("nope", 0), (-3, 0), (7, 7),
])
def test_bounded_after_clamps_invalid_inputs(value, expected):
    """非法 after 回 0，负值夹 0。"""
    assert ts._bounded_after(value) == expected


def test_decode_falls_back_on_bad_json_and_non_string():
    """坏 JSON 与非字符串取值回退默认；dict/list 原样保留。"""
    assert ts._decode("{bad", {}) == {}
    assert ts._decode(123, {}) == {}
    assert ts._decode(["keep"], []) == ["keep"]
    assert ts._decode({"a": 1}, {}) == {"a": 1}


def test_rows_tolerates_unusual_payload_objects():
    """载荷带非常规对象时摘要只做字符串化，不抛类型错误。"""
    events = [
        _event(1, "guard_reflection", payload={"reason": object()}),
        _event(2, "ctf_action", payload={"action": object(), "challenge": 7}),
    ]

    rows = ts.runtime_trace_rows(events)

    assert len(rows) == 2
    assert all(isinstance(row["text"], str) for row in rows)


# ── 高效：固定事件量下的确定性指标，不读时钟 ─────────────────────────────────


def test_rows_count_stays_paired_without_inflation():
    """20 个配对事件折叠成 10 行，不重复造行；行号最大值等于行数。"""
    events = []
    seq = 1
    for turn in range(1, 6):
        events.append(_event(seq, "model_started", turn=turn)); seq += 1
        events.append(_event(seq, "model_completed", turn=turn,
                              payload={"duration_seconds": 1.0})); seq += 1
        events.append(_event(seq, "tool_started", call_id=f"c{turn}")); seq += 1
        events.append(_event(seq, "tool_completed", call_id=f"c{turn}",
                              payload={"status": "completed"})); seq += 1

    rows = ts.runtime_trace_rows(events)

    assert len(rows) == 10
    assert rows[-1]["index"] == len(rows)


def test_summary_total_length_bounded_per_event():
    """每条摘要长度有上限，N 条事件的总摘要长度不超过 N×单条上限。"""
    events = [_event(i, "answer", payload={"text": "z" * 5000}) for i in range(1, 11)]

    rows = ts.runtime_trace_rows(events)

    assert len(rows) == 10
    assert sum(len(row["text"]) for row in rows) <= 10 * 161


def test_page_returns_events_without_duplicate_sequence(tmp_path):
    """限额内全量返回 50 条，序号严格递增且无重复，不随重复扫描放大。"""
    events = [(i, "model_started", {"turn": i}, "t1") for i in range(1, 51)]
    db = _seed_runtime_db(tmp_path / "runtime.sqlite3", events)

    page = ts.runtime_trace_page(db, "s1", 0, 100)

    seqs = [event["seq"] for event in page["events"]]
    assert len(seqs) == 50
    assert len(set(seqs)) == 50
    assert seqs == sorted(seqs)
