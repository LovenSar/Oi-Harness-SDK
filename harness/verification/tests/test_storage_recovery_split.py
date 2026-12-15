"""Boundaries of the decomposed storage, reconciliation, and recovery helpers.

The three entry points were split into read -> classify -> single-transaction
write helpers. These tests pin each split decision: empty sets, partial
completion, idempotent replay, and corrupt journal payloads. Every case uses a
real SQLite store in ``tmp_path``; transaction boundaries are not mocked.
"""
from __future__ import annotations

import pytest

from oi_core.contracts import ModelResponse, ToolCall, ToolResult
from oi_core.storage import SQLiteRuntimeStore
from oi_core.storage_common import RequestIdConflict, RuntimeStoreError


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


def _receipt(**overrides):
    value = {"source": "ctfy_submissions_api", "record_id": "rec-1",
             "challenge_id": "ch-1", "question_id": "q-1",
             "answer_sha256": "a" * 64, "submitted_at": "2026-11-29T12:00:00Z",
             "correct": True}
    value.update(overrides)
    return value


def _unknown_run(store, calls, metadata=None):
    """Finish a run with committed but uncertain tool results."""
    store.create_session("s1", metadata if metadata is not None else {"workspace": "/tmp"})
    store.begin_run("s1", "r1", [{"role": "user", "content": "go"}])
    store.commit_model_response("s1", "r1", "t1", _model(calls=calls))
    store.start_tool_calls("r1", list(calls))
    results = [ToolResult(call.id, call.name, "outcome unknown", "failed", "timeout", True)
               for call in calls]
    for result in results:
        store.finish_tool_call("r1", result)
    store.commit_tool_results("s1", "r1", results, [
        {"role": "tool", "tool_call_id": result.call_id, "content": result.output}
        for result in results
    ])
    store.finish_run("s1", "r1", "completed", {"turns": 1})


def _release_and_recover(store, session="s1"):
    store._leases.release(session)
    return store.recover_interrupted(session)


# ── append_session_input：校验、幂等、会话状态判定 ──────────────────────────


def test_append_session_input_validation_boundaries(store):
    store.create_session("s1", {})
    event = {"kind": "input"}
    with pytest.raises(ValueError, match="input kind"):
        store.append_session_input("s1", "i1", "later", "hello", event)
    with pytest.raises(ValueError, match="non-empty text"):
        store.append_session_input("s1", "", "active", "hello", event)
    with pytest.raises(ValueError, match="non-empty text"):
        store.append_session_input("s1", "i1", "active", "   ", event)
    with pytest.raises(RuntimeStoreError, match="invalid run request"):
        store.append_session_input("s1", "i1", "active", "hello", event,
                                   request={"request_id": ""})
    with pytest.raises(RuntimeStoreError, match="does not match"):
        store.append_session_input("s1", "i1", "active", "hello", event,
                                   request={"request_id": "other", "session_id": "s1",
                                            "operation": "send", "input_text": "hello"})
    with pytest.raises(RuntimeStoreError, match="unknown session"):
        store.append_session_input("missing", "i2", "active", "hello", event)

    store.begin_run("s1", "r1", [{"role": "user", "content": "go"}])
    with pytest.raises(RuntimeStoreError, match="another run owns"):
        store.append_session_input("s1", "i3", "active", "hello", event)
    queued, created = store.append_session_input("s1", "i3", "queue", "later", event)
    assert created is True and queued["sequence"] == 1


def test_append_session_input_idempotent_replay_and_conflict(store):
    store.create_session("s1", {})
    event = {"kind": "input"}
    saved, created = store.append_session_input("s1", "i1", "active", "hello", event)
    assert created is True and saved["sequence"] == 1

    again, created_again = store.append_session_input("s1", "i1", "active", "hello", event)
    assert (again, created_again) == (None, False)
    assert len(store.ui_events_after("s1")["events"]) == 1
    with pytest.raises(RequestIdConflict):
        store.append_session_input("s1", "i1", "active", "different", event)

    request = {"request_id": "i2", "session_id": "s1", "operation": "send",
               "input_text": "second", "max_turns": 1}
    first, accepted = store.append_session_input(
        "s1", "i2", "active", "second", event, request=request)
    assert accepted is True and first is not None
    replay, accepted_again = store.append_session_input(
        "s1", "i2", "active", "second", event, request=request)
    assert (replay, accepted_again) == (None, False)
    with pytest.raises(RequestIdConflict):
        store.append_session_input("s1", "i2", "active", "second", event,
                                   request={**request, "max_turns": 2})


