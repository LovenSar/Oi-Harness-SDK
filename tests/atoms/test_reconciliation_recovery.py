"""Reconciliation/recovery atoms: unresolved-set 口径与 executed 改判对账通道。

覆盖本轮两条拍板口径：

1. ``not_started`` 不属于对账未决集合：历史 run 的 ``not_started`` 行不应把会话
   在另一次 run 收口后重新钉回 ``needs_reconciliation``；反向守护
   ``running`` / ``unknown`` / ``unknown_result_committed`` 残留仍必须阻塞收口。
2. ``executed``（结果批未提交）在 ``recover_interrupted`` 中改判为
   ``unknown_result_committed``，留痕原始状态与改判原因，随后走既有
   ``reconcile_tool_call`` 通道收口；证据缺失时必须拒绝，不得静默判成功。

真实 SQLite in ``tmp_path``，不 mock 事务边界。
"""
from __future__ import annotations

import pytest

from oi_core.contracts import ModelResponse, ToolCall, ToolResult
from oi_core.storage import SQLiteRuntimeStore
from oi_core.storage_common import RuntimeStoreError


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


def _begin(store, session="s1", run="r1"):
    store.create_session(session, {"workspace": "/tmp"})
    store.begin_run(session, run, [{"role": "user", "content": "go"}])


def _release_and_recover(store, session="s1"):
    store._leases.release(session)
    return store.recover_interrupted(session)


# ── 问题一：not_started 不进未决集合 ────────────────────────────────────────


def test_not_started_history_row_does_not_pin_session_after_reconcile(store):
    """历史 run 的 not_started 行存在时，另一次 run 收口后会话必须回 idle。"""
    # r1：prepared 调用，恢复后落 not_started；显式复位回 idle，行原样保留。
    _begin(store, run="r1")
    stale = ToolCall("c1", "bash", {"command": "true"})
    store.commit_model_response("s1", "r1", "t1", _model(calls=[stale]))
    _release_and_recover(store)
    assert store.get_session("s1")["status"] == "interrupted"
    assert store.get_tool_invocation("r1", "c1")["state"] == "not_started"

    reset = store.reset_interrupted_session("s1")
    assert reset["ok"] is True
    assert store.get_session("s1")["status"] == "idle"

    # r2：另一路未决调用，对账收口后会话回 idle；r1 的 not_started 行不得回钉。
    pending = ToolCall("c2", "bash", {"command": "submit"})
    store.begin_run("s1", "r2", [{"role": "user", "content": "go"}])
    store.commit_model_response("s1", "r2", "t1", _model(calls=[pending]))
    store.start_tool_calls("r2", [pending])
    store.finish_tool_call(
        "r2", ToolResult("c2", "bash", "x", side_effect_unknown=True))
    _release_and_recover(store)
    assert store.get_session("s1")["status"] == "needs_reconciliation"

    reconciled = store.reconcile_tool_call(
        "s1", "r2", "c2", "not_executed", "host audit shows no write", True,
        "local-user")

    assert reconciled["session_status"] == "idle"
    assert store.get_session("s1")["status"] == "idle"
    # not_started 历史行原样保留，没有被对账通道改动。
    assert store.get_tool_invocation("r1", "c1")["state"] == "not_started"


@pytest.mark.parametrize("leftover", ["running", "unknown", "unknown_result_committed"])
def test_residual_state_keeps_session_needs_reconciliation(store, leftover):
    """三类未决残留任一存在，单次对账收口都不得把会话放回 idle。"""
    _begin(store)
    target = ToolCall("c1", "bash", {"command": "a"})
    blocker = ToolCall("c2", "bash", {"command": "b"})
    store.commit_model_response("s1", "r1", "t1", _model(calls=[target, blocker]))
    store.start_tool_calls("r1", [target, blocker])

    with store._lock:
        db = store._db
        db.execute("UPDATE tool_invocations SET state='unknown_result_committed' "
                   "WHERE run_id='r1' AND call_id='c1'")
        db.execute("UPDATE tool_invocations SET state=? "
                   "WHERE run_id='r1' AND call_id='c2'", (leftover,))
        db.execute("UPDATE runs SET status='needs_reconciliation' WHERE id='r1'")
        db.execute("UPDATE sessions SET status='needs_reconciliation' WHERE id='s1'")

    store.reconcile_tool_call(
        "s1", "r1", "c1", "completed", "platform event 44", True, "local-user")

    assert store.get_session("s1")["status"] == "needs_reconciliation"
    assert store.get_tool_invocation("r1", "c2")["state"] == leftover


# ── 问题二：executed 改判为 unknown_result_committed 并走既有对账通道 ─────────


