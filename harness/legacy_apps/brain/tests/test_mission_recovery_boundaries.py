import unittest
from unittest.mock import patch

from aovs.service import Workbench
from aovs.util import AppError
from test_unattended import Base


class MissionRecoveryBoundaries(Base):
    runtime_mode="legacy"
    def restart_after_failed_call(self, **policy):
        mission, run = self.launch(**policy)
        call_id = self.reserve(run, 800)
        # _invoke commits this before _worker persists the run error and event.
        self.s.complete_call(call_id, 'error_or_unknown', None, None, .1,
                             'error', 'connection reset; remote billing unknown')
        self.w.close()
        self.w = Workbench(self.root, lock=False)
        self.s = self.w.store
        self.m = self.w.missions
        self.m.clock = self.clock
        return self.m.get(mission['id']), self.s.run(run['id'])

    def test_crash_after_failed_call_does_not_grant_unknown_billing_retry(self):
        mission, run = self.restart_after_failed_call()
        self.assertEqual(run['status'], 'interrupted')
        self.assertEqual(self.s.call_log(run['id'])[0]['status'], 'unknown')
        with patch.object(self.w.engine, 'start') as start:
            self.m.tick()
        start.assert_not_called()
        recovered = self.m.get(mission['id'])
        self.assertEqual(recovered['state'], 'attention')
        self.assertEqual(recovered['retry_count'], 0)
        self.assertEqual(recovered['calls'], 1)
        self.assertEqual(recovered['reserved_tokens'], 800)
        self.assertEqual(self.s.run(run['id'])['accounted_tokens'], 800)

    def test_explicit_resume_does_not_expand_unchanged_retry_authority(self):
        mission, run = self.restart_after_failed_call()
        self.m._state(mission['id'], 'attention', 'reconcile interrupted request')
        self.m.action(mission['id'], 'resume')
        with patch.object(self.w.engine, 'resume') as resume:
            self.m.tick()
        resume.assert_not_called()
        self.assertEqual(self.m.get(mission['id'])['state'], 'attention')
        self.assertEqual(self.m.get(mission['id'])['calls'], 1)

    def test_previously_authorized_unknown_retry_preserves_debits(self):
        mission, run = self.restart_after_failed_call(retry_unknown_billing=True)
        self.m.tick()
        waiting = self.m.get(mission['id'])
        self.assertEqual(waiting['state'], 'retry_wait')
        self.clock.value = waiting['next_at'] + 1
        with patch.object(self.w.engine, 'start') as start:
            self.m.tick()
        start.assert_called_once_with(run['id'])
        self.assertEqual(self.m.get(mission['id'])['calls'], 1)
        self.assertEqual(self.m.get(mission['id'])['reserved_tokens'], 800)

    def test_durable_http_failure_retains_normal_retry_policy(self):
        mission, run = self.launch()
        call_id = self.reserve(run, 800)
        self.s.complete_call(call_id, 'error_or_unknown', None, None, .1, 'error', 'HTTP 503')
        self.error(run, 'http_503')
        self.w.close()
        self.w = Workbench(self.root, lock=False)
        self.s = self.w.store
        self.m = self.w.missions
        self.m.clock = self.clock
        self.m.tick()
        waiting = self.m.get(mission['id'])
        self.assertEqual(waiting['state'], 'retry_wait')
        self.clock.value = waiting['next_at'] + 1
        with patch.object(self.w.engine, 'start') as start:
            self.m.tick()
        start.assert_called_once_with(run['id'])
        self.assertEqual(self.m.get(mission['id'])['reserved_tokens'], 800)

    def test_old_failed_request_does_not_override_later_success(self):
        mission, run = self.launch()
        failed = self.reserve(run, 800)
        self.s.complete_call(failed, 'error_or_unknown', None, None, .1, 'error', 'HTTP 503')
        success = self.reserve(run, 800)
        self.s.complete_call(success, 'received', 20, 20, .1, 'stop')
        self.w.close()
        self.w = Workbench(self.root, lock=False)
        self.s = self.w.store
        self.m = self.w.missions
        self.m.clock = self.clock
        self.m.tick()
        self.assertEqual(self.m.get(mission['id'])['state'], 'retry_wait')
        statuses = {call['id']: call['status'] for call in self.s.call_log(run['id'])}
        self.assertEqual(statuses, {failed: 'error_or_unknown', success: 'received'})

    def test_failure_event_and_run_status_roll_back_together(self):
        mission, run = self.launch()
        self.s.event(run['id'], 'error', {'code': 'http_503', 'message': 'old retryable failure'})
        original_event = self.s.event_tx

        def fail_request(*args):
            call_id = self.reserve(run, 800)
            self.s.complete_call(call_id, 'error_or_unknown', None, None, .1, 'error', 'connection reset')
            raise AppError('connection reset', 502, 'network')

        def fail_error_event(c, rid, kind, data):
            if kind == 'error':
                raise OSError('simulated failure before error event commit')
            return original_event(c, rid, kind, data)

        with patch.object(self.w.engine, '_invoke', side_effect=fail_request), \
                patch.object(self.s, 'event_tx', side_effect=fail_error_event):
            with self.assertRaisesRegex(OSError, 'before error event commit'):
                self.w.engine._worker(run['id'])
        self.assertEqual(self.s.run(run['id'])['status'], 'running')
        self.w.close()
        self.w = Workbench(self.root, lock=False)
        self.s = self.w.store
        self.m = self.w.missions
        self.m.clock = self.clock
        self.assertEqual(self.s.call_log(run['id'])[0]['status'], 'unknown')
        self.m.tick()
        self.assertEqual(self.m.get(mission['id'])['state'], 'attention')
        self.assertEqual(self.m.get(mission['id'])['retry_count'], 0)
        self.assertEqual(self.m.get(mission['id'])['reserved_tokens'], 800)

    def test_network_failure_commits_its_own_classification(self):
        mission, run = self.launch()
        self.s.event(run['id'], 'error', {'code': 'http_503', 'message': 'old retryable failure'})
        with patch.object(self.w.engine, '_invoke', side_effect=AppError('connection reset', 502, 'network')):
            self.w.engine._worker(run['id'])
        self.assertEqual(self.s.run(run['id'])['status'], 'error')
        self.assertEqual(self.m._last_error(run['id'])['code'], 'network')
        self.m.tick()
        self.assertEqual(self.m.get(mission['id'])['state'], 'attention')
        self.assertEqual(self.m.get(mission['id'])['retry_count'], 0)


if __name__ == '__main__':
    unittest.main()
