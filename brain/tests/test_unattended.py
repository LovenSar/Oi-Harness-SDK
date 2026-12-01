from __future__ import annotations
import copy,json,math,sqlite3,tempfile,time,unittest,threading,urllib.request,urllib.error
from pathlib import Path
from unittest.mock import patch
from aovs.service import Workbench
from aovs.providers import Adapter,parse_result
from aovs.server import Server
from aovs.util import AppError,dumps,digest
from aovs.context import ContextBuilder
from aovs.tools import SPECS
from aovs.unattended import DEFAULT_POLICY,next_day
from aovs.net import json_request

class Clock:
    def __init__(self):self.value=time.time()
    def __call__(self):return self.value
    def advance(self,seconds):self.value+=seconds

class Base(unittest.TestCase):
    runtime_mode="core"
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name).resolve();self.w=Workbench(self.root,lock=False,runtime_mode=self.runtime_mode)
        self.s=self.w.store;self.m=self.w.missions;self.clock=Clock();self.m.clock=self.clock
        self.pid=self.s.create_project('托管测试','不可丢失条件与反证',False)['id']
        self.src=self.s.add_source(self.pid,'资料','只在Linux离线测试。\n没有真实模型验证。','demo:src')
    def tearDown(self):self.w.close();self.tmp.cleanup()
    def create(self,**policy):
        return self.m.create(self.pid,{'goal':'研究信息保真，保留未验证条件','policy':{'min_call_interval_seconds':0,'interval_seconds':1,**policy}})
    def launch(self,**policy):
        m=self.create(**policy)
        with patch.object(self.w.engine,'start'):self.m.tick()
        m=self.m.get(m['id']);r=self.s.run(m['current_run']);self.s.update_run(r['id'],status='running')
        return m,self.s.run(r['id'])
    def error(self,r,code,message='fixture error',retry_after=None):
        self.s.update_run(r['id'],status='error',error=message)
        self.s.event(r['id'],'error',{'code':code,'message':message,'retry_after_seconds':retry_after})
    def reserve(self,r,n=100):return self.s.reserve_call(r['id'],self.w.config.profile('demo'),n,'request-hash')
    def complete(self,r,text='报告：本例不证明真实效果。'):
        self.s.submit_report(r['id'],'报告',text,self.s.project(self.pid)['revision']);self.s.update_run(r['id'],status='needs_review')

class PolicyTests(Base):
    def test_default_is_read_only_no_live(self):
        m=self.create();self.assertFalse(m['policy']['allow_live']);self.assertFalse(m['policy']['allow_network']);self.assertEqual(m['policy']['authority'],'explicit_user_read_only_drafts')
    def test_unknown_field_rejected(self):
        with self.assertRaises(AppError):self.create(auto_approve=True)
    def test_string_boolean_rejected(self):
        with self.assertRaises(AppError):self.create(retry_unknown_billing='true')
    def test_zero_infinite_duration_rejected(self):
        for v in (0,-1,721,float('inf'),True):
            with self.subTest(v=v),self.assertRaises(AppError):self.create(duration_hours=v)
    def test_invalid_money_rejected(self):
        for v in (float('nan'),float('inf'),True,-5):
            with self.subTest(v=v),self.assertRaises(AppError):self.create(max_estimated_usd=v)
    def test_duplicate_open_mission(self):
        self.create()
        with self.assertRaises(AppError):self.create()
    def test_network_requires_existing_user_permission(self):
        with self.assertRaises(AppError):self.create(allow_network=True)
    def test_live_requires_explicit_consent(self):
        p={**self.w.config.profile('demo'),'id':'real','protocol':'chat','provider':'openai','base_url':'https://api.openai.com/v1'};self.w.config.save_profile(p)
        with self.assertRaises(AppError):self.create(profiles=['real'])
    def test_money_requires_all_prices(self):
        with self.assertRaises(AppError):self.create(max_estimated_usd=1)
    def test_model_change_stops_authority(self):
        m,r=self.launch();p=self.w.config.profile('demo');p['model']='changed';self.w.config.save_profile(p)
        self.m.tick();self.assertEqual(self.m.get(m['id'])['state'],'attention')
    def test_project_revision_change_stops(self):
        m,r=self.launch()
        with self.s.transaction() as c:c.execute('UPDATE projects SET revision=revision+1 WHERE id=?',(self.pid,))
        self.m.tick();self.assertEqual(self.m.get(m['id'])['state'],'attention')
    def test_acceptance_rules_change_stops(self):
        m,r=self.launch();self.w.workspace.acceptance.install(self.pid,{'title':'new','checks':[{'kind':'contains','value':'x'}]})
        self.m.tick();self.assertEqual(self.m.get(m['id'])['state'],'attention')
    def test_profile_allowlist_is_pinned(self):
        m=self.create();self.assertEqual(m['policy']['options']['profile_allowlist'],['demo'])
    def test_pause_cancel_do_not_accept_reports(self):
        m,r=self.launch();self.m.action(m['id'],'pause');self.assertEqual(self.m.get(m['id'])['state'],'paused')
        self.m.action(m['id'],'cancel');self.assertEqual(self.m.get(m['id'])['state'],'cancelled');self.assertEqual(self.s.run(r['id'])['accepted_at'],'')
    def test_cannot_renew_expired_authority(self):
        m,r=self.launch(duration_hours=1);self.clock.advance(3601);self.m.tick();self.assertEqual(self.m.get(m['id'])['state'],'expired')
        with self.assertRaises(AppError):self.m.action(m['id'],'resume')

