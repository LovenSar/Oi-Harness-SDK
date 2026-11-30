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
        assert metadata["forked_from"] == "s1"
        assert metadata["workspace"] == "/tmp"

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

    def test_a_fork_can_start_a_run(self, store):
        _seed(store)
        store.fork_session("s1", "fork-4")
        store.begin_run("fork-4", "run-fork", [{"role": "user", "content": "next"}])
        assert store.get_session("fork-4")["status"] == "running"
        assert len(store.list_runs("fork-4")) == 1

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
