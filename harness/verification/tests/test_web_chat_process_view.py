"""The process console's read-only projection of one session.

The console shows a session tree plus per-turn metrics. The thinking of the
selected session is projected as bounded text blocks, newest first.
"""
from __future__ import annotations

from oi_core.storage import SQLiteRuntimeStore

from harness.tools.web_chat.process_view import (
    THINKING_BLOCK_CHARS,
    THINKING_BLOCKS,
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


def test_thinking_is_projected_newest_first(tmp_path):
    store = _store(tmp_path)
    try:
        store.append_messages("web-chat", [
            {"role": "assistant", "content": "a",
             "reasoning_content": "先看第一段"},
            {"role": "assistant", "content": "b",
             "reasoning_content": "第二段"},
        ])
        payload = snapshot(_Session(store))
    finally:
        store.close()

    blocks = payload["thinking"]
    assert [block["text"] for block in blocks] == ["第二段", "先看第一段"]
    assert all(block["truncated"] is False for block in blocks)


def test_a_session_without_thinking_projects_nothing(tmp_path):
    store = _store(tmp_path)
    try:
        store.append_messages("web-chat", [{"role": "user", "content": "hi"},
                                           {"role": "assistant", "content": "ok"}])
        payload = snapshot(_Session(store))
    finally:
        store.close()

    assert payload["thinking"] == []


def test_thinking_is_truncated_and_bounded(tmp_path):
    store = _store(tmp_path)
    try:
        store.append_messages("web-chat", [
            {"role": "assistant", "content": "a",
             "reasoning_content": "x" * (THINKING_BLOCK_CHARS + 500)},
        ])
        payload = snapshot(_Session(store))
    finally:
        store.close()

    block = payload["thinking"][0]
    assert len(block["text"]) == THINKING_BLOCK_CHARS
    assert block["truncated"] is True
    assert block["chars"] == THINKING_BLOCK_CHARS + 500


def test_only_the_recent_thinking_blocks_are_returned(tmp_path):
    store = _store(tmp_path)
    try:
        store.append_messages("web-chat", [
            {"role": "assistant", "content": str(index),
             "reasoning_content": f"第{index}段"}
            for index in range(THINKING_BLOCKS + 5)
        ])
        payload = snapshot(_Session(store))
    finally:
        store.close()

    blocks = payload["thinking"]
    assert len(blocks) == THINKING_BLOCKS
    assert blocks[0]["text"] == f"第{THINKING_BLOCKS + 4}段"


def test_a_missing_session_reports_unavailable(tmp_path):
    store = SQLiteRuntimeStore(tmp_path / "store.sqlite3")
    try:
        payload = snapshot(_Session(store))
    finally:
        store.close()

    assert payload["state"] == "unavailable"
    assert payload["nodes"] == []
