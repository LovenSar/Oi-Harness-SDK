"""Storage atoms: session journal, call ledger, checkpoints, recovery.

Every test opens a real SQLite store in ``tmp_path`` so transaction boundaries,
schema constraints and restart behavior are exercised, not mocked. Long-session
cases assert bounds rather than wall-clock snapshots, and the numbers are
printed by the dedicated benchmark run, not hard-coded into product behavior.
"""
from __future__ import annotations

import os
import subprocess
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from oi_core.contracts import ModelResponse, RunRequest, RuntimeEvent, ToolCall, ToolResult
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


def _start(store, *, session="s1", run="r1", text="hi"):
    store.create_session(session, {"workspace": "/tmp"})
    store.begin_run(session, run, [{"role": "user", "content": text}])


def _model_response(text="answer", calls=()):
    return ModelResponse(
        text=text, tool_calls=tuple(calls),
        history_items=({"role": "assistant", "content": text},),
    )


def _call(call_id="c1", name="bash"):
    return ToolCall(call_id, name, {"command": "true"})


# ── 有效：会话与运行 ────────────────────────────────────────────────────────


def test_create_and_get_session(store):
    store.create_session("s1", {"workspace": "/tmp", "note": "x"})
    record = store.get_session("s1")
    assert record["status"] == "idle"
    assert record["metadata"]["workspace"] == "/tmp"


def test_begin_run_marks_running_and_appends_messages(store):
    _start(store)
    assert store.get_session("s1")["status"] == "running"
    assert store.load_messages("s1")[0]["content"] == "hi"
    assert store.list_runs("s1")[0]["status"] == "running"


def test_append_messages_allows_idle_or_matching_run(store):
    store.create_session("s1", {})
    store.append_messages("s1", [{"role": "user", "content": "offline"}])
    assert len(store.load_messages("s1")) == 1

    store.begin_run("s1", "r1", [{"role": "user", "content": "go"}])
    store.append_messages("s1", [{"role": "user", "content": "inside"}], run_id="r1")
    assert len(store.load_messages("s1")) == 3


def test_commit_model_response_records_messages_and_prepared_calls(store):
    _start(store)
    store.commit_model_response("s1", "r1", "t1", _model_response(calls=[_call()]))

    messages = store.load_messages("s1")
    assert messages[-1]["role"] == "assistant"
    invocation = store.get_tool_invocation("r1", "c1")
    assert invocation["state"] == "prepared"
    assert invocation["arguments"] == {"command": "true"}


def test_tool_invocation_keeps_argument_parse_status_separate_from_arguments(store):
    _start(store)
    parsed = ToolCall("c-parsed", "example", {})
    failed = ToolCall("c-failed", "example", {}, argument_error="invalid JSON")
    store.commit_model_response(
        "s1", "r1", "t1", _model_response(calls=[parsed, failed]))

    parsed_row = store.get_tool_invocation("r1", "c-parsed")
    failed_row = store.get_tool_invocation("r1", "c-failed")
    assert parsed_row["arguments"] == failed_row["arguments"] == {}
    assert parsed_row["arguments_parse_status"] == "success"
    assert failed_row["arguments_parse_status"] == "error"
    assert "invalid JSON" not in str(failed_row)
    listed = {row["call_id"]: row for row in store.list_tool_invocations("r1")}
    assert listed["c-parsed"]["arguments_parse_status"] == "success"
    assert listed["c-failed"]["arguments_parse_status"] == "error"
    pending = {row["call_id"]: row for row in store.list_pending_invocations(
        "s1", ["prepared"])}
    assert pending["c-parsed"]["arguments_parse_status"] == "success"
    assert pending["c-failed"]["arguments_parse_status"] == "error"


