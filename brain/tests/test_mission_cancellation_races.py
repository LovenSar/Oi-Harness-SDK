"""Deterministic interleavings at mission authorization boundaries."""
from unittest.mock import patch

from aovs.util import AppError
from test_unattended import Base


class MissionCancellationRaceTests(Base):
    def after_guard(self, action):
        original = self.m.guard_run

        def guarded(rid):
            original(rid)
            action()

        return patch.object(self.m, 'guard_run', side_effect=guarded)

    def test_denied_tool_cannot_reopen_cancelled_mission(self):
        mission, run = self.launch()
        with self.after_guard(lambda: self.m.action(mission['id'], 'cancel')):
            with self.assertRaises(AppError):
                self.m.guard_tool(run['id'], 'run_python', {'code': 'pass'})
        self.assertEqual(self.m.get(mission['id'])['state'], 'cancelled')
        self.assertEqual(self.s.run(run['id'])['status'], 'cancelled')
        with self.assertRaises(AppError):
            self.m.action(mission['id'], 'resume')

    def test_denied_review_cannot_reopen_cancelled_mission(self):
        mission, run = self.launch()
        self.s.update_run(run['id'], status='reviewing')
        with self.after_guard(lambda: self.m.action(mission['id'], 'cancel')):
            with self.assertRaises(AppError):
                self.m.guard_review_action(run['id'], {'action': 'request_tests'})
        self.assertEqual(self.m.get(mission['id'])['state'], 'cancelled')
        self.assertEqual(self.s.run(run['id'])['status'], 'cancelled')

    def test_denied_tool_preserves_explicit_pause(self):
        mission, run = self.launch()
        with self.after_guard(lambda: self.m.action(mission['id'], 'pause')):
            with self.assertRaises(AppError):
                self.m.guard_tool(run['id'], 'run_python', {'code': 'pass'})
        self.assertEqual(self.m.get(mission['id'])['state'], 'paused')
        self.assertEqual(self.s.run(run['id'])['status'], 'pause_requested')

    def test_denied_tool_preserves_direct_run_cancellation(self):
        mission, run = self.launch()
        with self.after_guard(lambda: self.w.engine.pause(run['id'], True)):
            with self.assertRaises(AppError):
                self.m.guard_tool(run['id'], 'run_python', {'code': 'pass'})
        self.assertEqual(self.s.run(run['id'])['status'], 'cancelled')


class MissionNetworkAdmissionRaceTests(Base):
    def setUp(self):
        super().setUp()
        self.s.update_project(self.pid, '联网取消测试', '仅测试授权，不发送请求', True)

    def assert_no_admissions(self):
        with self.s.connect() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM mission_network').fetchone()[0], 0)

    def assert_rejected_after_guard(self, run, action, code):
        original = self.m.guard_run

        def guarded(rid):
            original(rid)
            action()

        with patch.object(self.m, 'guard_run', side_effect=guarded):
            with self.assertRaises(AppError) as raised:
                self.m.reserve_network(run['id'], 'network-operation', 'fetch_url')
        self.assertEqual(raised.exception.code, code)
        self.assert_no_admissions()

    def test_cancel_between_guard_and_admission_stops_network(self):
        mission, run = self.launch(allow_network=True)
        self.assert_rejected_after_guard(run, lambda: self.m.action(mission['id'], 'cancel'), 'mission_stopped')

    def test_pause_between_guard_and_admission_stops_network(self):
        mission, run = self.launch(allow_network=True)
        self.assert_rejected_after_guard(run, lambda: self.m.action(mission['id'], 'pause'), 'mission_stopped')

    def test_expiry_between_guard_and_admission_stops_network(self):
        mission, run = self.launch(allow_network=True, duration_hours=1)
        self.assert_rejected_after_guard(run, lambda: self.clock.advance(3601), 'mission_expired')

    def test_direct_run_cancel_between_guard_and_admission_stops_network(self):
        mission, run = self.launch(allow_network=True)
        self.assert_rejected_after_guard(run, lambda: self.w.engine.pause(run['id'], True), 'mission_stopped')

    def test_storage_protection_between_guard_and_admission_stops_network(self):
        mission, run = self.launch(allow_network=True)

        def low_disk():
            self.m.storage_ok = False
            self.m.storage_reason = 'fixture low disk'

        self.assert_rejected_after_guard(run, low_disk, 'mission_storage')