def test_append_session_input_rejects_interrupted_session(store):
    store.create_session("s1", {})
    store.begin_run("s1", "r1")
    assert _release_and_recover(store)[0]["status"] == "interrupted"
    assert store.get_session("s1")["status"] == "interrupted"
    with pytest.raises(RuntimeStoreError, match="cannot accept input while session"):
        store.append_session_input("s1", "i1", "queue", "later", {"kind": "input"})


# ── reconcile_tool_call：参数校验、幂等重放、部分完成 ─────────────────────


def test_reconcile_validation_boundaries_do_not_touch_the_journal(store):
    _unknown_run(store, [ToolCall("c1", "bash", {"command": "submit"})])
    base = {"outcome": "completed", "evidence": "event 44", "confirmed": True,
            "actor": "local-user"}
    with pytest.raises(RuntimeStoreError, match="are required"):
        store.reconcile_tool_call("", "r1", "c1", **base)
    with pytest.raises(RuntimeStoreError, match="are required"):
        store.reconcile_tool_call("s1", "", "c1", **base)
    with pytest.raises(RuntimeStoreError, match="are required"):
        store.reconcile_tool_call("s1", "r1", "", **base)
    with pytest.raises(RuntimeStoreError, match="outcome must be"):
        store.reconcile_tool_call("s1", "r1", "c1", "unknown", "event", True, "user")
    with pytest.raises(RuntimeStoreError, match="explicit confirmation"):
        store.reconcile_tool_call("s1", "r1", "c1", "completed", "event", False, "user")
    with pytest.raises(RuntimeStoreError, match="evidence must contain"):
        store.reconcile_tool_call("s1", "r1", "c1", "completed", "   ", True, "user")
    with pytest.raises(RuntimeStoreError, match="evidence must contain"):
        store.reconcile_tool_call("s1", "r1", "c1", "completed", "x" * 8001, True, "user")
    with pytest.raises(RuntimeStoreError, match="actor must contain"):
        store.reconcile_tool_call("s1", "r1", "c1", "completed", "event", True, "   ")
    with pytest.raises(RuntimeStoreError, match="actor must contain"):
        store.reconcile_tool_call("s1", "r1", "c1", "completed", "event", True, "x" * 129)
    with pytest.raises(RuntimeStoreError, match="ui_state"):
        store.reconcile_tool_call("s1", "r1", "c1", "completed", "event", True, "user",
                                  ui_state=[])
    with pytest.raises(RuntimeStoreError, match="continuation_message"):
        store.reconcile_tool_call("s1", "r1", "c1", "completed", "event", True, "user",
                                  continuation_message=[])
    with pytest.raises(RuntimeStoreError, match="invalid platform receipt fields"):
        store.reconcile_tool_call("s1", "r1", "c1", "completed", "event", True, "user",
                                  platform_receipt={"source": "ctfy_submissions_api"})
    with pytest.raises(RuntimeStoreError, match="invalid platform receipt fields"):
        store.reconcile_tool_call("s1", "r1", "c1", "not_executed", "event", True, "user",
                                  platform_receipt=_receipt())

    invocation = store.get_tool_invocation("r1", "c1")
    assert invocation["state"] == "unknown_result_committed"
    assert store.get_session("s1")["status"] == "needs_reconciliation"
    assert not any("Human reconciliation" in item.get("content", "")
                   for item in store.load_messages("s1"))