def test_v10_tool_invocation_schema_migrates_and_reopens_idempotently(tmp_path):
    database = tmp_path / "runtime-v10.sqlite3"
    connection = sqlite3.connect(database)
    connection.executescript("""
        CREATE TABLE schema_meta (version INTEGER NOT NULL);
        INSERT INTO schema_meta VALUES (10);
        CREATE TABLE tool_invocations (
            run_id TEXT NOT NULL, call_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
            turn_id TEXT NOT NULL, name TEXT NOT NULL, arguments_json TEXT NOT NULL,
            domain TEXT NOT NULL DEFAULT '', domain_operation_id TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL, result_json TEXT, started_at REAL, completed_at REAL,
            PRIMARY KEY(run_id, call_id));
        CREATE TABLE tool_invocations_archive (
            run_id TEXT NOT NULL, call_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
            turn_id TEXT NOT NULL, name TEXT NOT NULL, arguments_json TEXT NOT NULL,
            domain TEXT NOT NULL DEFAULT '', domain_operation_id TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL, result_json TEXT, started_at REAL, completed_at REAL,
            archived_at REAL NOT NULL, PRIMARY KEY(run_id, call_id));
        INSERT INTO tool_invocations VALUES
            ('r-old', 'c-old', 0, 't-old', 'example', '{}', '', '',
             'prepared', NULL, NULL, NULL);
        INSERT INTO tool_invocations_archive VALUES
            ('r-archived', 'c-archived', 0, 't-old', 'example', '{}', '', '',
             'result_committed', '{"output":"ok"}', NULL, NULL, 1.0);
    """)
    connection.commit()
    connection.close()

    migrated = SQLiteRuntimeStore(database)
    try:
        assert migrated._db.execute(
            "SELECT version FROM schema_meta").fetchone()[0] == 12
        hot_columns = {row["name"] for row in migrated._db.execute(
            "PRAGMA table_info(tool_invocations)").fetchall()}
        archive_columns = {row["name"] for row in migrated._db.execute(
            "PRAGMA table_info(tool_invocations_archive)").fetchall()}
        assert "arguments_parse_status" in hot_columns
        assert "arguments_parse_status" in archive_columns
        assert migrated.get_tool_invocation("r-old", "c-old")[
            "arguments_parse_status"] is None
        assert migrated._db.execute(
            "SELECT arguments_parse_status FROM tool_invocations_archive").fetchone()[0] is None
    finally:
        migrated.close()

    reopened = SQLiteRuntimeStore(database)
    try:
        assert reopened._db.execute(
            "SELECT version FROM schema_meta").fetchone()[0] == 12
        assert reopened.get_tool_invocation("r-old", "c-old")[
            "arguments_parse_status"] is None
        assert reopened._db.execute(
            "SELECT arguments_parse_status FROM tool_invocations_archive").fetchone()[0] is None
    finally:
        reopened.close()


def test_start_and_finish_tool_call_transitions(store):
    _start(store)
    call = _call()
    store.commit_model_response("s1", "r1", "t1", _model_response(calls=[call]))
    store.start_tool_calls("r1", [call])

    result = ToolResult("c1", "bash", "ok")
    store.finish_tool_call("r1", result)

    assert store.get_tool_invocation("r1", "c1")["state"] == "executed"
    assert store.get_tool_invocation("r1", "c1")["result"]["output"] == "ok"


def test_commit_tool_results_advances_state_and_appends_messages(store):
    _start(store)
    call = _call()
    store.commit_model_response("s1", "r1", "t1", _model_response(calls=[call]))
    store.start_tool_calls("r1", [call])
    result = ToolResult("c1", "bash", "ok")
    store.finish_tool_call("r1", result)
    store.commit_tool_results("s1", "r1", [result],
                              [{"role": "user", "content": "[tool result]\nok"}])

    assert store.get_tool_invocation("r1", "c1")["state"] == "result_committed"
    assert store.load_messages("s1")[-1]["role"] == "user"


def test_finish_run_releases_session(store):
    _start(store)
    store.finish_run("s1", "r1", "completed", {"ok": True})
    assert store.get_session("s1")["status"] == "idle"
    assert store.list_runs("s1")[0]["status"] == "completed"


def test_load_messages_preserves_append_order(store):
    _start(store)
    for index in range(5):
        store.append_messages("s1", [{"role": "user", "content": f"m{index}"}], run_id="r1")
    contents = [message["content"] for message in store.load_messages("s1")]
    assert contents == ["hi", "m0", "m1", "m2", "m3", "m4"]


# ── 有效：检查点 ────────────────────────────────────────────────────────────


def _checkpoint(message_position=3):
    return {"schema_version": 1, "message_position": message_position,
            "unfinished_calls": [], "pending_approvals": [], "subtask_refs": [],
            "budget": {"attempts": 0}}


