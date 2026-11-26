"""Causal history stays correct without rescanning every retained event."""
import json
import tempfile
import unittest
from pathlib import Path

from aovs.research import ResearchStore


class EventHistoryCost(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'research.sqlite3'
        self.store = ResearchStore(self.path)
        self.pid = self.store.create_project('first')['id']
        self.other = self.store.create_project('other')['id']
        self.rid = self.store.create_run(self.pid, 'one', ['demo'])['id']
        self.sibling = self.store.create_run(self.pid, 'two', ['demo'])['id']
        self.foreign = self.store.create_run(self.other, 'three', ['demo'])['id']

    def causal(self, rid):
        with self.store.connect() as c:
            return [dict(row) for row in c.execute('''SELECT ce.* FROM causal_events ce
                JOIN events e ON e.id=ce.event_id WHERE e.run_id=? ORDER BY ce.event_id''', (rid,))]

    def test_project_clock_and_run_parent_are_independent(self):
        self.store.event(self.rid, 'one', {})
        self.store.event(self.foreign, 'foreign', {})
        self.store.event(self.sibling, 'sibling', {})
        self.store.event(self.rid, 'two', {})
        rows = self.causal(self.rid)
        self.assertEqual([r['logical_clock'] for r in rows], [1, 3, 5])
        self.assertEqual([json.loads(r['parents']) for r in rows],
                         [[], [rows[0]['event_id']], [rows[1]['event_id']]])
        self.assertEqual(self.causal(self.foreign)[-1]['logical_clock'], 2)

    def test_legacy_event_without_causal_row_is_not_a_parent(self):
        prior = self.causal(self.rid)[-1]['event_id']
        with self.store.transaction() as c:
            c.execute("INSERT INTO events(run_id,time,kind,data) VALUES(?,'old','legacy','{}')", (self.rid,))
        self.store.event(self.rid, 'new', {})
        self.assertEqual(json.loads(self.causal(self.rid)[-1]['parents']), [prior])

    def test_reopened_legacy_database_has_bounded_event_write_work(self):
        # Build retained history in one transaction. SQLite VM steps are stable
        # enough to enforce an algorithmic bound without timing a busy machine.
        with self.store.transaction() as c:
            for index in range(12000):
                rid, pid = (self.rid, self.pid) if index % 2 else (self.foreign, self.other)
                cursor = c.execute("INSERT INTO events(run_id,time,kind,data) VALUES(?,'old','retained','{}')", (rid,))
                c.execute("INSERT INTO causal_events VALUES(?,?,?,'[]')", (cursor.lastrowid, pid, index+10))
            c.execute('DROP INDEX causal_project_clock')
        self.store = ResearchStore(self.path)
        with self.store.transaction() as c:
            expected_parent = c.execute('SELECT MAX(id) FROM events WHERE run_id=?', (self.rid,)).fetchone()[0]
            expected_clock = c.execute('SELECT MAX(logical_clock)+1 FROM causal_events WHERE project_id=?', (self.pid,)).fetchone()[0]
            ticks = 0
            def progress():
                nonlocal ticks
                ticks += 1
                return int(ticks > 100)
            c.set_progress_handler(progress, 100)
            try:
                self.store.event_tx(c, self.rid, 'latest', {})
            finally:
                c.set_progress_handler(None, 0)
        row = self.causal(self.rid)[-1]
        self.assertEqual(row['logical_clock'], expected_clock)
        self.assertEqual(json.loads(row['parents']), [expected_parent])

    def test_long_legacy_tail_preserves_parent_then_restores_bounded_writes(self):
        prior = self.causal(self.rid)[-1]['event_id']
        with self.store.transaction() as c:
            c.executemany("INSERT INTO events(run_id,time,kind,data) VALUES(?,'old','legacy','{}')",
                          [(self.rid,)] * 12000)
        self.store.event(self.rid, 'first-after-legacy', {})
        first = self.causal(self.rid)[-1]
        self.assertEqual(json.loads(first['parents']), [prior])
        with self.store.transaction() as c:
            ticks = 0
            def progress():
                nonlocal ticks
                ticks += 1
                return int(ticks > 100)
            c.set_progress_handler(progress, 100)
            try:
                self.store.event_tx(c, self.rid, 'second-after-legacy', {})
            finally:
                c.set_progress_handler(None, 0)
        self.assertEqual(json.loads(self.causal(self.rid)[-1]['parents']), [first['event_id']])


if __name__ == '__main__':
    unittest.main()
