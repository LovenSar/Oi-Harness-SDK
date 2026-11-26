"""Broadcast fan-out and stop/resume routing for the mailbox."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_runtime.orchestration.mailbox import (
    MAX_MESSAGE_CHARS,
    MESSAGE_KINDS,
    MailboxError,
    MailboxStore,
    route_worker_message,
    send_message,
)


class BroadcastTests(unittest.TestCase):
    def test_star_fans_out_and_direct_post_stays_point_to_point(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = MailboxStore(Path(temporary) / "mail.sqlite")
            broadcast = store.post(
                "*", sender="router", kind="note", payload={"text": "all"},
                resolver=lambda: ["w1", "w2", "w3"])
            direct = store.post("w1", sender="router", kind="note", payload={"text": "only"})
            self.assertEqual(len(broadcast["messages"]), 3)
            boxes = []
            for name in ("w1", "w2", "w3"):
                page = store.poll(name)
                boxes.append([item["payload"]["text"] for item in page["messages"]])
            self.assertEqual(boxes[0], ["all", "only"])
            self.assertEqual(boxes[1], ["all"])
            self.assertEqual(boxes[2], ["all"])
            self.assertEqual(direct["mailbox"], "w1")
            store.close()

    def test_broadcast_shares_one_correlation_id_and_kind(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = MailboxStore(Path(temporary) / "mail.sqlite")
            posted = store.post(
                "*", sender="router", kind="answer", payload={"text": "same"},
                resolver=lambda: ["w1", "w2"])
            ids = {item["payload"]["correlation_id"] for item in posted["messages"]}
            kinds = {item["kind"] for item in posted["messages"]}
            self.assertEqual(ids, {posted["correlation_id"]})
            self.assertEqual(kinds, {"answer"})
            self.assertEqual(MESSAGE_KINDS, frozenset({"note", "question", "answer"}))
            with self.assertRaises(MailboxError):
                store.post("*", sender="router", kind="command",
                           resolver=lambda: ["w1"])
            store.close()

    def test_stopped_worker_resumes_and_running_worker_queues(self):
        queued: list[str] = []
        running = route_worker_message(
            running=True, instruction="next tool", queue=queued)
        self.assertEqual(running["action"], "queue")
        self.assertIsNone(running["prompt"])
        self.assertFalse(running["interrupt"])
        self.assertEqual(queued, ["next tool"])
        stopped = route_worker_message(
            running=False, instruction="new prompt", queue=queued)
        self.assertEqual(stopped["action"], "resume")
        self.assertEqual(stopped["prompt"], "new prompt")
        self.assertEqual(queued, ["next tool"])

    def test_empty_resolver_posts_nothing(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = MailboxStore(Path(temporary) / "mail.sqlite")
            posted = store.post(
                "*", sender="router", kind="note", payload={"text": "none"},
                resolver=lambda: [])
            self.assertEqual(posted["messages"], [])
            self.assertEqual(store.poll("w1")["messages"], [])
            store.close()

    def test_send_message_limits_and_schema_are_unchanged(self):
        source = Path("oi_core/orchestration/mailbox.py").read_text(encoding="utf-8")
        self.assertIn("cannot send a message to the sender", source)
        self.assertIn(str(MAX_MESSAGE_CHARS), source)
        self.assertNotIn("ALTER TABLE", source)
        self.assertEqual(source.count("CREATE TABLE"), 1)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "mail.sqlite"
            with self.assertRaises(MailboxError):
                send_message(path, sender="a", recipient="a", text="self")
            with self.assertRaises(MailboxError):
                send_message(path, sender="a", recipient="b", text="x" * (MAX_MESSAGE_CHARS + 1))


if __name__ == "__main__":
    unittest.main()