class LedgerTests(Base):
    def test_calls_reserved_once_atomic(self):
        m,r=self.launch(total_max_calls=1);self.reserve(r)
        with self.assertRaises(AppError) as cm:self.reserve(r)
        self.assertEqual(cm.exception.code,'mission_budget');self.assertEqual(self.m.get(m['id'])['calls'],1)
        self.assertEqual(self.s.run(r['id'])['calls'],1);self.assertEqual(len(self.s.call_log(r['id'])),1)
    def test_tokens_reserved_across_rounds(self):
        m,r=self.launch(total_max_tokens=4096);self.reserve(r,4000)
        self.complete(r);self.m.tick();self.clock.advance(2)
        with patch.object(self.w.engine,'start'):self.m.tick()
        new=self.s.run(self.m.get(m['id'])['current_run']);self.s.update_run(new['id'],status='running')
        with self.assertRaises(AppError):self.reserve(new,100)
        self.assertEqual(self.m.get(m['id'])['reserved_tokens'],4000)
    def test_unknown_cost_not_refunded(self):
        m,r=self.launch();cid=self.reserve(r,800);self.s.complete_call(cid,'error_or_unknown',None,None,.1,'error','network')
        self.assertEqual(self.m.get(m['id'])['reserved_tokens'],800)
    def test_low_actual_does_not_refund_mission(self):
        m,r=self.launch();cid=self.reserve(r,800);self.s.complete_call(cid,'received',10,10,.1,'stop')
        self.assertEqual(self.m.get(m['id'])['reserved_tokens'],800);self.assertEqual(self.s.run(r['id'])['accounted_tokens'],20)
    def test_above_reservation_debited(self):
        m,r=self.launch();cid=self.reserve(r,100);self.s.complete_call(cid,'received',100,100,.1,'stop')
        self.assertEqual(self.m.get(m['id'])['reserved_tokens'],200)
    def test_settlement_idempotent(self):
        m,r=self.launch();cid=self.reserve(r,100)
        for _ in range(2):self.s.complete_call(cid,'received',100,100,.1,'stop')
        self.assertEqual(self.m.get(m['id'])['reserved_tokens'],200)
    def test_daily_cooldown_does_not_reset_total(self):
        m,r=self.launch(daily_max_calls=1);self.reserve(r)
        with self.assertRaises(AppError) as cm:self.reserve(r)
        self.assertEqual(cm.exception.code,'mission_daily');self.error(r,'mission_daily');self.m.tick()
        self.assertEqual(self.m.get(m['id'])['state'],'cooldown')
        self.clock.value=next_day(self.clock())+1
        with patch.object(self.w.engine,'start'):self.m.tick()
        self.s.update_run(r['id'],status='running');self.reserve(r)
        self.assertEqual(self.m.get(m['id'])['calls'],2)
    def test_impossible_daily_reservation_not_retried_forever(self):
        m,r=self.launch(daily_max_tokens=4096)
        with self.assertRaises(AppError) as cm:self.reserve(r,5000)
        self.assertEqual(cm.exception.code,'mission_configuration');self.assertEqual(self.m.get(m['id'])['calls'],0)
    def test_budget_stays_across_service_restart(self):
        m,r=self.launch();self.reserve(r,500);self.w.close();self.w=Workbench(self.root,lock=False);self.s=self.w.store;self.m=self.w.missions
        self.assertEqual(self.m.get(m['id'])['calls'],1);self.assertEqual(self.m.get(m['id'])['reserved_tokens'],500)
        self.assertEqual(self.s.call_log(r['id'])[0]['status'],'unknown')
    def test_dollar_ceiling_uses_worst_configured_rate(self):
        p=self.w.config.profile('demo');p.update(input_price_per_million=10,output_price_per_million=20);self.w.config.save_profile(p)
        m,r=self.launch(max_estimated_usd=.003);self.reserve(r,100)
        with self.assertRaises(AppError):self.reserve(r,100)
        self.assertAlmostEqual(self.m.get(m['id'])['reserved_usd'],.002)
    def test_non_mission_run_not_charged(self):
        m=self.create();r=self.s.create_run(self.pid,'manual',['demo']);self.s.update_run(r['id'],status='running');self.reserve(r,300)
        self.assertEqual(self.m.get(m['id'])['calls'],0)
    def test_cancel_blocks_admission(self):
        m,r=self.launch();self.m.action(m['id'],'cancel');self.s.update_run(r['id'],status='running')
        with self.assertRaises(AppError):self.reserve(r)
        self.assertEqual(self.m.get(m['id'])['calls'],0)

