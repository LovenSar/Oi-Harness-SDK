"""Cancellation prevents late tool results from creating new approvals."""
import tempfile
import unittest
from pathlib import Path

from aovs.store import Store
from aovs.util import AppError


class ApprovalCancellation(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = Store(Path(temporary.name) / 'db.sqlite3')
        self.pid = self.store.create_project('approval fixture')['id']
        self.rid = self.store.create_run(self.pid, 'test', ['demo'])['id']

    def test_late_tool_cannot_create_or_replay_approval_after_cancel(self):
        prior = self.store.request_approval(self.rid, 'write_file', {}, 'prior')
        self.store.update_run(self.rid, status='cancelled')
        for opid in ('late', 'prior'):
            with self.subTest(opid=opid), self.assertRaises(AppError) as raised:
                self.store.request_approval(self.rid, 'write_file', {}, opid)
            self.assertEqual(raised.exception.code, 'stopped')
        self.assertEqual([a['id'] for a in self.store.approvals(self.pid)], [prior['id']])
        self.assertEqual(self.store.run(self.rid)['status'], 'cancelled')

    def test_manual_acceptance_states_keep_approval_support(self):
        for status in ('running', 'reviewing', 'paused', 'interrupted', 'needs_review'):
            with self.subTest(status=status):
                self.store.update_run(self.rid, status=status)
                approval = self.store.request_approval(self.rid, 'protected_tests', {}, status)
                self.assertEqual(approval['status'], 'pending')
                self.assertEqual(self.store.run(self.rid)['status'], status)


if __name__ == '__main__':
    unittest.main()
