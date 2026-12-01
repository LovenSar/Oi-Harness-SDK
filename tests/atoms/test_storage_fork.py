"""Session fork and non-destructive rewind over the durable message ledger."""
from __future__ import annotations

import pytest

from oi_core.storage import SQLiteRuntimeStore
from oi_core.storage_common import RuntimeStoreError


@pytest.fixture
def store(tmp_path):
    db = SQLiteRuntimeStore(tmp_path / "runtime.sqlite3")
    yield db
    db.close()


def _seed(store, session="s1", count=3):
    messages = [{"role": "user" if index % 2 == 0 else "assistant",
                 "content": f"message {index}"} for index in range(count)]
    store.create_session(session, {"workspace": "/tmp"}, messages)
    return messages


class TestForkSession:
    def test_fork_copies_the_whole_conversation(self, store):
        messages = _seed(store)
        result = store.fork_session("s1", "fork-1")
        assert result["message_count"] == 3
        assert store.get_session("fork-1")["status"] == "idle"
        assert store.load_messages("fork-1") == messages
        assert store.list_runs("fork-1") == []
        metadata = store.get_session("fork-1")["metadata"]
        assert metadata == {"workspace": "/tmp"}
        assert result["source_session_id"] == "s1"

    def test_fork_prefix_is_exclusive_and_renumbered(self, store):
        _seed(store, count=4)
        result = store.fork_session("s1", "fork-2", up_to_ordinal=2)
        assert result["message_count"] == 2
        assert [item["content"] for item in store.load_messages("fork-2")] == [
            "message 0", "message 1"]
        assert store.message_max_ordinal("fork-2") == 1

    def test_the_source_session_is_never_mutated(self, store):
        messages = _seed(store, count=3)
        store.fork_session("s1", "fork-3", up_to_ordinal=1)
        assert store.load_messages("s1") == messages
        assert store.message_max_ordinal("s1") == 2

    def test_fork_remaps_compact_summary_scope_when_source_ordinals_have_gaps(self, store):
        _seed(store, count=5)
        store.append_messages("s1", [{
            "role": "assistant", "content": "[COMPACTED CONTEXT]\\nsummary",
            "_summary_scope": {"start": 0, "end": 4},
        }], source="summary")
        store.append_messages("s1", [{
            "role": "user", "content": "message after the summary",
        }])
        # Simulate messages moved from the hot table to messages_archive.
        with store._transaction() as db:
            rows = db.execute(
                "SELECT session_id, ordinal, run_id, source, message_json, created_at "
                "FROM messages WHERE session_id=? AND ordinal IN (0,1)",
                ("s1",)).fetchall()
            for row in rows:
                db.execute(
                    "INSERT INTO messages_archive "
                    "(session_id, ordinal, run_id, source, message_json, created_at, archived_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (*tuple(row), 0.0))
            db.execute("DELETE FROM messages WHERE session_id=? AND ordinal IN (0,1)",
                       ("s1",))

        store.fork_session("s1", "fork-summary")
        resumed = store.load_messages_for_resume("fork-summary")
        assert [item.get("content") for item in resumed] == [
            "[COMPACTED CONTEXT]\\nsummary", "message after the summary"]

    def test_a_fork_can_start_a_run(self, store):
        _seed(store)
        store.fork_session("s1", "fork-4")
        store.begin_run("fork-4", "run-fork", [{"role": "user", "content": "next"}])
        assert store.get_session("fork-4")["status"] == "running"
        assert len(store.list_runs("fork-4")) == 1

    def test_fork_rejects_a_prefix_that_splits_a_native_tool_call(self, store):
        store.create_session("tool-session", {}, [
            {"role": "user", "content": "run the tool"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call-1", "type": "function",
                 "function": {"name": "bash", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "call-1", "content": "done"},
            {"role": "assistant", "content": "finished"},
        ])
        with pytest.raises(RuntimeStoreError, match="unresolved tool calls"):
            store.fork_session("tool-session", "unsafe-prefix", up_to_ordinal=2)
        store.fork_session("tool-session", "complete-prefix", up_to_ordinal=3)
        assert len(store.load_messages("complete-prefix")) == 3

    def test_duplicate_target_is_rejected(self, store):
        _seed(store)
        store.fork_session("s1", "fork-5")
        with pytest.raises(RuntimeStoreError):
            store.fork_session("s1", "fork-5")

    def test_a_running_source_is_rejected(self, store):
        store.create_session("s2", {})
        store.begin_run("s2", "r2", [{"role": "user", "content": "working"}])
        with pytest.raises(RuntimeStoreError):
            store.fork_session("s2", "fork-6")

    def test_waiting_approval_source_is_rejected(self, store):
        store.create_session("s-waiting", {})
        with store._transaction() as db:
            db.execute("UPDATE sessions SET status='waiting_approval' WHERE id=?",
                       ("s-waiting",))
        with pytest.raises(RuntimeStoreError, match="unless it is idle"):
            store.fork_session("s-waiting", "fork-waiting")

    def test_concurrent_forks_with_same_target_have_one_winner(self, store):
        from concurrent.futures import ThreadPoolExecutor

        _seed(store, count=3)

        def fork():
            try:
                return store.fork_session("s1", "fork-race")["session_id"]
            except RuntimeStoreError:
                return "rejected"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _index: fork(), range(2)))
        assert results.count("fork-race") == 1
        assert results.count("rejected") == 1
        assert store.load_messages("fork-race") == store.load_messages("s1")


class TestRewindSession:
    def test_rewind_forks_the_prefix_and_keeps_the_original(self, store):
        messages = _seed(store, count=3)
        result = store.rewind_session("s1", 2)
        assert result["message_count"] == 2
        assert store.load_messages(result["session_id"]) == messages[:2]
        assert store.load_messages("s1") == messages

    def test_rewind_accepts_an_explicit_target_id(self, store):
        _seed(store, count=2)
        result = store.rewind_session("s1", 1, new_session_id="rewound")
        assert result["session_id"] == "rewound"
        assert len(store.load_messages("rewound")) == 1

    def test_default_rewind_id_uses_full_uuid(self, store):
        _seed(store, count=1)
        result = store.rewind_session("s1", 1)
        suffix = result["session_id"].removeprefix("s1-rewind-")
        assert len(suffix) == 32
        assert len(store.load_messages(result["session_id"])) == 1