def test_reconcile_idempotent_replay_and_conflicting_report(store):
    _unknown_run(store, [ToolCall("c1", "bash", {"command": "submit"})])
    first = store.reconcile_tool_call("s1", "r1", "c1", "completed",
                                      "event=44", True, "local-user")
    replay = store.reconcile_tool_call("s1", "r1", "c1", "completed",
                                       "event=44", True, "local-user")
    assert replay["idempotent"] is True
    assert replay["status"] == first["status"] == "reconciled"
    assert replay["result"] == first["result"]
    assert sum("Human reconciliation" in item.get("content", "")
               for item in store.load_messages("s1")) == 1

    with pytest.raises(RuntimeStoreError, match="different reconciliation"):
        store.reconcile_tool_call("s1", "r1", "c1", "completed",
                                  "event=45", True, "local-user")
    with pytest.raises(RuntimeStoreError, match="different reconciliation"):
        store.reconcile_tool_call("s1", "r1", "c1", "completed",
                                  "event=44", True, "other-user")


def test_reconcile_replay_rejects_corrupt_or_foreign_saved_result(store):
    _unknown_run(store, [ToolCall("c1", "bash", {"command": "submit"})])
    store.reconcile_tool_call("s1", "r1", "c1", "completed", "event=44", True, "user")
    with store._lock:
        store._db.execute(
            "UPDATE tool_invocations SET result_json='not-json' "
            "WHERE run_id='r1' AND call_id='c1'")
    with pytest.raises(RuntimeStoreError, match="saved reconciliation result is corrupt"):
        store.reconcile_tool_call("s1", "r1", "c1", "completed", "event=44", True, "user")

    with store._lock:
        store._db.execute(
            "UPDATE tool_invocations SET result_json='[]' WHERE run_id='r1' AND call_id='c1'")
    with pytest.raises(RuntimeStoreError, match="saved tool result is not a reconciliation"):
        store.reconcile_tool_call("s1", "r1", "c1", "completed", "event=44", True, "user")

    with store._lock:
        store._db.execute(
            "UPDATE tool_invocations SET result_json='{}' WHERE run_id='r1' AND call_id='c1'")
    with pytest.raises(RuntimeStoreError, match="saved tool result is not a reconciliation"):
        store.reconcile_tool_call("s1", "r1", "c1", "completed", "event=44", True, "user")


def test_reconcile_platform_receipt_replay_is_idempotent(store):
    _unknown_run(store, [ToolCall("c1", "bash", {"command": "submit"})])
    receipt = _receipt()
    first = store.reconcile_tool_call(
        "s1", "r1", "c1", "completed", "api record", True, "local-user",
        platform_receipt=receipt)
    assert first["result"]["authoritative_receipt"] is True
    assert first["result"]["human_reconciliation"] is False
    assert first["result"]["status"] == "completed"
    assert "CORRECT" in first["result"]["output"]
    assert first["result"]["platform_receipt"] == receipt

    replay = store.reconcile_tool_call(
        "s1", "r1", "c1", "completed", "api record", True, "local-user",
        platform_receipt=receipt)
    assert replay["idempotent"] is True
    with pytest.raises(RuntimeStoreError, match="different reconciliation"):
        store.reconcile_tool_call(
            "s1", "r1", "c1", "completed", "api record", True, "local-user",
            platform_receipt=_receipt(record_id="rec-2"))


def test_reconcile_partial_completion_keeps_session_and_run_pending(store):
    calls = [ToolCall("c1", "bash", {"command": "a"}),
             ToolCall("c2", "bash", {"command": "b"})]
    _unknown_run(store, calls)

    first = store.reconcile_tool_call("s1", "r1", "c1", "completed",
                                      "event=1", True, "local-user")
    assert first["session_status"] == "needs_reconciliation"
    assert first["run_status"] == "needs_reconciliation"
    assert store.get_session("s1")["status"] == "needs_reconciliation"
    assert store.list_runs("s1")[0]["status"] == "needs_reconciliation"

    second = store.reconcile_tool_call("s1", "r1", "c2", "not_executed",
                                       "event=2", True, "local-user")
    assert second["session_status"] == "idle"
    assert second["run_status"] == "reconciled"
    run = store.list_runs("s1")[0]
    assert run["status"] == "reconciled"
    assert run["outcome"]["human_reconciliation_complete"] is True


