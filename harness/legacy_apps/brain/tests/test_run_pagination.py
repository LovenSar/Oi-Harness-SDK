import http.client
import io
import json
import sqlite3
import tempfile
import threading
import unittest
import zipfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from aovs.server import Server
from aovs.service import Workbench
from aovs.lab_api import post_lab
from aovs.util import AppError, dumps


SUMMARY_FIELDS={
    'id','project_id','goal','status','profile_ids','reviewer_id','rotate_every',
    'max_calls','max_budget','max_seconds','calls','accounted_tokens','elapsed',
    'step','created','updated','error','report_title','accepted_at',
}
HEAVY_FIELDS={'checkpoint','report','review','plan','open_questions','report_dependencies','verification'}


class RunPaginationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.workbench=Workbench(Path(self.temp.name),lock=False)
        self.store=self.workbench.store
        self.pid=self.store.create_project('long research history')['id']

    def tearDown(self):
        self.workbench.close();self.temp.cleanup()

    def insert_runs(self,count,pid=None,start=0,created='2026-11-06T00:00:00Z',checkpoint=None):
        pid=pid or self.pid
        ids=[f'R{index:012x}' for index in range(start,start+count)]
        with self.store.transaction() as connection:
            connection.executemany('''INSERT INTO runs(
                id,project_id,goal,status,profile_ids,reviewer_id,rotate_every,
                max_calls,max_budget,max_seconds,created,updated,checkpoint,report,review,report_title)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',[
                (rid,pid,'research '+rid,'paused',dumps(['demo']),'',4,20,400000,7200,
                 created,created,dumps(checkpoint or {}),'report '+rid,'review '+rid,'title '+rid)
                for rid in ids])
        return ids

    @contextmanager
    def deny_heavy_reads(self,allowed=()):
        original_connect=self.store.connect
        queries=[]
        @contextmanager
        def guarded_connect():
            with original_connect() as connection:
                def authorize(action,table,column,*unused):
                    if action==sqlite3.SQLITE_READ and table=='runs' and column in HEAVY_FIELDS-set(allowed):
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK
                connection.set_authorizer(authorize)
                connection.set_trace_callback(queries.append)
                yield connection
        with patch.object(self.store,'connect',side_effect=guarded_connect):
            yield queries

    def test_metadata_page_never_reads_retained_context_or_reports(self):
        ids=self.insert_runs(3,checkpoint={'history':[{'role':'assistant','content':'x'*(2*1024*1024)}]})
        with self.deny_heavy_reads(),patch.object(self.store,'runs',side_effect=AssertionError('full history query')):
            page=self.store.run_summaries(self.pid,limit=2)
            older=self.store.run_summaries(self.pid,limit=2,before=page['runs_page']['next_before'])
        self.assertEqual([run['id'] for run in page['runs']],list(reversed(ids))[0:2])
        self.assertEqual([run['id'] for run in older['runs']],[ids[0]])
        for run in page['runs']+older['runs']:
            self.assertEqual(set(run),SUMMARY_FIELDS)
            self.assertEqual(run['profile_ids'],['demo'])
            self.assertEqual(run['report_title'],'title '+run['id'])

    def test_equal_timestamps_paginate_without_duplicate_or_missing_runs(self):
        ids=self.insert_runs(105)
        before=None;seen=[];sizes=[]
        while True:
            page=self.store.run_summaries(self.pid,limit=50,before=before)
            sizes.append(len(page['runs']));seen.extend(run['id'] for run in page['runs'])
            paging=page['runs_page']
            self.assertEqual(paging['limit'],50)
            if not paging['has_more']:
                self.assertIsNone(paging['next_before']);break
            self.assertEqual(paging['next_before'],page['runs'][-1]['id'])
            before=paging['next_before']
        self.assertEqual(sizes,[50,50,5])
        self.assertEqual(seen,list(reversed(ids)))
        empty=self.store.run_summaries(self.pid,before=ids[0])
        self.assertEqual(empty,{'runs':[],'runs_page':{'limit':50,'has_more':False,'next_before':None}})

    def test_new_tasks_between_pages_do_not_shift_existing_cursor(self):
        ids=self.insert_runs(6)
        first=self.store.run_summaries(self.pid,limit=3)
        newer=self.insert_runs(1,start=100,created='2026-11-07T00:00:00Z')[0]
        second=self.store.run_summaries(self.pid,limit=3,before=first['runs_page']['next_before'])
        self.assertEqual([run['id'] for run in first['runs']+second['runs']],list(reversed(ids)))
        self.assertEqual(self.store.run_summaries(self.pid,limit=1)['runs'][0]['id'],newer)
        self.assertFalse(second['runs_page']['has_more'])

    def test_page_bounds_and_cross_project_cursors_are_rejected(self):
        other=self.store.create_project('other project')['id']
        foreign=self.insert_runs(1,pid=other,start=10)[0]
        for limit in (0,-1,101,True,False,1.5,'50',None):
            with self.subTest(limit=limit),self.assertRaises(AppError) as caught:
                self.store.run_summaries(self.pid,limit=limit)
            self.assertEqual(caught.exception.status,400)
        for cursor in (foreign,'Rffffffffffff',[],{},1,True):
            with self.subTest(cursor=cursor),self.assertRaises(AppError) as caught:
                self.store.run_summaries(self.pid,before=cursor)
            self.assertEqual(caught.exception.status,400)

    def test_empty_project_has_no_cursor(self):
        self.assertEqual(self.store.run_summaries(self.pid),{
            'runs':[],'runs_page':{'limit':50,'has_more':False,'next_before':None}})

    def test_context_report_cards_keep_recent_task_window_without_context_reads(self):
        ids=self.insert_runs(12,checkpoint={'history':['retained opaque state']})
        with self.store.transaction() as connection:
            connection.executemany("UPDATE runs SET report='' WHERE id=?",[(rid,) for rid in ids[3:]])
        # SQL may inspect whether report is empty, but must not return report
        # bodies or load any checkpoint/review payload into Python.
        with self.deny_heavy_reads(allowed={'report'}),patch.object(self.store,'runs',side_effect=AssertionError('full history query')):
            cards=self.store.recent_report_cards(self.pid,limit=10)
        self.assertEqual(cards,[{'id':ids[2],'report_title':'title '+ids[2],'status':'paused'}])

    @contextmanager
    def running_server(self):
        with patch.object(self.workbench.tickets,'start'),patch.object(self.workbench.missions,'start'):
            server=Server(self.workbench,0,token='pagination-test-token')
        thread=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.01},daemon=True)
        thread.start()
        try:yield server
        finally:server.shutdown();server.server_close();thread.join(2)

    def request(self,server,path):
        connection=http.client.HTTPConnection('127.0.0.1',server.port,timeout=5)
        try:
            connection.request('GET',path,headers={'X-AOVS-Token':'pagination-test-token'})
            response=connection.getresponse()
            return response.status,response.read()
        finally:connection.close()

    def test_http_pages_reach_old_tasks_and_details_export_remain_complete(self):
        ids=self.insert_runs(53,checkpoint={'profile_id':'demo','epoch_id':'old-epoch','history':['retained continuation']})
        with self.running_server() as server:
            with self.deny_heavy_reads(),patch.object(self.store,'runs',side_effect=AssertionError('full history query')):
                status,raw=self.request(server,'/api/projects/'+self.pid)
                self.assertEqual(status,200,raw)
                first=json.loads(raw)
                self.assertEqual(len(first['runs']),50)
                self.assertTrue(first['runs_page']['has_more'])
                query=urlencode({'before':first['runs_page']['next_before'],'limit':50})
                status,raw=self.request(server,'/api/projects/'+self.pid+'/runs?'+query)
                self.assertEqual(status,200,raw)
                older=json.loads(raw)
                self.assertEqual([run['id'] for run in older['runs']],list(reversed(ids[:3])))
                self.assertFalse(older['runs_page']['has_more'])
            status,raw=self.request(server,'/api/runs/'+ids[0])
            self.assertEqual(status,200,raw)
            detail=json.loads(raw)['run']
            self.assertEqual(detail['report'],'report '+ids[0])
            self.assertEqual(detail['review'],'review '+ids[0])
            self.assertEqual(detail['checkpoint_summary']['epoch_id'],'old-epoch')
            status,raw=self.request(server,'/api/projects/'+self.pid+'/export')
            self.assertEqual(status,200,raw[:200])
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            exported=[name for name in archive.namelist() if name.endswith('/run.json')]
            self.assertEqual(len(exported),len(ids))
            old=json.loads(archive.read('runs/'+ids[0]+'/run.json'))
            self.assertEqual(old['report'],'report '+ids[0])
            self.assertEqual(old['review'],'review '+ids[0])
            self.assertNotIn('checkpoint',old)

    def test_http_page_parameter_errors_are_client_errors(self):
        other=self.store.create_project('other project')['id']
        foreign=self.insert_runs(1,pid=other,start=20)[0]
        with self.running_server() as server:
            for query in ('limit=0','limit=101','limit=abc','before=Rffffffffffff','before='+foreign):
                with self.subTest(query=query):
                    status,raw=self.request(server,'/api/projects/'+self.pid+'/runs?'+query)
                    self.assertEqual(status,400,raw)

    def test_lab_summary_uses_bounded_metadata_and_old_run_stays_actionable(self):
        ids=self.insert_runs(53,checkpoint={'history':['x'*(256*1024)]})
        contract=self.workbench.workspace.acceptance.install(self.pid,{
            'title':'old report','checks':[{'kind':'contains','value':ids[0]}]})
        with self.running_server() as server:
            with self.deny_heavy_reads(),patch.object(self.store,'runs',side_effect=AssertionError('full history query')):
                status,raw=self.request(server,'/api/projects/'+self.pid+'/research')
                self.assertEqual(status,200,raw)
                lab=json.loads(raw)
                self.assertEqual(len(lab['runs']),50)
                self.assertTrue(lab['runs_page']['has_more'])
                self.assertEqual(set(lab['runs'][0]),SUMMARY_FIELDS)
                status,raw=self.request(server,'/api/projects/'+self.pid+'/runs?before='+lab['runs_page']['next_before'])
                self.assertEqual(status,200,raw)
                self.assertEqual(json.loads(raw)['runs'][-1]['id'],ids[0])
            status,raw=self.request(server,'/api/runs/'+ids[0]+'/research')
            self.assertEqual(status,200,raw)
            self.assertEqual(json.loads(raw)['run']['report'],'report '+ids[0])
        result=post_lab(self.workbench,self.pid,'check_acceptance',{'run_id':ids[0],'suite_id':contract['id']})
        self.assertTrue(result['passed'])

    def test_lab_actions_reject_run_from_other_project(self):
        other=self.store.create_project('other project')['id']
        foreign=self.insert_runs(1,pid=other,start=20)[0]
        with self.assertRaises(AppError) as caught:
            post_lab(self.workbench,self.pid,'check_acceptance',{'run_id':foreign})
        self.assertEqual(caught.exception.status,403)


if __name__=='__main__':unittest.main()