class RetryTests(Base):
    def test_429_persists_due_and_respects_retry_after(self):
        m,r=self.launch();self.error(r,'http_429','temporary',120);self.m.tick();m=self.m.get(m['id'])
        self.assertEqual(m['state'],'retry_wait');self.assertGreaterEqual(m['next_at'],self.clock()+120);self.assertEqual(m['retry_count'],1)
        with patch.object(self.w.engine,'start') as start:
            self.m.tick();start.assert_not_called()
    def test_quota_not_retried(self):
        m,r=self.launch();self.error(r,'http_429','insufficient_quota');self.m.tick();self.assertEqual(self.m.get(m['id'])['state'],'attention')
    def test_credential_error_not_retried(self):
        m,r=self.launch();self.error(r,'http_401');self.m.tick();self.assertEqual(self.m.get(m['id'])['retry_count'],0)
        self.assertEqual(self.m.get(m['id'])['state'],'attention')
    def test_transport_unknown_requires_explicit_opt_in(self):
        m,r=self.launch();self.error(r,'network');self.m.tick();self.assertEqual(self.m.get(m['id'])['state'],'attention')
    def test_opted_unknown_retries_preserve_count(self):
        m,r=self.launch(retry_unknown_billing=True,retry_base_seconds=1,retry_max_seconds=2);self.reserve(r)
        self.error(r,'network');self.m.tick();m=self.m.get(m['id']);self.clock.value=m['next_at']+1
        with patch.object(self.w.engine,'start'):self.m.tick()
        self.assertEqual(self.m.get(m['id'])['calls'],1);self.assertEqual(self.m.get(m['id'])['state'],'running')
    def test_max_retries_total_not_each_restart(self):
        m,r=self.launch(max_retries=1);self.error(r,'http_503');self.m.tick();m=self.m.get(m['id']);self.clock.value=m['next_at']+1
        with patch.object(self.w.engine,'start'):self.m.tick()
        self.error(r,'http_503');self.m.tick();self.assertEqual(self.m.get(m['id'])['state'],'attention');self.assertEqual(self.m.get(m['id'])['retry_count'],1)
    def test_retry_after_beyond_deadline_expires(self):
        m,r=self.launch(duration_hours=1);self.error(r,'http_429','retry-later',4000);self.m.tick();self.assertEqual(self.m.get(m['id'])['state'],'expired')
    def test_context_error_does_not_retry_same_payload(self):
        m,r=self.launch();self.error(r,'context');self.m.tick();self.assertEqual(self.m.get(m['id'])['state'],'attention')
    def test_clock_rollback_stops(self):
        m,r=self.launch();self.clock.advance(-500);self.m.tick();self.assertEqual(self.m.get(m['id'])['state'],'attention')
    def test_queued_launch_crash_reconciles_without_duplication(self):
        m,r=self.launch();self.s.update_run(r['id'],status='queued');self.w.close();self.w=Workbench(self.root,lock=False)
        self.m=self.w.missions;self.s=self.w.store
        self.m.tick();m=self.m.get(m['id']);self.assertEqual(m['state'],'retry_wait')
        self.m.clock=lambda:m['next_at']+1
        with patch.object(self.w.engine,'start'):self.m.tick()
        self.assertEqual(len(self.s.runs(self.pid)),1);self.assertEqual(self.m.get(m['id'])['current_run'],r['id'])
    def test_unknown_approval_never_auto_resumed(self):
        m,r=self.launch(retry_unknown_billing=True);a=self.s.request_approval(r['id'],'write',{},'test-op')
        with self.s.transaction() as c:c.execute("UPDATE approvals SET status='unknown' WHERE id=?",(a['id'],))
        self.s.update_run(r['id'],status='interrupted');self.m._resume(self.m.get(m['id']),self.s.run(r['id']))
        self.assertEqual(self.m.get(m['id'])['state'],'attention')

