"""Reset-entry atoms: explicit interrupted → idle reset and fail-closed preconditions.

Real SQLite in ``tmp_path``. Covers the three crash shapes that can be reset
(A: zero calls, B: ``not_started``, D: ``result_committed``), every reject path,
the follow-up ``begin_run``, the persisted reset event payload, and the minimal
run lifecycle event sequence used as the S9 evidence sample.
"""
from __future__ import annotations

import pytest

from oi_core.contracts import ModelResponse, ToolCall, ToolResult
from oi_core.storage import SQLiteRuntimeStore


@pytest.fixture
def path(tmp_path):
    return tmp_path / "runtime.sqlite3"


@pytest.fixture
def store(path):
    db = SQLiteRuntimeStore(path)
    yield db
    db.close()


def _model(text="answer", calls=()):
    return ModelResponse(text=text, tool_calls=tuple(calls),
                         history_items=({"role": "assistant", "content": text},))


def _seed_crashed(store, shape: str) -> None:
    """Drive one run to a recovered ``interrupted`` session without finishing it.

    A: model response never landed, zero invocations.
    B: one prepared call; recovery reclassifies it to ``not_started``.
    D: one executed call committed to ``result_committed``.
    """
    store.create_session("s1", {"workspace": "/tmp"})
    store.begin_run("s1", "r1", [{"role": "user", "content": "go"}])
    if shape == "A":
        pass
    elif shape == "B":
        store.commit_model_response(
            "s1", "r1", "t1",
            _model(calls=[ToolCall("c1", "bash", {"command": "true"})]))
    elif shape == "D":
        call = ToolCall("c1", "bash", {"command": "true"})
        store.commit_model_response("s1", "r1", "t1", _model(calls=[call]))
        store.start_tool_calls("r1", [call])
        result = ToolResult("c1", "bash", "ok")
        store.finish_tool_call("r1", result)
        store.commit_tool_results(
            "s1", "r1", [result],
            [{"role": "user", "content": "[tool result]\nok"}])
    else:
        raise ValueError(f"unknown crash shape {shape}")
    # 模拟进程退出：begin_run 持有的会话租约随进程释放，恢复时重新拿租约分类。
    store._leases.release("s1")
    store.recover_interrupted("s1")
    assert store.get_session("s1")["status"] == "interrupted"


def _snapshot(store) -> dict:
    """Capture session row, invocation rows and event count for reject comparison."""
    with store._lock:
        session = store._db.execute(
            "SELECT status, metadata_json, created_at, updated_at FROM sessions "
            "WHERE id='s1'").fetchone()
        invocations = store._db.execute(
            "SELECT run_id, call_id, state FROM tool_invocations "
            "ORDER BY run_id, call_id").fetchall()
        event_count = store._db.execute(
            "SELECT COUNT(*) FROM events WHERE session_id='s1'").fetchone()[0]
    return {
        "session": tuple(session) if session is not None else None,
        "invocations": [tuple(row) for row in invocations],
        "events": event_count,
    }


# ── 成功：A / B / D 三类崩溃形态 ────────────────────────────────────────────


def test_reset_A_zero_calls(store):
    _seed_crashed(store, "A")
    result = store.reset_interrupted_session("s1")

    assert result["ok"] is True
    assert result["reason_code"] is None
    assert result["pending_not_started"] == []
    assert result["turn"] == 0
    # 一条 user 消息：position = max ordinal + 1 = 1。
    assert result["position"] == 1
    assert store.get_session("s1")["status"] == "idle"


def test_reset_B_not_started_lists_pending_calls(store):
    _seed_crashed(store, "B")
    result = store.reset_interrupted_session("s1")

    assert result["ok"] is True
    assert result["reason_code"] is None
    assert result["pending_not_started"] == ["c1"]
    # user + assistant 两条消息：position = 2。
    assert result["position"] == 2
    # 调用状态原样保留，复位入口不补派、不改调用。
    invocation = store.get_tool_invocation("r1", "c1")
    assert invocation["state"] == "not_started"


