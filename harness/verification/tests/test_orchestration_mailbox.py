from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import threading
import time

import pytest

from oi_core.orchestration import (
    MAX_MESSAGE_CHARS, MailboxError, MailboxStore, send_message,
)
from oi_core.orchestration import mailbox as mailbox_module


@pytest.fixture()
def store(tmp_path):
    instance = MailboxStore(tmp_path / "mail" / "mailbox.db")
    yield instance
    instance.close()


def test_post_and_poll_are_ordered_by_sequence(store):
    first = store.post("worker-1", sender="router", kind="directive",
                       payload={"action": "continue"})
    second = store.post("worker-1", sender="router", kind="directive",
                        payload={"action": "extend"})
    page = store.poll("worker-1")
    assert [message["seq"] for message in page["messages"]] == [
        first["seq"], second["seq"]]
    assert page["messages"][0]["payload"] == {"action": "continue"}
    assert page["cursor"] == second["seq"]
    assert page["has_more"] is False


def test_poll_uses_the_cursor_for_forward_pages(store):
    ids = [store.post("worker-1", sender="router", kind="note")["seq"]
           for _ in range(5)]
    first = store.poll("worker-1", after=0, limit=2)
    assert [message["seq"] for message in first["messages"]] == ids[:2]
    assert first["has_more"] is True
    second = store.poll("worker-1", after=first["cursor"], limit=2)
    assert [message["seq"] for message in second["messages"]] == ids[2:4]
    assert second["has_more"] is True
    third = store.poll("worker-1", after=second["cursor"], limit=2)
    assert [message["seq"] for message in third["messages"]] == ids[4:]
    assert third["has_more"] is False


def test_mailboxes_are_isolated(store):
    store.post("worker-1", sender="router", kind="directive")
    assert store.poll("worker-2")["messages"] == []


def test_consume_is_idempotent_and_filters_unconsumed(store):
    first = store.post("worker-1", sender="router", kind="directive")
    second = store.post("worker-1", sender="router", kind="directive")
    assert store.consume("worker-1", first["seq"]) == 1
    assert store.consume("worker-1", first["seq"]) == 0
    pending = store.poll("worker-1", unconsumed=True)
    assert [message["seq"] for message in pending["messages"]] == [second["seq"]]
    assert pending["messages"][0]["consumed_at"] is None
    assert store.consume("worker-1", 0) == 0


def test_consume_does_not_touch_another_mailbox(store):
    store.post("worker-1", sender="router", kind="directive")
    store.post("worker-2", sender="router", kind="directive")
    store.consume("worker-1", 10_000)
    assert store.poll("worker-2", unconsumed=True)["messages"]


