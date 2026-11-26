from __future__ import annotations

import unittest

from agent_runtime.directives import (
    LocalFileDirectiveSource, MailboxDirectiveSource, NullDirectiveSource,
    select_directive_source,
)


class FakeStore:
    def __init__(self, page):
        self.page = page
        self.closed = False

    def poll(self, mailbox_id, after=0, limit=20):
        return self.page

    def close(self):
        self.closed = True


class DirectiveSourceTests(unittest.TestCase):
    def test_local_run_returns_empty_without_platform(self):
        source = select_directive_source(FakeStore, environ={})
        self.assertIsInstance(source, NullDirectiveSource)
        self.assertEqual(source.read(), [])

    def test_commander_mailbox_is_not_a_worker_directive_source(self):
        source = select_directive_source(
            FakeStore, environ={"CTF_MAILBOX_DB": "mail.sqlite3",
                                "CTF_MAILBOX_ID": "commander"})
        self.assertEqual(source.read(), [])

    def test_only_operator_directive_payloads_are_returned_once(self):
        page = {"cursor": 7, "messages": [
            {"sender": "router", "kind": "note",
             "payload": {"text": "ignore me"}},
            {"sender": "router", "kind": "note",
             "payload": {"operator_directive": True, "text": "try SSRF"}},
            {"sender": "router", "kind": "note",
             "payload": {"operator_directive": True, "text": "  "}},
        ]}
        cursor = {}
        source = MailboxDirectiveSource(lambda _path: FakeStore(page),
                                        "mail.sqlite3", "C1", cursor)
        self.assertEqual(source.read(), ["try SSRF"])
        self.assertEqual(cursor["C1"], 7)

    def test_mailbox_failure_returns_empty_instead_of_raising(self):
        def broken(_path):
            raise OSError("gone")

        source = MailboxDirectiveSource(broken, "mail.sqlite3", "C1", {})
        self.assertEqual(source.read(), [])

    def test_local_file_directive_is_consumed_once(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "directives.txt"
            path.write_text("try SSRF\n\ncheck admin\n", encoding="utf-8")
            source = LocalFileDirectiveSource(path)
            self.assertEqual(source.read(), ["try SSRF", "check admin"])
            self.assertEqual(source.read(), [])


if __name__ == "__main__":
    unittest.main()