class BoundaryTests(Base):
    def test_write_denied_no_approval_created(self):
        m,r=self.launch()
        with self.assertRaises(AppError):self.w.engine.tools.execute(r['id'],'propose_file',{'path':'x.py','content':'x=1','expected_sha':''},'x',1)
        self.assertEqual(self.s.approvals(self.pid),[]);self.assertEqual(self.m.get(m['id'])['state'],'attention')
    def test_code_execution_denied(self):
        m,r=self.launch()
        with self.assertRaises(AppError):self.w.engine.tools.execute(r['id'],'request_python_tests',{},'x',1)
        self.assertEqual(self.s.approvals(self.pid),[])
    def test_nested_docker_action_denied(self):
        m,r=self.launch()
        with self.assertRaises(AppError):self.w.engine.tools.execute(r['id'],'research_action',{'action':'request_acceptance','payload_json':'{}'},'x',1)
        self.assertEqual(self.s.approvals(self.pid),[])
    def test_reviewer_cannot_request_tests(self):
        m,r=self.launch();self.s.update_run(r['id'],status='reviewing')
        with self.assertRaises(AppError):self.w.engine.reviewer._tool(r['id'],'review_action',{'action':'request_tests','payload_json':'{}'},'x')
        self.assertEqual(self.s.approvals(self.pid),[])
    def test_network_off_blocks_even_if_project_network_on(self):
        with self.s.transaction() as c:c.execute('UPDATE projects SET allow_network=1 WHERE id=?',(self.pid,))
        m,r=self.launch(allow_network=False)
        with self.assertRaises(AppError):self.m.guard_tool(r['id'],'fetch_url',{'url':'https://example.com'})
    def test_read_allowed(self):
        m,r=self.launch();result=self.w.engine.tools.execute(r['id'],'read_source',{'source_id':self.src['id']},'x',1)
        self.assertIn('Linux',result['text'])
    def test_model_cannot_revise_shared_world(self):
        m,r=self.launch()
        with self.assertRaises(AppError):self.m.guard_tool(r['id'],'research_action',{'action':'revise_world'})
    def test_handoff_contract_contains_mission_authority(self):
        m,r=self.launch();_,history,_=self.w.engine.context.build(r,self.w.config.profile('demo'),SPECS)
        packet=json.loads(history[0]['content']);self.assertEqual(packet['unattended_mission']['mission_id'],m['id'])
        self.assertIn('不得写',packet['unattended_mission']['authority'])
    def test_low_disk_guard_stops_calls(self):
        m,r=self.launch();self.m.storage_ok=False;self.m.storage_reason='test'
        with self.assertRaises(AppError):self.w.engine._invoke(r['id'],self.w.config.profile('demo'),{}, {})
        self.assertEqual(self.m.get(m['id'])['calls'],0)