def test_store_persists_across_instances(tmp_path):
    path = tmp_path / "mailbox.db"
    first = MailboxStore(path)
    record = first.post("worker-1", sender="router", kind="directive",
                        payload={"action": "park"})
    wal_path = Path(str(path) + "-wal")
    assert wal_path.stat().st_size > 0
    first.close()
    assert not wal_path.exists() or wal_path.stat().st_size == 0
    second = MailboxStore(path)
    try:
        page = second.poll("worker-1")
        assert page["messages"][0]["seq"] == record["seq"]
        assert page["messages"][0]["payload"] == {"action": "park"}
        assert second._db.execute(
            "PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        second.close()


def test_close_is_fast_with_a_reader_and_recovers_committed_wal_data(tmp_path):
    path = tmp_path / "close-with-reader.db"
    writer = MailboxStore(path)
    writer._db.execute("PRAGMA wal_autocheckpoint=0")
    writer.post("worker-1", sender="router", kind="directive",
                payload={"seq": 1})
    reader = sqlite3.connect(path, timeout=0.1)
    writer_closed = False
    try:
        reader.execute("BEGIN")
        reader.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        writer.post("worker-1", sender="router", kind="directive",
                    payload={"seq": 2})

        started = time.monotonic()
        writer.close()
        writer_closed = True
        assert time.monotonic() - started < 1.0
        with pytest.raises(sqlite3.ProgrammingError):
            writer._db.execute("SELECT 1")
    finally:
        reader.close()
        if not writer_closed:
            writer.close()

    recovered = MailboxStore(path)
    try:
        messages = recovered.poll("worker-1")["messages"]
        assert [message["payload"] for message in messages] == [
            {"seq": 1}, {"seq": 2}]
        assert recovered._db.execute(
            "PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        recovered.close()


def test_two_readers_see_the_same_stream(tmp_path):
    path = tmp_path / "mailbox.db"
    writer = MailboxStore(path)
    reader = MailboxStore(path)
    try:
        writer.post("worker-1", sender="router", kind="directive")
        assert len(reader.poll("worker-1")["messages"]) == 1
        writer.post("worker-1", sender="router", kind="directive")
        assert len(reader.poll("worker-1")["messages"]) == 2
    finally:
        reader.close()
        writer.close()


def test_invalid_names_and_payloads_are_rejected(store):
    with pytest.raises(MailboxError):
        store.post("", sender="router", kind="directive")
    with pytest.raises(MailboxError):
        store.post("worker-1", sender="", kind="directive")
    with pytest.raises(MailboxError):
        store.post("worker-1", sender="router", kind="")
    with pytest.raises(MailboxError):
        store.post("worker-1", sender="router", kind="directive",
                   payload={"bad": object()})
    with pytest.raises(MailboxError):
        store.post("worker-1", sender="router", kind="directive",
                   payload=[])  # type: ignore[arg-type]
    with pytest.raises(MailboxError):
        store.post("worker-1", sender="router", kind="directive",
                   payload={"text": "x" * (mailbox_module.MAX_PAYLOAD_CHARS + 1)})


def test_poll_clamps_a_non_positive_limit(store):
    store.post("worker-1", sender="router", kind="directive")
    page = store.poll("worker-1", limit=0)
    assert len(page["messages"]) == 1
    assert mailbox_module.MAX_LIMIT >= 1


def test_take_returns_pending_messages_and_acknowledges_them(store):
    first = store.post("worker-1", sender="router", kind="directive")
    second = store.post("worker-1", sender="router", kind="directive")
    taken = store.take("worker-1")
    assert [message["seq"] for message in taken["messages"]] == [
        first["seq"], second["seq"]]
    assert store.take("worker-1")["messages"] == []
    assert store.poll("worker-1")["messages"][-1]["seq"] == second["seq"]


def test_take_bounds_a_batch_and_leaves_the_rest_pending(store):
    ids = [store.post("worker-1", sender="router", kind="directive")["seq"]
           for _ in range(3)]
    first = store.take("worker-1", limit=2)
    assert [message["seq"] for message in first["messages"]] == ids[:2]
    second = store.take("worker-1", limit=2)
    assert [message["seq"] for message in second["messages"]] == ids[2:]


def test_send_message_posts_a_bounded_note(tmp_path):
    path = tmp_path / "mailbox.sqlite3"
    record = send_message(
        path, sender="C1", recipient="C2", text="  use the\nleaked key ",
        kind="question", extra={"worker_id": "worker-1", "ignored": 5})
    assert record["mailbox"] == "C2"
    assert record["sender"] == "C1"
    assert record["kind"] == "question"
    assert record["payload"] == {
        "text": "use the leaked key", "to": "C2", "worker_id": "worker-1"}
    store = MailboxStore(path)
    try:
        assert store.poll("C2")["messages"][0]["seq"] == record["seq"]
    finally:
        store.close()


def test_send_message_normalizes_the_commander_alias(tmp_path):
    record = send_message(tmp_path / "mailbox.sqlite3", sender="C1",
                          recipient="commander", text="stuck on the parser")
    assert record["mailbox"] == "router"
    assert record["payload"]["to"] == "router"


def test_send_message_rejects_self_messages_and_bad_input(tmp_path):
    path = tmp_path / "mailbox.sqlite3"
    with pytest.raises(MailboxError):
        send_message(path, sender="C1", recipient="C1", text="hi")
    with pytest.raises(MailboxError):
        send_message(path, sender="C1", recipient="C2", text="   ")
    with pytest.raises(MailboxError):
        send_message(path, sender="C1", recipient="C2",
                     text="x" * (MAX_MESSAGE_CHARS + 1))
    with pytest.raises(MailboxError):
        send_message(path, sender="C1", recipient="C2", text="hi", kind="shout")
    with pytest.raises(MailboxError):
        send_message(path, sender="", recipient="C2", text="hi")


def test_created_at_is_recorded(store):
    record = store.post("worker-1", sender="router", kind="directive",
                        created_at=123.5)
    assert record["created_at"] == 123.5
    assert store.poll("worker-1")["messages"][0]["created_at"] == 123.5


def test_concurrent_take_across_multiple_stores_never_duplicates(tmp_path):
    path = tmp_path / "concurrent_mailbox.db"
    total = 60
    producer = MailboxStore(path)
    try:
        expected = [
            producer.post("worker-1", sender="router", kind="note", payload={"i": i})["seq"]
            for i in range(total)
        ]
    finally:
        producer.close()

    workers = 6
    barrier = threading.Barrier(workers)

    def drain() -> list[int]:
        client = MailboxStore(path)
        seqs: list[int] = []
        try:
            barrier.wait(timeout=5)
            while True:
                page = client.take("worker-1", limit=1)
                if not page["messages"]:
                    break
                seqs.extend(msg["seq"] for msg in page["messages"])
        finally:
            client.close()
        return seqs

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = [f.result() for f in [pool.submit(drain) for _ in range(workers)]]

    taken = [seq for chunk in results for seq in chunk]
    assert len(taken) == total
    assert len(set(taken)) == total
    assert sorted(taken) == expected


def test_concurrent_take_and_post_on_shared_store(tmp_path):
    store = MailboxStore(tmp_path / "shared_mailbox.db")
    try:
        producers = 2
        per_producer = 25
        consumers = 4
        start = threading.Barrier(producers + consumers)
        done_producers = threading.Event()
        posted: list[int] = []
        posted_lock = threading.Lock()

        def produce(pid: int) -> None:
            start.wait(timeout=5)
            for i in range(per_producer):
                rec = store.post(
                    "worker-1", sender=f"p{pid}", kind="note", payload={"i": i},
                )
                with posted_lock:
                    posted.append(rec["seq"])

        def consume() -> list[int]:
            start.wait(timeout=5)
            seen: list[int] = []
            while True:
                page = store.take("worker-1", limit=2)
                if page["messages"]:
                    seen.extend(msg["seq"] for msg in page["messages"])
                elif done_producers.is_set():
                    tail = store.take("worker-1", limit=10)
                    if not tail["messages"]:
                        break
                    seen.extend(msg["seq"] for msg in tail["messages"])
            return seen

        with ThreadPoolExecutor(max_workers=producers + consumers) as pool:
            prod_futures = [pool.submit(produce, pid) for pid in range(producers)]
            cons_futures = [pool.submit(consume) for _ in range(consumers)]
            for f in prod_futures:
                f.result()
            done_producers.set()
            taken = [seq for f in cons_futures for seq in f.result()]

        assert len(posted) == producers * per_producer
        assert len(taken) == len(posted)
        assert len(set(taken)) == len(posted)
        assert sorted(taken) == sorted(posted)
    finally:
        store.close()