def test_checkpoint_roundtrip_and_versions(store):
    store.create_session("s1", {})
    store.append_messages("s1", [{"role": "user", "content": "m1"},
                                 {"role": "user", "content": "m2"}])
    first = store.save_checkpoint("s1", _checkpoint(1))
    # 超界 position 被防御性夹取到落盘条数（A3）。
    second = store.save_checkpoint("s1", _checkpoint(99))

    assert (first, second) == (1, 2)
    latest = store.load_latest_checkpoint("s1")
    assert latest["version"] == 2
    assert latest["state"]["message_position"] == 2


# ── 有效：重启恢复 ──────────────────────────────────────────────────────────


def test_recover_interrupted_classifies_calls_after_restart(path):
    """模拟进程崩溃：不 finish_run 直接关库，重开后按状态机分类。"""
    store = SQLiteRuntimeStore(path)
    _start(store)
    running = _call("c1")
    prepared = _call("c2", name="read_file")
    store.commit_model_response("s1", "r1", "t1", _model_response(calls=[running]))
    store.start_tool_calls("r1", [running])
    store.commit_model_response("s1", "r1", "t2", _model_response(calls=[prepared]))
    store.close()

    store = SQLiteRuntimeStore(path)
    try:
        recovered = store.recover_interrupted("s1")
        assert recovered == [{"run_id": "r1", "session_id": "s1",
                              "status": "needs_reconciliation"}]
        assert store.get_tool_invocation("r1", "c1")["state"] == "unknown"
        assert store.get_tool_invocation("r1", "c1")["result"]["side_effect_unknown"] is True
        assert store.get_tool_invocation("r1", "c2")["state"] == "not_started"
    finally:
        store.close()


# ── 有效：事件与输入 ────────────────────────────────────────────────────────


def test_append_event_requires_running_run_and_increments_sequence(store):
    _start(store)
    event = RuntimeEvent("e1", "s1", "r1", "t1", 0, "probe", {"n": 1})
    saved = store.append_event(event)
    # begin_run 同事务先写 run_started（seq 1），探针事件续接为 seq 2。
    assert saved.sequence == 2
    probe = next(item for item in store.list_events("s1") if item["kind"] == "probe")
    assert probe["payload"] == {"n": 1}


def test_ui_event_cursor_pagination(store):
    store.create_session("s1", {})
    for index in range(3):
        store.append_ui_event("s1", {"kind": "msg", "n": index})

    first = store.ui_events_after("s1", 0, limit=2)
    assert len(first["events"]) == 2 and first["has_more"] is True
    second = store.ui_events_after("s1", first["cursor"], limit=2)
    assert len(second["events"]) == 1 and second["has_more"] is False


def test_session_input_acceptance_is_idempotent(store):
    store.create_session("s1", {})
    event = {"kind": "input"}
    saved, created = store.append_session_input("s1", "i1", "active", "hello", event)
    assert created is True and saved["sequence"] == 1

    again, created_again = store.append_session_input("s1", "i1", "active", "hello", event)
    assert again is None and created_again is False

    with pytest.raises(RequestIdConflict):
        store.append_session_input("s1", "i1", "active", "different", event)


def test_begin_run_consumes_input(store):
    store.create_session("s1", {})
    store.append_session_input("s1", "i1", "active", "hello", {"kind": "input"})
    store.begin_run("s1", "r1", [{"role": "user", "content": "hello"}], input_id="i1")

    record = store.get_session_input("s1", "i1")
    assert record["status"] == "consumed" and record["run_id"] == "r1"
    assert store.pending_session_inputs("s1") == []


def test_promote_queued_input(store):
    store.create_session("s1", {})
    store.append_session_input("s1", "i1", "queue", "later", {"kind": "input"})
    promoted = store.promote_session_input("s1", "i1", {"kind": "promoted"})
    assert promoted["sequence"] == 2
    assert store.pending_session_inputs("s1")[0]["kind"] == "steer"


def test_take_remove_and_update_pending_queue_input(store):
    store.create_session("s1", {})
    store.append_session_input("s1", "q1", "queue", "one", {"kind": "input"})
    store.append_session_input("s1", "q2", "queue", "two", {"kind": "input"})

    updated = store.update_pending_session_input("s1", "q1", "one-edited")
    assert updated["text"] == "one-edited"
    taken = store.take_pending_session_input("s1", "q1")
    assert taken["text"] == "one-edited"
    assert store.remove_pending_session_input("s1", "q2") is True
    assert store.pending_session_inputs("s1") == []
    assert store.take_pending_session_input("s1", "q1") is None
    assert store.update_pending_session_input("s1", "q1", "x") is None