class RoundsTests(Base):
    def test_unknown_external_operation_pauses_automatic_mission(self):
        mission,run=self.launch()
        self.s.update_run(run['id'],status='needs_reconciliation')

        self.m.tick()

        self.assertEqual(self.m.get(mission['id'])['state'],'attention')
        self.assertEqual(self.s.run(run['id'])['status'],'needs_reconciliation')
        with self.assertRaises(AppError) as caught:
            self.m.action(mission['id'],'resume')
        self.assertEqual(caught.exception.code,'needs_reconciliation')
        self.assertEqual(self.m.get(mission['id'])['state'],'attention')

    def test_archived_draft_never_accepted(self):
        m,r=self.launch(max_rounds=1);self.complete(r);self.m.tick()
        self.assertEqual(self.m.get(m['id'])['state'],'completed');self.assertEqual(self.s.run(r['id'])['status'],'needs_review');self.assertEqual(self.s.run(r['id'])['accepted_at'],'')
        with self.s.connect() as c:b=json.loads(c.execute('SELECT body FROM mission_checkpoints').fetchone()[0])
        self.assertFalse(b['semantic_accepted'])
    def test_archive_idempotent(self):
        m,r=self.launch(max_rounds=2);self.complete(r)
        for _ in range(3):self.m.tick()
        with self.s.connect() as c:self.assertEqual(c.execute('SELECT COUNT(*) FROM mission_checkpoints').fetchone()[0],1)
    def test_round_continues_without_human_accept(self):
        m,r=self.launch(max_rounds=2);self.s.update_run(r['id'],plan='done A',open_questions='question B');self.complete(r);self.m.tick();self.clock.advance(2)
        with patch.object(self.w.engine,'start'):self.m.tick()
        m=self.m.get(m['id']);new=self.s.run(m['current_run'])
        self.assertNotEqual(new['id'],r['id']);self.assertEqual(new['plan'],'done A');self.assertEqual(new['open_questions'],'question B');self.assertEqual(self.s.run(r['id'])['status'],'needs_review')
    def test_partial_budget_can_checkpoint_without_resetting_global(self):
        m,r=self.launch();self.reserve(r,200);self.s.update_run(r['id'],status='budget',plan='partial',open_questions='todo');self.m.tick()
        self.assertEqual(self.m.get(m['id'])['state'],'scheduled');self.assertEqual(self.m.get(m['id'])['reserved_tokens'],200)
    def test_budget_without_explicit_continue_stops(self):
        m,r=self.launch(continue_after_round_budget=False);self.s.update_run(r['id'],status='budget');self.m.tick();self.assertEqual(self.m.get(m['id'])['state'],'attention')
    def test_repeat_no_progress_stops(self):
        m,r=self.launch(no_progress_rounds=1,max_rounds=5);self.complete(r,'identical');self.m.tick();self.clock.advance(2)
        with patch.object(self.w.engine,'start'):self.m.tick()
        r2=self.s.run(self.m.get(m['id'])['current_run']);self.s.update_run(r2['id'],status='running');self.complete(r2,'identical');self.m.tick()
        self.assertEqual(self.m.get(m['id'])['state'],'attention')
    def test_blocking_finding_archived_but_stops(self):
        m,r=self.launch();self.complete(r);self.s.record_finding(r['id'],'block','blocker','evidence','fix');self.m.tick()
        self.assertEqual(self.m.get(m['id'])['state'],'attention')
        self.assertTrue((self.root/'drafts'/m['id']/(r['id']+'.json')).exists())
    def test_required_contract_not_silently_skipped(self):
        m,r=self.launch(options={'require_acceptance_suite':True});self.complete(r);self.m.tick();self.assertEqual(self.m.get(m['id'])['state'],'attention')
    def test_incomplete_is_not_autoresubmitted(self):
        m,r=self.launch();self.s.update_run(r['id'],status='incomplete');self.m.tick();self.assertEqual(self.m.get(m['id'])['state'],'attention')
    def test_user_cancel_not_undone(self):
        m,r=self.launch();self.w.engine.pause(r['id'],True);self.m.tick();self.assertEqual(self.m.get(m['id'])['state'],'attention')
    def test_expired_stops_without_new_call(self):
        m,r=self.launch(duration_hours=1);self.clock.advance(3601);self.m.tick();self.assertEqual(self.m.get(m['id'])['state'],'expired');self.assertEqual(self.m.get(m['id'])['calls'],0)
    def test_completed_receives_no_new_outbox_events(self):
        m,r=self.launch();self.complete(r)
        self.s.add_source(self.pid,'new','new','new');self.s.drain_outbox(self.pid)
        with self.s.connect() as c:self.assertEqual(c.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND kind='subscription_delivery'",(r['id'],)).fetchone()[0],0)

class MaintenanceTests(Base):
    def test_finished_futures_reclaimed(self):
        from concurrent.futures import Future
        f=Future();f.set_result(None);self.w.engine.active['fake']=f;self.w.engine.prune_finished();self.assertNotIn('fake',self.w.engine.active)
    def test_heartbeat_identifies_process_and_scheduler(self):
        import os
        hb=self.m.heartbeat();self.assertEqual(hb['pid'],os.getpid());self.assertTrue((self.root/'runtime'/'heartbeat.json').exists())
    def test_backups_bounded_and_db_valid(self):
        self.m.settings['backup_keep']=2
        for _ in range(3):self.m.maintenance(force=True);self.clock.advance(5)
        files=list((self.root/'auto_backups').glob('*.zip'));self.assertEqual(len(files),2)
        import zipfile
        with zipfile.ZipFile(files[-1]) as z:
            self.assertNotIn('secrets.json',z.namelist());db=self.root/'restored.sqlite3';db.write_bytes(z.read('research.sqlite3'))
        # Explicit close releases the Windows file lock for TemporaryDirectory cleanup.
        c=sqlite3.connect(db)
        try:self.assertEqual(c.execute('PRAGMA integrity_check').fetchone()[0],'ok')
        finally:c.close()

    def test_backup_runs_between_calls_despite_active_run(self):
        # A strictly-idle-only rule starves under continuous rounds; the backup must
        # proceed between model calls when no call is in flight.
        from concurrent.futures import Future
        f=Future();self.w.engine.active['busy']=f
        try:
            self.m.last_backup=0;self.m.settings['backup_interval_seconds']=300
            self.m.maintenance(force=True)
            files=list((self.root/'auto_backups').glob('*.zip'))
            self.assertTrue(files,'backup should run with an active run but no in-flight call')
        finally:
            self.w.engine.active.pop('busy',None)
    def test_alerts_deduplicated(self):
        for _ in range(3):self.m.alert(None,'warning','same','same')
        self.assertEqual(len(self.m.alerts()),1)
    def test_missions_and_calls_backup_restore(self):
        m,r=self.launch();self.reserve(r,600);target=self.root/'backup.zip';self.w.backup(target)
        import zipfile
        restored=self.root/'restore';restored.mkdir()
        with zipfile.ZipFile(target) as z:z.extractall(restored)
        w2=Workbench(restored,lock=False)
        try:self.assertEqual(w2.missions.get(m['id'])['reserved_tokens'],600)
        finally:w2.close()

class HTTPTests(Base):
    def test_autonomy_auth_and_real_routes(self):
        srv=Server(self.w,0,'test-token');thread=threading.Thread(target=srv.serve_forever,daemon=True);thread.start()
        try:
            with urllib.request.urlopen(srv.origin+'/autonomy') as response:self.assertIn('托管',response.read().decode())
            with self.assertRaises(urllib.error.HTTPError) as cm:urllib.request.urlopen(srv.origin+'/api/autonomy')
            self.assertEqual(cm.exception.code,401)
            req=urllib.request.Request(srv.origin+'/api/projects/'+self.pid+'/missions',data=dumps({'goal':'test','policy':{'min_call_interval_seconds':0}}).encode(),headers={'Content-Type':'application/json','X-AOVS-Token':'test-token'})
            with urllib.request.urlopen(req) as response:m=json.load(response)
            req=urllib.request.Request(srv.origin+'/api/missions/'+m['id']+'/pause',data=b'{}',headers={'Content-Type':'application/json','X-AOVS-Token':'test-token'})
            with urllib.request.urlopen(req) as response:self.assertEqual(json.load(response)['state'],'paused')
        finally:srv.shutdown();srv.server_close();thread.join(timeout=3)


class NetworkBudgetTests(Base):
    def setUp(self):
        super().setUp()
        self.s.update_project(self.pid,'托管联网测试','不可丢失条件与反证',True)
    def test_paid_search_requires_separate_authority(self):
        self.w.config.save_search('tavily','TAVILY_API_KEY')
        m,r=self.launch(allow_network=True)
        with self.assertRaises(AppError):self.m.guard_tool(r['id'],'search_web',{'query':'x','limit':1})
        self.assertEqual(self.m.get(m['id'])['state'],'attention')
    def test_paid_search_authorized_is_bounded(self):
        self.w.config.save_search('tavily','TAVILY_API_KEY')
        m,r=self.launch(allow_network=True,allow_paid_search=True,max_network_requests=1)
        self.m.guard_tool(r['id'],'search_web',{'query':'x','limit':1})
        self.m.reserve_network(r['id'],'op1','search_web')
        with self.assertRaises(AppError):self.m.reserve_network(r['id'],'op2','search_web')
        self.assertEqual(self.m.status()['missions'][0]['network_requests'],1)
    def test_public_downloads_share_network_budget(self):
        m,r=self.launch(allow_network=True,max_network_requests=2)
        self.m.reserve_network(r['id'],'op1','fetch_url');self.m.reserve_network(r['id'],'op1','fetch_url')
        with self.assertRaises(AppError):self.m.reserve_network(r['id'],'op2','search_web')
        # Same operation is charged again only if actually attempted again; no refund on unknown GET.
        self.assertEqual(self.m.status()['missions'][0]['network_requests'],2)
    def test_search_provider_change_invalidates_authority(self):
        m,r=self.launch(allow_network=True)
        self.w.config.save_search('tavily','TAVILY_API_KEY')
        with self.assertRaises(AppError):self.m.guard_run(r['id'])
    def test_paid_search_without_network_rejected(self):
        with self.assertRaises(AppError):self.create(allow_paid_search=True)
    def test_zero_network_cap_denies_attempt(self):
        m,r=self.launch(allow_network=True,max_network_requests=0)
        with self.assertRaises(AppError):self.m.reserve_network(r['id'],'op1','fetch_url')
    def test_config_with_nan_network_cap_rejected(self):
        with self.assertRaises(AppError):self.create(max_network_requests=float('nan'))

class RestoreSafetyTests(Base):
    def test_restored_active_mission_is_paused_and_preserves_budget(self):
        m,r=self.launch();self.reserve(r,900)
        from zipfile import ZipFile
        target=self.root/'safe.zip';self.w.backup(target);restored=self.root/'restored-safe'
        with ZipFile(target) as z:
            self.assertIn('RESTORE_REQUIRES_REVIEW.json',z.namelist());z.extractall(restored)
        w=Workbench(restored,lock=False)
        try:
            value=w.missions.get(m['id']);self.assertEqual(value['state'],'paused');self.assertEqual(value['reserved_tokens'],900)
            w.missions.tick();self.assertEqual(w.missions.get(m['id'])['calls'],1)
            self.assertFalse((restored/'RESTORE_REQUIRES_REVIEW.json').exists())
        finally:w.close()
    def test_restored_standard_ticket_does_not_autostart(self):
        ticket=self.w.tickets.create(self.pid,{'goal':'test','profiles':['demo']})
        from zipfile import ZipFile
        target=self.root/'safe.zip';self.w.backup(target);restored=self.root/'restored-safe'
        with ZipFile(target) as z:z.extractall(restored)
        w=Workbench(restored,lock=False)
        try:self.assertEqual(w.store.object(self.pid,ticket['id'])['status'],'attention')
        finally:w.close()

class ChangedEvidenceTests(Base):
    def test_updated_archived_draft_starts_fresh_round(self):
        m,r=self.launch(max_rounds=2);self.complete(r);self.m.tick()
        self.assertEqual(self.m.get(m['id'])['state'],'scheduled')
        self.s.update_run(r['id'],status='stale');self.clock.advance(2)
        with patch.object(self.w.engine,'start'):self.m.tick()
        fresh=self.m.get(m['id']);self.assertEqual(fresh['rounds'],2);self.assertNotEqual(fresh['current_run'],r['id'])
        self.assertEqual(self.s.run(r['id'])['status'],'stale');self.assertFalse(self.s.run(r['id'])['accepted_at'])
    def test_unarchived_stale_is_not_blindly_replayed(self):
        m,r=self.launch();self.s.update_run(r['id'],status='stale');self.m.tick()
        self.assertEqual(self.m.get(m['id'])['state'],'attention')

class FinalRequestBudgetTests(Base):
    runtime_mode="legacy"
    def test_runtime_guidance_is_included_before_rebuild_decision(self):
        from aovs.providers import build_request
        from aovs.context import profile_fingerprint
        from aovs.util import text_tokens
        with patch.object(self.w.engine,'start'):
            r=self.w.engine.create(self.pid,'测试最终请求预算',['demo'],max_calls=10)
        p=self.w.config.profile('demo');history=[{'role':'user','content':''}]
        size=text_tokens(dumps(build_request(p,'short',history,SPECS)))
        history[0]['content']='x'*(p['input_budget']-size-20)
        self.assertEqual(text_tokens(dumps(build_request(p,'short',history,SPECS))),p['input_budget']-20)
        cp={'instructions':'short','history':history,'profile_id':'demo','protocol':'mock','profile':p,
            'fingerprint':profile_fingerprint(p),'project_revision':1,'epoch_steps':1,'epoch_id':'edge'}
        self.s.update_run(r['id'],checkpoint=cp)
        with patch.object(self.w.engine.scheduler,'choose',return_value=(p,{'action':'generate','bottleneck':'candidate','signals':{}})):
            self.w.engine.start(r['id']);finished=self.w.engine.wait(r['id'])
        self.assertEqual(finished['status'],'needs_review',finished['error'])
        self.assertTrue(any(e['kind']=='context_built' for e in self.s.events(r['id'],limit=500)))

class BackupLockOrderTests(Base):
    def test_backup_matches_approval_lock_order(self):
        events=[]
        class Traced:
            def __init__(self,name,lock):self.name,self.lock=name,lock
            def __enter__(self):self.lock.acquire();events.append(self.name);return self
            def __exit__(self,*a):self.lock.release()
        store_lock=Traced('store',self.s.lock);workspace_lock=Traced('workspace',self.w.workspace.lock)
        def backup(path):events.append('backup');path.write_bytes(b'fixture')
        with patch.object(self.s,'lock',store_lock),patch.object(self.w.workspace,'lock',workspace_lock),patch.object(self.w,'backup',side_effect=backup):
            self.m.maintenance(force=True)
        idx=events.index('backup');self.assertEqual(events[idx-2:idx],['workspace','store'])

class ManualRecoveryTests(Base):
    def test_manual_resume_can_retry_after_key_replacement(self):
        m,r=self.launch();self.error(r,'http_401');self.m.tick()
        self.assertEqual(self.m.get(m['id'])['state'],'attention')
        self.m.action(m['id'],'resume')
        with patch.object(self.w.engine,'resume') as resume:self.m.tick();resume.assert_called_once_with(r['id'])
        self.assertEqual(self.m.get(m['id'])['state'],'running')
    def test_manual_resume_only_resets_stagnation_not_resource_limits(self):
        m,r=self.launch();self.reserve(r,100);self.m.action(m['id'],'pause')
        with self.s.transaction() as c:c.execute('UPDATE missions SET no_progress=3,retry_count=4 WHERE id=?',(m['id'],))
        self.s.update_run(r['id'],status='paused');self.m.action(m['id'],'resume')
        m2=self.m.get(m['id']);self.assertEqual(m2['no_progress'],0);self.assertEqual(m2['calls'],1)
        self.assertEqual(m2['retry_count'],4);self.assertEqual(m2['deadline'],m['deadline'])

if __name__=='__main__':unittest.main()
