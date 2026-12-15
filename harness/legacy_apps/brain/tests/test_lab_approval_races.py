"""Approval preparation must not revive cancelled runs or leave partial requests."""
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from aovs.lab_api import post_lab
from aovs.service import Workbench
from aovs.util import AppError


class LabApprovalRaceTests(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.w=Workbench(Path(temporary.name))
        self.addCleanup(self.w.close)
        self.s=self.w.store
        self.pid=self.s.create_project('Approval preparation')['id']
        self.run=self.s.create_run(self.pid,'Review a candidate',['demo'])
        self.s.update_run(self.run['id'],status='paused',checkpoint={'keep':'original'})
        self.suite=self.w.workspace.acceptance.install(self.pid,{
            'title':'Fixed tests','python_tests':{'test_fixed.py':'import unittest\n'}})

    def request(self):
        return post_lab(self.w,self.pid,'request_acceptance',{
            'run_id':self.run['id'],'suite_id':self.suite['id']})

    def candidate(self,files=None):
        return self.s.put_object(self.pid,'candidate',{
            'snapshot':self.s.knowledge_snapshot(self.pid),
            'files':files or [{'path':'candidate.py','content':'print(1)'}]},self.run['id'],'selected')

    def assert_closed(self,rid):
        approvals=[a for a in self.s.approvals(self.pid) if a['run_id']==rid]
        self.assertTrue(approvals)
        self.assertTrue(all(a['status']=='rejected' for a in approvals),approvals)
        for approval in approvals:
            with self.assertRaises(AppError):self.w.workspace.decide(approval['id'],True)

    def test_cancel_between_acceptance_creation_and_transition_is_preserved(self):
        original=self.w.workspace.acceptance.request_docker
        def cancelled(*args,**kwargs):
            approval=original(*args,**kwargs)
            self.w.engine.pause(self.run['id'],cancel=True)
            return approval
        with patch.object(self.w.workspace.acceptance,'request_docker',side_effect=cancelled), \
                patch.object(self.w.workspace.acceptance,'docker') as docker:
            with self.assertRaises(AppError):self.request()
            self.assertEqual(self.s.run(self.run['id'])['status'],'cancelled')
            self.assert_closed(self.run['id'])
        docker.assert_not_called()

    def test_same_status_checkpoint_change_in_same_second_is_not_overwritten(self):
        original=self.w.workspace.acceptance.request_docker
        before=self.s.run(self.run['id'])
        def changed(*args,**kwargs):
            approval=original(*args,**kwargs)
            with self.s.transaction() as c:
                c.execute('UPDATE runs SET checkpoint=?,updated=? WHERE id=?',
                          (json.dumps({'new':'checkpoint'}),before['updated'],self.run['id']))
            return approval
        with patch.object(self.w.workspace.acceptance,'request_docker',side_effect=changed):
            with self.assertRaises(AppError):self.request()
        self.assertEqual(self.s.run(self.run['id'])['checkpoint'],{'new':'checkpoint'})
        self.assertEqual(self.s.run(self.run['id'])['status'],'paused')
        self.assert_closed(self.run['id'])

    def test_request_raising_after_persisting_approval_is_cleaned_by_operation_id(self):
        original=self.w.workspace.acceptance.request_docker
        preexisting=self.s.request_approval(self.run['id'],'write_file',{},'unrelated-request')
        def failed(*args,**kwargs):
            original(*args,**kwargs)
            raise OSError('simulated response failure')
        with patch.object(self.w.workspace.acceptance,'request_docker',side_effect=failed):
            with self.assertRaises(OSError):self.request()
        states={a['id']:a['status'] for a in self.s.approvals(self.pid)}
        self.assertEqual(states.pop(preexisting['id']),'pending')
        self.assertEqual(list(states.values()),['rejected'])
        self.assertEqual(self.s.run(self.run['id'])['status'],'paused')

    def test_concurrent_requests_create_one_pending_approval_and_preserve_checkpoint(self):
        ready=threading.Barrier(3)
        results=[];failures=[]
        def request():
            ready.wait(timeout=5)
            try:results.append(self.request())
            except BaseException as exc:failures.append(exc)
        threads=[threading.Thread(target=request) for _ in range(2)]
        for thread in threads:thread.start()
        ready.wait(timeout=5)
        for thread in threads:thread.join(timeout=5)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(len(results),1)
        self.assertEqual(len(failures),1)
        self.assertIsInstance(failures[0],AppError)
        self.assertEqual(len(self.s.approvals(self.pid)),1)
        self.assertEqual(self.s.run(self.run['id'])['checkpoint'],{
            'keep':'original','user_acceptance_return_state':'paused'})
        self.w.workspace.decide(results[0]['id'],False)
        self.assertEqual(self.s.run(self.run['id'])['status'],'paused')
        self.assertEqual(self.s.run(self.run['id'])['checkpoint'],{'keep':'original'})

    def test_candidate_cancel_during_request_never_revives_or_writes(self):
        candidate=self.candidate()
        original=self.w.workspace.request_write
        created=[]
        def cancelled(rid,*args,**kwargs):
            approval=original(rid,*args,**kwargs)
            created.append(rid)
            self.w.engine.pause(rid,cancel=True)
            return approval
        with patch.object(self.w.workspace,'request_write',side_effect=cancelled):
            with self.assertRaises(AppError):post_lab(self.w,self.pid,'apply_candidate',{'candidate_id':candidate['id']})
        self.assertEqual(self.s.run(created[0])['status'],'cancelled')
        self.assert_closed(created[0])
        self.assertFalse((self.w.workspace.root(self.pid)/'candidate.py').exists())

    def test_partial_candidate_failure_closes_all_created_requests_and_marks_run_error(self):
        candidate=self.candidate([{'path':'first.py','content':'one'},{'path':'../outside.py','content':'two'}])
        with self.assertRaises(AppError):post_lab(self.w,self.pid,'apply_candidate',{'candidate_id':candidate['id']})
        created=[run for run in self.s.runs(self.pid) if run['id']!=self.run['id']]
        self.assertEqual(len(created),1)
        self.assertEqual(created[0]['status'],'error')
        self.assertIn('AppError',created[0]['error'])
        self.assert_closed(created[0]['id'])
        self.assertFalse((self.w.workspace.root(self.pid)/'first.py').exists())

    def test_candidate_write_persisted_then_raised_is_also_closed(self):
        candidate=self.candidate()
        original=self.w.workspace.request_write
        def failed(*args,**kwargs):
            original(*args,**kwargs)
            raise OSError('after insertion')
        with patch.object(self.w.workspace,'request_write',side_effect=failed):
            with self.assertRaises(OSError):post_lab(self.w,self.pid,'apply_candidate',{'candidate_id':candidate['id']})
        created=next(run for run in self.s.runs(self.pid) if run['id']!=self.run['id'])
        self.assertEqual(created['status'],'error')
        self.assert_closed(created['id'])

    def test_candidate_option_copy_failure_does_not_leave_queued_run(self):
        candidate=self.candidate()
        with patch.object(self.s,'set_options',side_effect=OSError('option persistence failed')):
            with self.assertRaises(OSError):post_lab(self.w,self.pid,'apply_candidate',{'candidate_id':candidate['id']})
        created=next(run for run in self.s.runs(self.pid) if run['id']!=self.run['id'])
        self.assertEqual(created['status'],'error')
        self.assertFalse(self.s.approvals(self.pid))

    def test_successful_candidate_proposal_waits_for_each_explicit_decision(self):
        candidate=self.candidate([{'path':'first.py','content':'one'},{'path':'second.py','content':'two'}])
        applied=post_lab(self.w,self.pid,'apply_candidate',{'candidate_id':candidate['id']})
        self.assertEqual(self.s.run(applied['run_id'])['status'],'awaiting_approval')
        self.assertEqual(len(applied['approvals']),2)
        self.assertFalse((self.w.workspace.root(self.pid)/'first.py').exists())
        self.w.workspace.decide(applied['approvals'][0],True)
        self.assertEqual(self.s.run(applied['run_id'])['status'],'awaiting_approval')
        self.w.workspace.decide(applied['approvals'][1],False)
        self.assertEqual(self.s.run(applied['run_id'])['status'],'paused')
        self.assertEqual((self.w.workspace.root(self.pid)/'first.py').read_text('utf-8'),'one')
        self.assertFalse((self.w.workspace.root(self.pid)/'second.py').exists())


if __name__=='__main__':unittest.main()