def test_append_input_message_steer(store):
    _start(store)
    store.append_session_input("s1", "i1", "steer", "shift", {"kind": "input"},
                               request={"request_id": "i1", "session_id": "s1",
                                        "operation": "steer", "input_text": "shift"})
    store.append_input_message("s1", "r1", "i1", {"role": "user", "content": "shift"})

    assert store.load_messages("s1")[-1]["content"] == "shift"
    assert store.get_session_input("s1", "i1")["status"] == "consumed"


def test_accept_consumed_request(store):
    store.create_session("s1", {})
    saved = store.accept_consumed_request({
        "request_id": "req1", "session_id": "s1",
        "operation": "send", "input_text": "headless",
    })
    assert saved["status"] == "consumed"
    assert saved["request"]["input_text"] == "headless"
    assert store.pending_session_inputs("s1") == []


def test_domain_operation_bindings(store):
    _start(store)
    call = ToolCall("c1", "mcp", {}, domain="ctf", domain_operation_id="op1")
    store.commit_model_response("s1", "r1", "t1", _model_response(calls=[call]))

    bindings = store.domain_operation_bindings("r1")

    assert bindings[0]["call_id"] == "c1"
    assert bindings[0]["domain"] == "ctf"
    assert bindings[0]["operation_id"] == "op1"


def test_list_sessions_runs_and_invocations(store):
    _start(store)
    call = _call()
    store.commit_model_response("s1", "r1", "t1", _model_response(calls=[call]))

    session = store.list_sessions()[0]
    assert session["message_count"] == 2 and session["run_count"] == 1
    assert store.list_tool_invocations("r1")[0]["state"] == "prepared"


# ── 鲁棒 ────────────────────────────────────────────────────────────────────


def test_unknown_session_is_rejected(store):
    # 读接口用 None 表示不存在；写接口必须失败关闭。
    assert store.get_session("nope") is None
    with pytest.raises(RuntimeStoreError):
        store.append_messages("nope", [{"role": "user", "content": "x"}])


def test_second_run_on_same_session_is_rejected(store):
    _start(store)
    with pytest.raises(RuntimeStoreError):
        store.begin_run("s1", "r2", [{"role": "user", "content": "again"}])


def test_commit_model_response_requires_running_run(store):
    store.create_session("s1", {})
    with pytest.raises(RuntimeStoreError):
        store.commit_model_response("s1", "missing", "t1", _model_response())


def test_finish_tool_call_without_prepared_is_rejected(store):
    _start(store)
    with pytest.raises(RuntimeStoreError):
        store.finish_tool_call("r1", ToolResult("ghost", "bash", "x"))


def test_commit_tool_results_requires_prior_state(store):
    _start(store)
    call = _call()
    store.commit_model_response("s1", "r1", "t1", _model_response(calls=[call]))
    result = ToolResult("c1", "bash", "x")
    with pytest.raises(RuntimeStoreError):
        store.commit_tool_results("s1", "r1", [result], [])


def test_corrupt_session_metadata_raises(store):
    store.create_session("s1", {})
    store._db.execute("UPDATE sessions SET metadata_json='{bad' WHERE id='s1'")
    with pytest.raises(RuntimeStoreError):
        store.get_session("s1")


def test_corrupt_message_json_raises(store):
    store.create_session("s1", ())
    store.append_messages("s1", [{"role": "user", "content": "x"}])
    store._db.execute("UPDATE messages SET message_json='{bad' WHERE ordinal=0")
    with pytest.raises(RuntimeStoreError):
        store.load_messages("s1")


def test_checkpoint_validation_rejects_missing_fields(store):
    store.create_session("s1", {})
    with pytest.raises(RuntimeStoreError):
        store.save_checkpoint("s1", {"schema_version": 1})


def test_corrupt_checkpoint_raises(store):
    store.create_session("s1", {})
    store.save_checkpoint("s1", _checkpoint())
    store._db.execute("UPDATE checkpoints SET state_json='{bad'")
    with pytest.raises(RuntimeStoreError):
        store.load_latest_checkpoint("s1")