def test_reset_D_result_committed(store):
    _seed_crashed(store, "D")
    result = store.reset_interrupted_session("s1")

    assert result["ok"] is True
    assert result["pending_not_started"] == []
    # user + assistant + tool_result 三条消息：position = 3。
    assert result["position"] == 3
    invocation = store.get_tool_invocation("r1", "c1")
    assert invocation["state"] == "result_committed"


def test_reset_not_started_result_committed_keeps_residual(store):
    _seed_crashed(store, "B")
    # 结果已记账的未派发：docstring 允许残留的第三种成功形态。
    store._db.execute(
        "UPDATE tool_invocations SET state='not_started_result_committed' "
        "WHERE run_id='r1'")
    result = store.reset_interrupted_session("s1")

    assert result["ok"] is True
    assert result["reason_code"] is None
    # 仅 not_started 进入补派清单；not_started_result_committed 不在其中。
    assert result["pending_not_started"] == []
    invocation = store.get_tool_invocation("r1", "c1")
    assert invocation["state"] == "not_started_result_committed"


def test_reset_event_persisted_with_full_payload(store):
    _seed_crashed(store, "B")
    result = store.reset_interrupted_session("s1")

    events = [event for event in store.list_events("s1")
              if event["kind"] == "session_reset"]
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["from_status"] == "interrupted"
    assert payload["to_status"] == "idle"
    assert payload["run_id"] == "r1"
    assert payload["turn"] == result["turn"]
    assert payload["position"] == result["position"]
    assert payload["pending_not_started"] == ["c1"]


def test_reset_turn_taken_from_latest_checkpoint(store):
    _seed_crashed(store, "A")
    store.save_checkpoint("s1", "r1", {
        "turn": 3, "message_position": 1, "budget": {},
        "unfinished_calls": [], "pending_approvals": [], "subtask_refs": [],
    })
    result = store.reset_interrupted_session("s1")
    latest = store.load_latest_checkpoint("s1")

    assert result["ok"] is True
    assert result["turn"] == 3
    assert result["position"] == 1
    # 复位不改 turn/position：checkpoint 快照原样保留。
    assert latest["state"]["turn"] == 3
    assert latest["state"]["message_position"] == 1


def test_reset_then_begin_run_succeeds(store):
    _seed_crashed(store, "A")
    assert store.reset_interrupted_session("s1")["ok"] is True

    store.begin_run("s1", "r2", [{"role": "user", "content": "again"}])
    assert store.get_session("s1")["status"] == "running"


# ── 拒绝：四类前置条件 + 推导失败，拒绝前后状态逐字段一致 ─────────────────────


def test_reject_when_session_not_interrupted(store):
    store.create_session("s1", {"workspace": "/tmp"})
    before = _snapshot(store)

    result = store.reset_interrupted_session("s1")

    assert result["ok"] is False
    assert result["reason_code"] == "not_interrupted"
    assert _snapshot(store) == before


def test_reject_when_session_has_no_run(store):
    store.create_session("s1", {"workspace": "/tmp"})
    store._db.execute("UPDATE sessions SET status='interrupted' WHERE id='s1'")
    before = _snapshot(store)

    result = store.reset_interrupted_session("s1")

    assert result["ok"] is False
    assert result["reason_code"] == "run_unavailable"
    assert _snapshot(store) == before


def test_reject_prepared_pending(store):
    store.create_session("s1", {"workspace": "/tmp"})
    store.begin_run("s1", "r1", [{"role": "user", "content": "go"}])
    store.commit_model_response(
        "s1", "r1", "t1",
        _model(calls=[ToolCall("c1", "bash", {"command": "true"})]))
    # 留有 prepared 调用收尾：finish_run 把会话落到 interrupted。
    store.finish_run("s1", "r1", "completed", {"ok": True})
    assert store.get_session("s1")["status"] == "interrupted"
    before = _snapshot(store)

    result = store.reset_interrupted_session("s1")

    assert result["ok"] is False
    assert result["reason_code"] == "prepared_pending"
    assert _snapshot(store) == before