def test_recover_reclassifies_executed_to_uncertain_and_reconciles_to_idle(store):
    """C 类残留 executed：恢复改判、留痕、对账收口、会话回 idle 全链路。"""
    _begin(store)
    call = ToolCall("c1", "bash", {"command": "submit"})
    store.commit_model_response("s1", "r1", "t1", _model(calls=[call]))
    store.start_tool_calls("r1", [call])
    # finish_tool_call 落 executed，但不 commit_tool_results：结果批未提交即崩溃。
    store.finish_tool_call("r1", ToolResult("c1", "bash", "done"))
    assert store.get_tool_invocation("r1", "c1")["state"] == "executed"

    recovered = _release_and_recover(store)

    assert recovered == [{"run_id": "r1", "session_id": "s1",
                          "status": "needs_reconciliation"}]
    invocation = store.get_tool_invocation("r1", "c1")
    assert invocation["state"] == "unknown_result_committed"
    # 历史 side_effect_unknown（成功调用默认为 False）原样保留，不被改判强改。
    assert invocation["result"]["side_effect_unknown"] is False
    assert invocation["result"]["original_state"] == "executed"

    # 审计留痕：改判条目必须写出原状态、新状态与原因，不能只看到新状态。
    events = [event for event in store.list_events("s1")
              if event["kind"] == "needs_reconciliation"]
    assert events, "reclassified recovery must emit a reconciliation audit event"
    entry = events[-1]["payload"]["reclassified"][0]
    assert entry["original_state"] == "executed"
    assert entry["new_state"] == "unknown_result_committed"
    assert entry["reason"]
    assert entry["call_id"] == "c1"

    assert store.get_session("s1")["status"] == "needs_reconciliation"

    reconciled = store.reconcile_tool_call(
        "s1", "r1", "c1", "completed", "host audit confirms submit landed", True,
        "local-user")

    assert reconciled["session_status"] == "idle"
    assert store.get_session("s1")["status"] == "idle"
    assert store.get_tool_invocation("r1", "c1")["state"] == "reconciled_result_committed"
    assert store.list_runs("s1")[0]["status"] == "reconciled"


def test_reject_reconcile_without_evidence_keeps_session_pending(store):
    """同类残留但计数器证据缺失：对账必须拒绝，会话与调用状态原地不动。"""
    _begin(store)
    call = ToolCall("c1", "bash", {"command": "submit"})
    store.commit_model_response("s1", "r1", "t1", _model(calls=[call]))
    store.start_tool_calls("r1", [call])
    store.finish_tool_call("r1", ToolResult("c1", "bash", "done"))
    _release_and_recover(store)
    assert store.get_tool_invocation("r1", "c1")["state"] == "unknown_result_committed"

    with pytest.raises(RuntimeStoreError):
        store.reconcile_tool_call(
            "s1", "r1", "c1", "completed", "", True, "local-user")

    assert store.get_session("s1")["status"] == "needs_reconciliation"
    assert store.get_tool_invocation("r1", "c1")["state"] == "unknown_result_committed"


def test_reclassify_preserves_historical_result_fields(store):
    """改判不得覆盖原 error/状态/输出/产物/退出码/副作用标记，留痕字段独立。"""
    _begin(store)
    call = ToolCall("c1", "bash", {"command": "submit"})
    store.commit_model_response("s1", "r1", "t1", _model(calls=[call]))
    store.start_tool_calls("r1", [call])
    prior = ToolResult(
        "c1", "bash", "prior output", status="completed",
        error="prior failure detail", side_effect_unknown=False,
        artifact_uri="artifacts/x.tar", exit_code=2)
    store.finish_tool_call("r1", prior)
    before = store.get_tool_invocation("r1", "c1")["result"]

    _release_and_recover(store)
    result = store.get_tool_invocation("r1", "c1")["result"]

    # 四个历史字段改判前后逐值相等。
    assert result["output"] == before["output"] == "prior output"
    assert result["artifact_uri"] == "artifacts/x.tar"
    assert result["exit_code"] == 2
    assert result["side_effect_unknown"] is False
    # original_error / original_status 独立留痕；error 原文不被改判原因覆盖。
    assert result["original_error"] == "prior failure detail"
    assert result["original_status"] == "completed"
    assert result["error"] == "prior failure detail"
    assert result["original_error"] != result["reclassified_reason"]
    # status 允许置 unknown 表达不确定，历史值由 original_status 保留。
    assert result["status"] == "unknown"


def test_executed_sibling_without_evidence_is_not_promoted_to_committed(store):
    """executed 兄弟无对账证据：不得被静默提升为 result_committed，会话停留未决。"""
    _begin(store)
    blocker = ToolCall("c1", "bash", {"command": "remote"})
    sibling = ToolCall("c2", "read_file", {"path": "result.txt"})
    store.commit_model_response("s1", "r1", "t1", _model(calls=[blocker, sibling]))
    store.start_tool_calls("r1", [blocker, sibling])
    store.finish_tool_call("r1", ToolResult(
        "c1", "bash", "remote outcome unknown", "failed", "connection lost", True))
    store.finish_tool_call("r1", ToolResult("c2", "read_file", "known output"))
    _release_and_recover(store)

    store.reconcile_tool_call(
        "s1", "r1", "c1", "completed", "checked external record", True, "local-user")

    states = {item["state"] for item in store.list_tool_invocations("r1")}
    assert "result_committed" not in states
    assert store.get_tool_invocation("r1", "c2")["state"] == "unknown_result_committed"
    assert store.get_session("s1")["status"] == "needs_reconciliation"