def test_newer_schema_is_refused(path):
    store = SQLiteRuntimeStore(path)
    store._db.execute("UPDATE schema_meta SET version=99")
    store.close()
    with pytest.raises(RuntimeStoreError):
        SQLiteRuntimeStore(path)


def test_failed_begin_run_rolls_back(store):
    store.create_session("s1", {})
    with pytest.raises(RuntimeStoreError):
        store.begin_run("s1", "r1", [{"role": "user", "content": "hello"}],
                        input_id="missing")

    assert store.get_session("s1")["status"] == "idle"
    assert store.list_runs("s1") == []
    assert store.load_messages("s1") == []
    # 失败路径必须释放租约，否则本次会话永久不可再运行。
    store.begin_run("s1", "r1", [{"role": "user", "content": "hello"}])
    assert store.get_session("s1")["status"] == "running"


def test_concurrent_appends_keep_ordinals_dense(store):
    _start(store)

    def worker(index):
        for step in range(50):
            store.append_messages("s1", [{"role": "user", "content": f"{index}-{step}"}],
                                  run_id="r1")

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(8)))

    messages = store.load_messages("s1")
    assert len(messages) == 1 + 8 * 50
    assert messages[0]["content"] == "hi"


# ── 高效 / 长会话 ───────────────────────────────────────────────────────────


def test_long_session_append_and_load(store):
    """20 天 × 20 轮 × 每轮 6 条 ≈ 2400 条：批写入与全量读取都要可用。"""
    _start(store)
    batch = [{"role": "user", "content": "x" * 80} for _ in range(6)]

    started = time.perf_counter()
    for _ in range(400):
        store.append_messages("s1", batch, run_id="r1")
    messages = store.load_messages("s1")
    elapsed = time.perf_counter() - started

    assert len(messages) == 1 + 400 * 6
    assert elapsed < 3.0


def test_checkpoint_lookup_does_not_grow_with_history(store):
    store.create_session("s1", {})
    for index in range(50):
        store.save_checkpoint("s1", _checkpoint(index))

    started = time.perf_counter()
    for _ in range(100):
        store.load_latest_checkpoint("s1")
    elapsed = time.perf_counter() - started

    assert elapsed < 0.5


def test_close_while_another_thread_reads_does_not_crash(path):
    """关闭存储时若有并发读，不能把进程带崩。

    原缺陷：``close()`` 不持 ``self._lock`` 就 ``db.close()``，并发线程可能正处在
    ``execute`` 中，释放底层连接直接触发进程级访问冲突（Windows 上是 0xC0000005
    access violation），不是可捕获的 Python 异常，CI 上表现为整轮 pytest 崩溃。
    修法：关闭前先取锁，与所有读写路径共用同一把锁。

    崩溃是进程级的，只能在子进程里观测：父进程只断言子进程正常退出。
    """
    script = (
        "import sys, threading, time\n"
        "from oi_core.storage import SQLiteRuntimeStore\n"
        "store = SQLiteRuntimeStore(sys.argv[1])\n"
        "store.create_session('s1', {})\n"
        "store.append_messages('s1', [{'role': 'user', 'content': 'm%d' % i}"
        " for i in range(200)])\n"
        "stop = threading.Event()\n"
        "def reader():\n"
        "    while not stop.is_set():\n"
        "        try:\n"
        "            store.load_messages('s1', limit=50)\n"
        "        except BaseException:\n"
        "            return\n"
        "threads = [threading.Thread(target=reader, daemon=True) for _ in range(4)]\n"
        "for t in threads:\n"
        "    t.start()\n"
        "time.sleep(0.05)\n"
        "store.close()\n"
        "stop.set()\n"
        "for t in threads:\n"
        "    t.join(timeout=5)\n"
        "print('survived')\n"
    )
    root = Path(__file__).resolve().parents[4]
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (
        str(root / "harness" / "src"), env.get("PYTHONPATH", ""))))
    result = subprocess.run(
        [sys.executable, "-c", script, str(path)],
        capture_output=True, text=True, timeout=120,
        cwd=root, env=env)
    # 未修复时子进程以 0xC0000005 崩溃退出；修复后应正常结束并打印标记。
    assert result.returncode == 0, (
        f"child crashed with exit code {result.returncode}: {result.stderr[-2000:]}")
    assert "survived" in result.stdout