@pytest.mark.parametrize(
    "blocking_state",
    ["unknown", "running", "executed", "unknown_result_committed"])
def test_reject_blocking_invocation(store, blocking_state):
    store.create_session("s1", {"workspace": "/tmp"})
    store.begin_run("s1", "r1", [{"role": "user", "content": "go"}])
    store.commit_model_response(
        "s1", "r1", "t1",
        _model(calls=[ToolCall("c1", "bash", {"command": "true"})]))
    # 手工落出未决副作用残留：该路径必须走对账，不走复位。
    store._db.execute(
        "UPDATE tool_invocations SET state=? WHERE run_id='r1'", (blocking_state,))
    store._db.execute("UPDATE sessions SET status='interrupted' WHERE id='s1'")
    store._leases.release("s1")
    before = _snapshot(store)

    result = store.reset_interrupted_session("s1")

    assert result["ok"] is False
    assert result["reason_code"] == "blocking_invocation"
    assert _snapshot(store) == before


def test_reject_lease_busy(store):
    store.create_session("s1", {"workspace": "/tmp"})
    assert store._leases.try_acquire("s1") is True
    before = _snapshot(store)
    try:
        result = store.reset_interrupted_session("s1")
    finally:
        store._leases.release("s1")

    assert result["ok"] is False
    assert result["reason_code"] == "lease_busy"
    assert _snapshot(store) == before


def test_reject_when_checkpoint_corrupt(store):
    _seed_crashed(store, "A")
    store.save_checkpoint("s1", "r1", {
        "turn": 2, "message_position": 1, "budget": {},
        "unfinished_calls": [], "pending_approvals": [], "subtask_refs": [],
    })
    store._db.execute(
        "UPDATE checkpoints SET state_json='{bad' WHERE session_id='s1'")
    before = _snapshot(store)

    result = store.reset_interrupted_session("s1")

    assert result["ok"] is False
    assert result["reason_code"] == "state_unavailable"
    assert _snapshot(store) == before


@pytest.mark.parametrize("bad_turn", [-1, "3", None])
def test_reject_when_checkpoint_turn_invalid(store, bad_turn):
    _seed_crashed(store, "A")
    state = {
        "message_position": 1, "budget": {},
        "unfinished_calls": [], "pending_approvals": [], "subtask_refs": [],
    }
    if bad_turn is not None:
        state["turn"] = bad_turn
    store.save_checkpoint("s1", "r1", state)
    before = _snapshot(store)

    result = store.reset_interrupted_session("s1")

    assert result["ok"] is False
    assert result["reason_code"] == "state_unavailable"
    assert _snapshot(store) == before


def test_reject_unknown_session(store):
    result = store.reset_interrupted_session("nope")
    assert result["ok"] is False
    assert result["reason_code"] == "session_not_found"


# ── S9 证据样本：最小装配的 run 生命周期事件 kind 序列 ───────────────────────


def test_run_lifecycle_event_sequence(tmp_path):
    db = SQLiteRuntimeStore(tmp_path / "sample.sqlite3")
    try:
        db.create_session("s1", {"workspace": "/tmp"})
        db.begin_run("s1", "r1", [{"role": "user", "content": "hi"}])
        db.finish_run("s1", "r1", "completed", {"ok": True})

        events = db.list_events("s1")
        kinds = [event["kind"] for event in events]
        # S9 样本：run_started 与状态变更同事务先落，run_finished 同事务收尾。
        print("S9 sample event kinds:", kinds)
        assert kinds == ["run_started", "run_finished"]

        started, finished = events
        assert started["run_id"] == "r1" and started["payload"]["session_id"] == "s1"
        assert started["payload"]["turn"] == 0
        assert finished["run_id"] == "r1" and finished["payload"]["session_id"] == "s1"
        assert finished["payload"]["status"] == "completed"
    finally:
        db.close()