def test_reconcile_wrong_receipt_marks_failed_and_closes_on_second_report(store):
    calls = [ToolCall("c1", "bash", {"command": "a"}),
             ToolCall("c2", "bash", {"command": "b"})]
    _unknown_run(store, calls)
    store.reconcile_tool_call(
        "s1", "r1", "c1", "completed", "api-1", True, "local-user",
        platform_receipt=_receipt(record_id="rec-1"))
    wrong = store.reconcile_tool_call(
        "s1", "r1", "c2", "completed", "api-2", True, "local-user",
        platform_receipt=_receipt(record_id="rec-2", correct=False))
    assert wrong["result"]["status"] == "failed"
    assert "WRONG" in wrong["result"]["output"]
    assert wrong["result"]["error"] == "platform submission history confirms rejection"
    assert wrong["session_status"] == "idle"


def test_reconcile_closes_prepared_siblings_and_repairs_the_turn(store):
    calls = [ToolCall("c1", "bash", {"command": "a"}),
             ToolCall("c2", "read_file", {"path": "x"})]
    _unknown_run(store, calls, metadata={"runtime": "core-v1"})
    with store._lock:
        store._db.execute(
            "UPDATE tool_invocations SET state='prepared', result_json=NULL "
            "WHERE run_id='r1' AND call_id='c2'")

    result = store.reconcile_tool_call("s1", "r1", "c1", "completed",
                                       "event=1", True, "local-user")

    # 修复逻辑把未派发兄弟持久化为已记账未派发，避免遗留假 pending。
    assert store.get_tool_invocation("r1", "c2")["state"] == "not_started_result_committed"
    assert result["session_status"] == "idle"
    assert store.list_runs("s1")[0]["status"] == "reconciled"
    assert any("Tool results:" in item.get("content", "")
               for item in store.load_messages("s1"))


def test_reconcile_rejects_calls_outside_the_uncertain_set(store):
    store.create_session("s1", {})
    store.begin_run("s1", "r1", [{"role": "user", "content": "go"}])
    call = ToolCall("c1", "read_file", {"path": "x"})
    store.commit_model_response("s1", "r1", "t1", _model(calls=[call]))
    store.start_tool_calls("r1", [call])
    result = ToolResult("c1", "read_file", "ok")
    store.finish_tool_call("r1", result)
    store.commit_tool_results("s1", "r1", [result],
                              [{"role": "tool", "tool_call_id": "c1", "content": "ok"}])
    with store._lock:
        store._db.execute("UPDATE sessions SET status='needs_reconciliation' WHERE id='s1'")
        store._db.execute("UPDATE runs SET status='needs_reconciliation' WHERE id='r1'")

    with pytest.raises(RuntimeStoreError, match="not awaiting reconciliation"):
        store.reconcile_tool_call("s1", "r1", "c1", "completed",
                                  "event=1", True, "local-user")


def test_reconcile_rejects_corrupt_call_payloads(store):
    _unknown_run(store, [ToolCall("c1", "bash", {"command": "submit"})])
    with store._lock:
        store._db.execute(
            "UPDATE tool_invocations SET arguments_json='{bad' "
            "WHERE run_id='r1' AND call_id='c1'")
    with pytest.raises(RuntimeStoreError, match="tool call data is corrupt"):
        store.reconcile_tool_call("s1", "r1", "c1", "completed",
                                  "event=1", True, "local-user")
    with store._lock:
        store._db.execute(
            "UPDATE tool_invocations SET arguments_json='{}', result_json='[]' "
            "WHERE run_id='r1' AND call_id='c1'")
    with pytest.raises(RuntimeStoreError, match="tool call data is corrupt"):
        store.reconcile_tool_call("s1", "r1", "c1", "completed",
                                  "event=1", True, "local-user")


