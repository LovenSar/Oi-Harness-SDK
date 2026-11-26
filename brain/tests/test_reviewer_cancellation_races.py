"""Deterministic user stops between reviewer observations and state commits."""
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aovs.service import Workbench
from aovs.util import digest


class ReviewerCancellationRaces(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workbench=Workbench(Path(temporary.name),lock=False)
        self.addCleanup(self.workbench.close)
        self.store=self.workbench.store
        self.engine=self.workbench.engine
        self.reviewer=self.engine.reviewer
        self.pid=self.store.create_project('review cancellation fixture')['id']
        self.calls=self.enterContext(patch.object(self.engine,'_invoke',side_effect=AssertionError('unexpected model call')))

    def run_record(self,pending=None):
        run=self.store.create_run(self.pid,'review an offline report',['demo'],'demo')
        report='Offline retained report'
        checkpoint={'phase':'review','acceptance_checked':True,'review_state':{
            'history':[],'turn':0,'summaries':[],'report_sha':digest(report),'profile_id':'demo','pending':pending}}
        self.store.update_run(run['id'],status='running',report=report,checkpoint=checkpoint)
        return run['id']

    def stop_after_halt_observation(self,rid,cancel,observation=1):
        halt=self.engine._halt
        count=0
        def interleave(current):
            nonlocal count
            stopped=halt(current)
            count+=1
            if count==observation:
                self.assertFalse(stopped)
                self.engine.pause(rid,cancel)
            return stopped
        return patch.object(self.engine,'_halt',side_effect=interleave)

    def assert_stopped(self,rid,cancel):
        run=self.store.run(rid)
        self.assertEqual(run['status'],'cancelled' if cancel else 'paused')
        self.assertNotEqual(run['checkpoint'].get('phase'),'done')
        self.assertEqual(run['review'],'')
        self.assertFalse({'review_finished','finished'} & {event['kind'] for event in self.store.events(rid)})
        self.calls.assert_not_called()

    def check_review_entry(self,cancel):
        rid=self.run_record()
        with self.stop_after_halt_observation(rid,cancel),patch.object(self.workbench.workspace.acceptance,'evaluate_text') as acceptance:
            self.reviewer.run(rid)
        acceptance.assert_not_called()
        self.assert_stopped(rid,cancel)

    def test_cancel_after_entry_guard_is_not_changed_to_reviewing(self):
        self.check_review_entry(True)

    def test_pause_after_entry_guard_is_not_changed_to_reviewing(self):
        self.check_review_entry(False)

    def check_finish(self,cancel):
        rid=self.run_record()
        self.store.update_run(rid,status='reviewing')
        dependencies=self.store.add_review_dependencies
        def interleave(current):
            dependencies(current)
            self.engine.pause(rid,cancel)
        with patch.object(self.store,'add_review_dependencies',side_effect=interleave):
            self.reviewer._finish(rid,'review would otherwise be complete')
        self.assert_stopped(rid,cancel)

    def test_cancel_during_finish_does_not_publish_review_or_finished_events(self):
        self.check_finish(True)

    def test_pause_during_finish_does_not_publish_review_or_finished_events(self):
        self.check_finish(False)

    def pending(self,results):
        return {'native_items':[],'calls':[{'id':'test-approval','name':'review_action','arguments':{}}],'results':results}

    def check_existing_approval(self,cancel):
        rid=self.run_record()
        approval=self.store.request_approval(rid,'protected_tests',{},'existing-review-approval')
        run=self.store.run(rid);checkpoint=run['checkpoint']
        checkpoint['review_state']['pending']=self.pending([{'approval_id':approval['id'],'status':'pending_user_approval'}])
        self.store.update_run(rid,checkpoint=checkpoint)
        # Capture the approval snapshot first. Cancellation can reject the real
        # approval while the reviewer still holds its earlier pending snapshot.
        connect=self.store.connect
        engine=self.engine
        class Connection:
            def __init__(self,connection):self.connection=connection
            def __getattr__(self,key):return getattr(self.connection,key)
            def execute(self,sql,*args):
                cursor=self.connection.execute(sql,*args)
                if sql.startswith('SELECT status,result FROM approvals'):
                    row=cursor.fetchone()
                    engine.pause(rid,cancel)
                    return SimpleNamespace(fetchone=lambda:row)
                return cursor
        @contextmanager
        def interleave():
            with connect() as connection:yield Connection(connection)
        with patch.object(self.store,'connect',side_effect=interleave):self.reviewer.run(rid)
        self.assert_stopped(rid,cancel)
        self.assertEqual(self.store.run(rid)['checkpoint']['review_state']['pending']['results'][0]['approval_id'],approval['id'])

    def test_cancel_before_existing_approval_wait_is_not_overwritten(self):
        self.check_existing_approval(True)

    def test_pause_before_existing_approval_wait_is_not_overwritten(self):
        self.check_existing_approval(False)

    def check_new_approval(self,cancel):
        rid=self.run_record(self.pending([]))
        def requested(*args):
            self.engine.pause(rid,cancel)
            return {'approval_id':'retained-approval','status':'pending_user_approval'}
        with patch.object(self.reviewer,'_tool',side_effect=requested):self.reviewer.run(rid)
        self.assert_stopped(rid,cancel)
        self.assertEqual(self.store.run(rid)['checkpoint']['review_state']['pending']['results'],[
            {'approval_id':'retained-approval','status':'pending_user_approval'}])

    def test_cancel_while_requesting_approval_preserves_stop_and_tool_result(self):
        self.check_new_approval(True)

    def test_pause_while_requesting_approval_preserves_stop_and_tool_result(self):
        self.check_new_approval(False)

    def test_uninterrupted_review_finishes_and_records_events_once(self):
        rid=self.run_record();self.store.update_run(rid,status='reviewing')
        self.reviewer._finish(rid,'Offline review')
        self.reviewer._finish(rid,'Must not replace completed review')
        run=self.store.run(rid)
        self.assertEqual(run['status'],'needs_review')
        self.assertEqual(run['review'],'Offline review')
        self.assertEqual(run['checkpoint']['phase'],'done')
        events=[event['kind'] for event in self.store.events(rid)]
        self.assertEqual(events.count('review_finished'),1)
        self.assertEqual(events.count('finished'),1)
        self.calls.assert_not_called()


if __name__=='__main__':unittest.main()
