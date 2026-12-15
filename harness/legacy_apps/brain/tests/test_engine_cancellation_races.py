"""User stop intent must survive stale worker and resume snapshots."""
import json
import threading
from unittest.mock import patch

from aovs.providers import ModelResult
from aovs.util import AppError
from test_runtime import Base


class EngineCancellationRaceTests(Base):
    def setUp(self):
        super().setUp()
        self.engine = self.app.engine

    def test_pause_acknowledgement_cannot_overwrite_cancel(self):
        run = self.run_record()
        rid = run['id']
        self.engine.pause(rid)
        original = self.s.run
        observed = False

        def read_then_cancel(target):
            nonlocal observed
            snapshot = original(target)
            if target == rid and snapshot['status'] == 'pause_requested' and not observed:
                observed = True
                self.engine.pause(rid, True)
            return snapshot

        with patch.object(self.s, 'run', side_effect=read_then_cancel):
            self.assertTrue(self.engine._halt(rid))
        self.assertTrue(observed)
        self.assertEqual(original(rid)['status'], 'cancelled')

    def test_cancel_after_start_guard_prevents_model_call(self):
        run = self.run_record()
        rid = run['id']
        original = self.engine._halt
        first = True

        def guard_then_cancel(target):
            nonlocal first
            halted = original(target)
            if first:
                first = False
                self.engine.pause(rid, True)
            return halted

        with patch.object(self.engine, '_halt', side_effect=guard_then_cancel), \
                patch.object(self.engine.adapter, 'complete', return_value=ModelResult('', [], [], 'length', 1, 1, True)) as complete:
            self.engine._worker(rid)
        self.assertEqual(self.s.run(rid)['status'], 'cancelled')
        complete.assert_not_called()
        self.assertEqual(self.s.call_log(rid), [])

    def test_pause_after_start_guard_is_acknowledged_without_call(self):
        run = self.run_record()
        rid = run['id']
        original = self.engine._halt
        first = True

        def guard_then_pause(target):
            nonlocal first
            halted = original(target)
            if first:
                first = False
                self.engine.pause(rid)
            return halted

        with patch.object(self.engine, '_halt', side_effect=guard_then_pause), \
                patch.object(self.engine.adapter, 'complete', return_value=ModelResult('', [], [], 'length', 1, 1, True)) as complete:
            self.engine._worker(rid)
        self.assertEqual(self.s.run(rid)['status'], 'paused')
        complete.assert_not_called()

    def test_cancel_during_resume_validation_does_not_queue_or_change_budget(self):
        run = self.run_record()
        rid = run['id']
        self.s.update_run(rid, status='paused', error='previous failure')
        profile = self.app.config.profile('demo')

        def validate_then_cancel(profile_id):
            self.engine.pause(rid, True)
            return profile

        with patch.object(self.app.config, 'profile', side_effect=validate_then_cancel), \
                patch.object(self.engine, 'start') as start:
            with self.assertRaises(AppError):
                self.engine.resume(rid, profile_id='demo', note='resume note', max_calls=50)
        saved = self.s.run(rid)
        self.assertEqual(saved['status'], 'cancelled')
        self.assertEqual(saved['max_calls'], run['max_calls'])
        self.assertEqual(saved['error'], 'previous failure')
        self.assertEqual(saved['checkpoint'], {})
        start.assert_not_called()
        self.assertFalse(any(event['kind'] in {'handoff', 'user_note'} for event in self.s.events(rid)))

    def test_model_terminal_output_preserves_concurrent_stop_and_usage(self):
        for outcome in ('incomplete', 'blocked'):
            for cancel in (False, True):
                with self.subTest(outcome=outcome, cancel=cancel):
                    run = self.run_record()
                    rid = run['id']

                    def stop_then_return(*args, **kwargs):
                        self.engine.pause(rid, cancel)
                        return ModelResult('provider result', [], [], 'length', 7, 3,
                                           incomplete=outcome == 'incomplete', blocked=outcome == 'blocked')

                    with patch.object(self.engine.adapter, 'complete', side_effect=stop_then_return):
                        self.engine._worker(rid)
                    saved = self.s.run(rid)
                    self.assertEqual(saved['status'], 'cancelled' if cancel else 'paused')
                    calls = self.s.call_log(rid)
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(calls[0]['status'], 'received')
                    self.assertEqual(saved['accounted_tokens'], 10)

    def test_approval_result_cannot_overwrite_cancel(self):
        run = self.run_record()
        rid = run['id']
        self.s.update_run(rid, status='running')
        checkpoint = {
            'project_revision': self.p['revision'], 'history': [], 'protocol': 'mock', 'epoch_steps': 0,
            'pending': {'step': 0, 'next': 0, 'items': [], 'text': '', 'results': [],
                        'calls': [{'id': 'request', 'name': 'write_file', 'arguments': {}}]},
        }

        def request_then_cancel(*args, **kwargs):
            self.engine.pause(rid, True)
            return {'status': 'pending_user_approval', 'approval_id': 'fixture-approval'}

        with patch.object(self.engine.tools, 'execute', side_effect=request_then_cancel):
            self.engine._pending(rid, checkpoint)
        saved = self.s.run(rid)
        self.assertEqual(saved['status'], 'cancelled')
        self.assertEqual(saved['checkpoint']['pending']['results'][0]['result']['approval_id'], 'fixture-approval')

    def test_late_worker_error_does_not_reopen_finished_run(self):
        for status in ('accepted', 'needs_review', 'stale'):
            with self.subTest(status=status):
                run = self.run_record()
                rid = run['id']

                def finish_then_error(*args, **kwargs):
                    self.s.update_run(rid, status=status)
                    raise OSError('late diagnostic failure')

                with patch.object(self.engine, '_invoke', side_effect=finish_then_error):
                    self.engine._worker(rid)
                self.assertEqual(self.s.run(rid)['status'], status)

    def test_cancel_rejects_pending_but_preserves_inflight_and_other_runs(self):
        run = self.run_record()
        other = self.run_record()
        approvals = [self.s.request_approval(run['id'], 'write_file', {}, 'fixture-' + state)
                     for state in ('pending', 'executing', 'approved', 'unknown')]
        with self.s.transaction() as c:
            for approval, state in zip(approvals, ('pending', 'executing', 'approved', 'unknown')):
                c.execute('UPDATE approvals SET status=? WHERE id=?', (state, approval['id']))
        untouched = self.s.request_approval(other['id'], 'write_file', {}, 'other-run-approval')
        self.s.update_run(run['id'], status='awaiting_approval')
        self.engine.pause(run['id'], True)
        records = {item['id']: item for item in self.s.approvals(self.p['id'])}
        self.assertEqual(self.s.run(run['id'])['status'], 'cancelled')
        self.assertEqual(records[approvals[0]['id']]['status'], 'rejected')
        self.assertEqual(json.loads(records[approvals[0]['id']]['result']), {'accepted': False, 'error': '任务已取消'})
        for approval, state in zip(approvals[1:], ('executing', 'approved', 'unknown')):
            self.assertEqual(records[approval['id']]['status'], state)
            self.assertEqual(records[approval['id']]['result'], '')
        self.assertEqual(records[untouched['id']]['status'], 'pending')

    def test_pause_keeps_pending_approval_available_for_user(self):
        run = self.run_record()
        approval = self.s.request_approval(run['id'], 'write_file', {}, 'pause-approval')
        self.s.update_run(run['id'], status='awaiting_approval')
        self.engine.pause(run['id'])
        self.assertEqual(self.s.run(run['id'])['status'], 'paused')
        self.assertEqual(self.s.approvals(self.p['id'])[0]['id'], approval['id'])
        self.assertEqual(self.s.approvals(self.p['id'])[0]['status'], 'pending')

    def test_cancel_and_pending_rejections_rollback_together(self):
        run = self.run_record()
        self.s.request_approval(run['id'], 'write_file', {}, 'rollback-approval')
        self.s.update_run(run['id'], status='awaiting_approval')
        with patch.object(self.s, 'event_tx', side_effect=OSError('event commit failed')):
            with self.assertRaisesRegex(OSError, 'event commit failed'):
                self.engine.pause(run['id'], True)
        self.assertEqual(self.s.run(run['id'])['status'], 'awaiting_approval')
        self.assertEqual(self.s.approvals(self.p['id'])[0]['status'], 'pending')

    def test_closed_engine_resume_does_not_queue_or_change_state(self):
        run = self.run_record()
        self.s.update_run(run['id'], status='paused')
        self.engine.closed = True
        with self.assertRaises(AppError):
            self.engine.resume(run['id'])
        self.assertEqual(self.s.run(run['id'])['status'], 'paused')

    def test_later_pause_serializes_with_resume_validation(self):
        run = self.run_record()
        rid = run['id']
        self.s.update_run(rid, status='paused')
        validating = threading.Event()
        pause_waiting = threading.Event()
        errors = []
        profile = self.app.config.profile('demo')
        real_lock = self.engine.lock

        class TracedLock:
            def __enter__(self):
                if threading.current_thread() is pauser:
                    pause_waiting.set()
                real_lock.acquire()

            def __exit__(self, *args):
                real_lock.release()

        def validate(profile_id):
            validating.set()
            if not pause_waiting.wait(3):
                raise AssertionError('pause did not serialize with resume')
            return profile

        def resume():
            try:self.engine.resume(rid, profile_id='demo')
            except Exception as exc:errors.append(exc)

        def pause():
            try:self.engine.pause(rid)
            except Exception as exc:errors.append(exc)

        resumer = threading.Thread(target=resume)
        pauser = threading.Thread(target=pause)
        with patch.object(self.engine, 'lock', TracedLock()), \
                patch.object(self.app.config, 'profile', side_effect=validate), \
                patch.object(self.engine, 'start'):
            resumer.start()
            try:
                self.assertTrue(validating.wait(3))
                pauser.start()
            finally:
                resumer.join(5)
                if pauser.ident is not None:pauser.join(5)
        self.assertFalse(resumer.is_alive())
        self.assertFalse(pauser.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.s.run(rid)['status'], 'pause_requested')
        self.assertTrue(self.engine._halt(rid))
        self.assertEqual(self.s.run(rid)['status'], 'paused')
