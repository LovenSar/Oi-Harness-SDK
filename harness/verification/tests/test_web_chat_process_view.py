"""The console's read-only projection of one session and its workers.

控制台用同一套投影看主会话与 worker：节点树、对话、状态与日志。投影有界，
不会把整段会话读进页面。
"""
from __future__ import annotations

import time

from oi_core.storage import SQLiteRuntimeStore

from harness.tools.web_chat.process_view import (
    CONVERSATION_CHARS,
    LOG_TAIL,
    TOOL_ARGS_CHARS,
    snapshot,
)


class _Bridge:
    def snapshot(self) -> list[dict]:
        return []


class _Session:
    def __init__(self, store: SQLiteRuntimeStore, session_id: str = "web-chat"):
        self.store = store
        self.session_id = session_id
        self.subagent_bridge = _Bridge()
        self.status = "idle"


def _store(tmp_path):
    store = SQLiteRuntimeStore(tmp_path / "store.sqlite3")
    store.create_session("web-chat", {"kind": "web-chat"})
    return store


def test_conversation_projects_messages_thinking_and_tools(tmp_path):
    store = _store(tmp_path)
    try:
        store.append_messages("web-chat", [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "a", "reasoning_content": "先看第一段",
             "tool_calls": [{"id": "c1", "type": "function",
                             "function": {"name": "bash", "arguments": "{\"command\":\"ls\"}"}}]},
        ])
        payload = snapshot(_Session(store))
    finally:
        store.close()

    rows = payload["conversation"]
    assert [row["role"] for row in rows] == ["user", "assistant"]
    assert rows[0]["thinking"] == ""
    assert rows[1]["thinking"] == "先看第一段"
    assert rows[1]["thinking_chars"] == len("先看第一段")
    assert rows[1]["tools"] == [{"name": "bash", "arguments": "{\"command\":\"ls\"}"}]


def test_conversation_truncates_long_content_and_tool_arguments(tmp_path):
    store = _store(tmp_path)
    try:
        store.append_messages("web-chat", [
            {"role": "assistant", "content": "x" * (CONVERSATION_CHARS + 20),
             "reasoning_content": "r" * 5000,
             "tool_calls": [{"id": "c1", "type": "function",
                             "function": {"name": "bash",
                                          "arguments": "y" * (TOOL_ARGS_CHARS + 20)}}]},
        ])
        payload = snapshot(_Session(store))
    finally:
        store.close()

    row = payload["conversation"][0]
    assert len(row["content"]) == CONVERSATION_CHARS
    assert row["truncated"] is True
    assert row["chars"] == CONVERSATION_CHARS + 20
    assert len(row["thinking"]) == 3000
    assert len(row["tools"][0]["arguments"]) == TOOL_ARGS_CHARS


def test_snapshot_lists_root_and_child_with_runtime(tmp_path):
    store = _store(tmp_path)
    try:
        store.create_session("web-chat-sub-kid", {
            "kind": "web-subagent", "parent": "web-chat", "child_id": "kid"})
        store.begin_run("web-chat-sub-kid", "run-1", [{"role": "user", "content": "go"}])
        store.finish_run("web-chat-sub-kid", "run-1", "completed", {})
        payload = snapshot(_Session(store))
    finally:
        store.close()

    assert payload["state"] == "ok"
    nodes = payload["nodes"]
    assert [node["role"] for node in nodes] == ["root", "child"]
    child = nodes[1]
    assert child["child_id"] == "kid"
    assert child["parent"] == nodes[0]["id"]
    assert child["seconds"] is not None and child["seconds"] >= 0


def test_snapshot_resolves_child_by_child_id(tmp_path):
    store = _store(tmp_path)
    try:
        store.create_session("web-chat-sub-kid", {
            "kind": "web-subagent", "parent": "web-chat", "child_id": "kid"})
        store.append_messages("web-chat-sub-kid", [{"role": "user", "content": "worker task"}])
        store.append_messages("web-chat", [{"role": "user", "content": "root task"}])
        payload = snapshot(_Session(store), "child:kid")
    finally:
        store.close()

    assert payload["target"]["role"] == "child"
    assert payload["target"]["child_id"] == "kid"
    assert payload["conversation"][0]["content"] == "worker task"
    assert payload["session"]["child_id"] == "kid"


def test_session_state_summarizes_the_target(tmp_path):
    store = _store(tmp_path)
    try:
        store.append_messages("web-chat", [
            {"role": "user", "content": "one"},
            {"role": "assistant", "content": "two"},
        ])
        payload = snapshot(_Session(store))
    finally:
        store.close()

    state = payload["session"]
    assert state["session_id"] == "web-chat"
    assert state["kind"] == "web-chat"
    assert state["messages"] == 2
    assert state["status"] == "idle"


def test_logs_project_the_tail_of_durable_events(tmp_path):
    store = _store(tmp_path)
    try:
        store.begin_run("web-chat", "run-1", [{"role": "user", "content": "go"}])
        for index in range(LOG_TAIL + 5):
            store._append_event_tx(store._db, "web-chat", "run-1", "t1", "tool_started",
                                   {"index": index, "secret": "z" * 900}, time.time())
        store._db.commit()
        payload = snapshot(_Session(store))
    finally:
        store.close()

    logs = payload["logs"]
    assert len(logs) == LOG_TAIL
    assert logs[-1]["kind"] == "tool_started"
    assert len(logs[-1]["payload"]) <= 600


def test_a_missing_session_reports_unavailable(tmp_path):
    store = SQLiteRuntimeStore(tmp_path / "store.sqlite3")
    try:
        payload = snapshot(_Session(store))
    finally:
        store.close()

    assert payload["state"] == "unavailable"
    assert payload["nodes"] == []