# ── recover_interrupted：空集合、混合残留、会话过滤 ───────────────────────


def test_recover_empty_scope_and_unknown_session(store):
    with pytest.raises(ValueError, match="non-empty text"):
        store.recover_interrupted("")
    with pytest.raises(ValueError, match="non-empty text"):
        store.recover_interrupted(123)  # type: ignore[arg-type]
    with pytest.raises(RuntimeStoreError, match="unknown session"):
        store.recover_interrupted("missing")

    store.create_session("s1", {})
    assert store.recover_interrupted() == []
    assert store.recover_interrupted("s1") == []


def test_recover_run_without_tool_calls_marks_interrupted_and_emits_nothing(store):
    store.create_session("s1", {})
    store.begin_run("s1", "r1")
    recovered = _release_and_recover(store)
    assert recovered == [{"run_id": "r1", "session_id": "s1", "status": "interrupted"}]
    assert store.get_session("s1")["status"] == "interrupted"
    assert [event for event in store.list_events("s1")
            if event["kind"] == "needs_reconciliation"] == []


def test_recover_classifies_running_prepared_and_executed_at_once(store):
    store.create_session("s1", {"workspace": "/tmp"})
    store.begin_run("s1", "r1")
    running = ToolCall("c1", "bash", {"command": "a"})
    prepared = ToolCall("c2", "read_file", {"path": "x"})
    executed = ToolCall("c3", "bash", {"command": "c"})
    store.commit_model_response("s1", "r1", "t1",
                                _model(calls=[running, prepared, executed]))
    store.start_tool_calls("r1", [running, executed])
    store.finish_tool_call("r1", ToolResult("c3", "bash", "done"))

    recovered = _release_and_recover(store)

    assert recovered == [{"run_id": "r1", "session_id": "s1",
                          "status": "needs_reconciliation"}]
    states = {item["call_id"]: item["state"]
              for item in store.list_tool_invocations("r1")}
    assert states == {"c1": "unknown", "c2": "not_started",
                      "c3": "unknown_result_committed"}
    run = store.list_runs("s1")[0]
    assert run["outcome"]["uncertain_calls"] == ["c1", "c3"]
    events = [event for event in store.list_events("s1")
              if event["kind"] == "needs_reconciliation"]
    assert len(events) == 1
    assert events[0]["payload"]["calls"] == ["c3"]


def test_recover_reclassifies_corrupt_executed_payloads(store):
    store.create_session("s1", {})
    store.begin_run("s1", "r1")
    calls = [ToolCall("c1", "bash", {"command": "a"}),
             ToolCall("c2", "bash", {"command": "b"})]
    store.commit_model_response("s1", "r1", "t1", _model(calls=calls))
    store.start_tool_calls("r1", calls)
    for call in calls:
        store.finish_tool_call("r1", ToolResult(call.id, call.name, "done"))
    with store._lock:
        store._db.execute(
            "UPDATE tool_invocations SET result_json='not-json' "
            "WHERE run_id='r1' AND call_id='c1'")
        store._db.execute(
            "UPDATE tool_invocations SET result_json='[1,2]' "
            "WHERE run_id='r1' AND call_id='c2'")

    _release_and_recover(store)

    for item in store.list_tool_invocations("r1"):
        assert item["state"] == "unknown_result_committed"
        assert item["result"]["output"] == ""
        assert item["result"]["original_status"] == ""
        assert item["result"]["original_error"] == ""
        assert item["result"]["error"] == ""
        assert item["result"]["original_state"] == "executed"
        assert item["result"]["reclassified_reason"]


def test_recover_session_filter_ignores_other_running_runs(store):
    for session in ("s1", "s2"):
        store.create_session(session, {})
        store.begin_run(session, "r-" + session)
    store._leases.release("s1")
    store._leases.release("s2")

    recovered = store.recover_interrupted("s1")

    assert [item["run_id"] for item in recovered] == ["r-s1"]
    assert store.get_session("s2")["status"] == "running"
