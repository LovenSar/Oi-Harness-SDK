"""0.4 regression: no real provider calls, no Docker daemon implied."""
from __future__ import annotations
import copy,json,os,tempfile,time,threading,unittest,urllib.request,urllib.error
from pathlib import Path
from unittest.mock import patch
from aovs.config import DEFAULT_PROFILE,validate_profile,check_research_profile,credential_from_env
from aovs.providers import build_request
from aovs.service import Workbench
from aovs.server import Server
from aovs.util import AppError,dumps,atomic_json
from aovs.unattended import UNLIMITED_FIELDS
from aovs.counting import count_request,count_text
from aovs.container_runtime import load_access_token,prepare_container,watchdog

ROOT=Path(__file__).resolve().parents[1]
def research_profile(**kw):
    return validate_profile({**DEFAULT_PROFILE,'id':'big','name':'Fixture 1M max','context_window':1050000,'input_budget':913808,'max_output_tokens':128000,
      'context_safety_margin':8192,'reasoning_policy':'highest','supported_reasoning_efforts':['high','xhigh','max'],'reasoning_effort':'max',
      'capability_source':'TEST FIXTURE ONLY, NOT A REAL PROVIDER','timeout':180,**kw})

class ProfileTests(unittest.TestCase):
    def test_highest_resolves_max(self):
        p=research_profile();self.assertEqual(p['reasoning_effort'],'max');check_research_profile(p)
    def test_highest_resolves_native_high(self):
        p=research_profile(reasoning_effort='',supported_reasoning_efforts=['low','medium','high']);self.assertEqual(p['reasoning_effort'],'high')
    def test_highest_requires_source(self):
        with self.assertRaises(AppError):research_profile(capability_source='')
    def test_highest_requires_levels(self):
        with self.assertRaises(AppError):research_profile(supported_reasoning_efforts=[])
    def test_no_conflicting_effort(self):
        with self.assertRaises(AppError):research_profile(reasoning_effort='high')
    def test_no_invented_effort(self):
        with self.assertRaises(AppError):research_profile(supported_reasoning_efforts=['ultra'])
    def test_claude_not_silent_highest(self):
        with self.assertRaises(AppError):research_profile(provider='claude')
    def test_strict_rejects_small_model(self):
        p=validate_profile(DEFAULT_PROFILE)
        with self.assertRaises(AppError):check_research_profile(p)
    def test_strict_rejects_small_input_budget(self):
        with self.assertRaises(AppError):check_research_profile(research_profile(input_budget=16000))
    def test_context_reserves_output(self):
        with self.assertRaises(AppError):research_profile(input_budget=1000000)
    def test_context_exact_sum(self):
        p=research_profile();self.assertEqual(p['input_budget']+p['max_output_tokens']+p['context_safety_margin'],1050000)
    def test_long_timeout_supported(self):
        self.assertEqual(research_profile(timeout=7200)['timeout'],7200)
        with self.assertRaises(AppError):research_profile(timeout=9999999)
    def test_responses_max_sent(self):
        p=research_profile(protocol='responses',provider='openai',base_url='https://api.openai.com/v1')
        b=build_request(p,'system',[{'role':'user','content':'hi'}]);self.assertEqual(b['reasoning'],{'effort':'max'});self.assertEqual(b['max_output_tokens'],128000)
    def test_chat_high_sent(self):
        p=research_profile(protocol='chat',provider='custom',base_url='https://example.com/v1',reasoning_effort='',supported_reasoning_efforts=['high'])
        self.assertEqual(build_request(p,'s',[])['reasoning_effort'],'high')
    def test_utf8_mode_compatible(self):
        p=research_profile();self.assertEqual(count_text(p,'研究'),len('研究'.encode())+16)
    def test_tokenizer_selected_not_silent_proxy(self):
        class Enc:
            def encode(self,text,disallowed_special=()):return [0]*17
        p=research_profile(token_counter='tiktoken')
        with patch('aovs.counting.encoder',return_value=Enc()):self.assertEqual(count_request(p,{'data':'large'}),33)
    def test_missing_tokenizer_fails_closed(self):
        with patch('aovs.counting.encoder',side_effect=AppError('no encoder')):
            with self.assertRaises(AppError):count_text(research_profile(token_counter='tiktoken'),'abc')
    def test_million_byte_payload_is_not_million_tokens_claim(self):
        p=research_profile();body=build_request(p,'sys',[{'role':'user','content':'x'*1000000}]);self.assertGreater(count_request(p,body),p['input_budget'])
    def test_trusted_internal_http_explicit(self):
        with patch.dict(os.environ,{'AOVS_TRUSTED_HTTP_MODEL_HOSTS':'llm'}):
            p=research_profile(protocol='chat',provider='custom',base_url='http://llm:8000/v1');self.assertIn('llm',p['base_url'])
        with patch.dict(os.environ,{'AOVS_TRUSTED_HTTP_MODEL_HOSTS':''}):
            with self.assertRaises(AppError):research_profile(protocol='chat',provider='custom',base_url='http://llm:8000/v1')

class Base(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name).resolve();self.w=Workbench(self.path,lock=False);self.s=self.w.store;self.m=self.w.missions
        self.pid=self.s.create_project('research','preserve conditions',False)['id'];self.s.add_source(self.pid,'evidence','This is a fixture.\nNot a real model result.','fixture:test')
        self.w.config.save_profile(research_profile());self.t=time.time();self.m.clock=lambda:self.t
    def tearDown(self):self.w.close();self.tmp.cleanup()
    def create(self,**kw):
        return self.m.create(self.pid,{'goal':'research with conditions','policy':{'resource_mode':'research_unlimited','allow_unlimited_usage':True,'profiles':['big'],'require_max_1m':True,'interval_seconds':1,'min_call_interval_seconds':0,**kw}})
    def launch(self,**kw):
        m=self.create(**kw)
        with patch.object(self.w.engine,'start'):self.m.tick()
        m=self.m.get(m['id']);r=self.s.run(m['current_run']);self.s.update_run(r['id'],status='running');return m,self.s.run(r['id'])

class UnlimitedTests(Base):
    def test_none_caps_and_zero_deadline(self):
        m=self.create();self.assertEqual(m['deadline'],0)
        for k in UNLIMITED_FIELDS:self.assertIsNone(m['policy'][k])
    def test_explicit_ack_required(self):
        with self.assertRaises(AppError):self.create(allow_unlimited_usage=False)
    def test_mixed_caps_rejected(self):
        with self.assertRaises(AppError):self.create(total_max_calls=20)
    def test_budget_money_not_unlimited(self):
        with self.assertRaises(AppError):self.create(max_estimated_usd=5)
    def test_strict_review_model_checked(self):
        with self.assertRaises(AppError):self.create(reviewer='demo')
    def test_time_unit_not_cut_thinking(self):
        with self.assertRaises(AppError):self.create(round_max_seconds=60)
    def test_zero_run_token_budget_means_no_quota(self):
        m,r=self.launch();self.assertEqual(r['max_budget'],0)
        cid=self.s.reserve_call(r['id'],self.w.config.profile('big'),2_000_000_000,'fixture')
        self.assertEqual(self.m.get(m['id'])['reserved_tokens'],2_000_000_000)
        self.s.complete_call(cid,'received',1,1,0,'stop')
        self.assertEqual(self.m.get(m['id'])['reserved_tokens'],2_000_000_000)
    def test_daily_and_total_not_blocked_by_old_limits(self):
        m,r=self.launch()
        with self.s.transaction() as c:
            c.execute('UPDATE missions SET calls=999999,reserved_tokens=9999999999 WHERE id=?',(m['id'],))
        self.s.reserve_call(r['id'],self.w.config.profile('big'),2_000_000,'x')
        self.assertEqual(self.m.get(m['id'])['calls'],1000000)
    def test_no_expiry_after_one_year(self):
        m,r=self.launch();self.t+=400*86400;self.m.guard_run(r['id'])
    def test_null_in_context_packet(self):
        _,r=self.launch();packet=self.m.context_packet(r['id']);self.assertIsNone(packet['deadline_utc']);self.assertIsNone(packet['total_calls_remaining'])
    def test_network_ledger_has_no_quota_but_permission_stays(self):
        m,r=self.launch()
        with self.assertRaises(AppError):self.m.guard_tool(r['id'],'fetch_url',{'url':'https://example.com'})
        self.assertEqual(self.m.get(m['id'])['state'],'attention')
    def test_network_admission_none_comparison(self):
        self.s.update_project(self.pid,'research','preserve',True)
        m,r=self.launch(allow_network=True)
        self.m.reserve_network(r['id'],'one','fetch_url');self.m.reserve_network(r['id'],'two','fetch_url')
        self.assertEqual(self.m.status()['missions'][0]['network_requests'],2)
    def test_cancel_blocks_reservation(self):
        m,r=self.launch();self.m.action(m['id'],'cancel')
        with self.assertRaises(AppError):self.s.reserve_call(r['id'],self.w.config.profile('big'),100,'x')
    def test_no_1_second_deadline_clamp(self):
        _,r=self.launch();p=self.w.config.profile('big');captured=[];old=self.w.engine.adapter.complete
        def complete(p,key,body,meta):captured.append(p['timeout']);return old(p,key,body,meta)
        with patch.object(self.w.engine.adapter,'complete',side_effect=complete):
            self.w.engine._invoke(r['id'],p,build_request(p,'test',[]),{'review':True})
        self.assertEqual(captured,[180])
    def test_highest_connection_preserves_output(self):
        calls=[];old=self.w.adapter.complete
        def complete(p,key,body,meta):calls.append(body);return old(p,key,body,meta)
        with patch.object(self.w.adapter,'complete',side_effect=complete):self.w.connection_test('big')
        self.assertEqual(calls[0]['max_tokens'],128000)
    def test_tool_probe_128k_reservation_succeeds(self):
        from aovs.capabilities import probe
        result=probe(self.w,self.pid,'big');self.assertTrue(result['body']['tool_roundtrip_passed'],result)
    def test_last_short_work_unit_yields_before_paid_call(self):
        _,r=self.launch(round_max_seconds=300)
        self.s.update_run(r['id'],elapsed=200)
        with self.assertRaises(AppError) as e:self.w.engine._invoke(r['id'],self.w.config.profile('big'),{},{} )
        self.assertEqual(e.exception.code,'budget');self.assertEqual(self.s.run(r['id'])['calls'],0)
    def test_work_unit_rotates_without_total_end(self):
        m,r=self.launch(round_max_calls=1)
        self.s.update_run(r['id'],status='budget',plan='continue this plan',open_questions='retain condition')
        self.m.tick();self.t+=2
        with patch.object(self.w.engine,'start'):self.m.tick()
        m=self.m.get(m['id']);new=self.s.run(m['current_run'])
        self.assertEqual(m['rounds'],2);self.assertEqual(new['plan'],'continue this plan');self.assertEqual(new['max_budget'],0)
    def test_retry_total_is_telemetry_not_lifetime_cap(self):
        m,r=self.launch(max_retries=3)
        with self.s.transaction() as c:c.execute('UPDATE missions SET retry_count=200,retry_streak=0 WHERE id=?',(m['id'],))
        self.m._retry(self.m.get(m['id']),r,{'code':'http_503','message':'temporary'})
        self.assertEqual(self.m.get(m['id'])['state'],'retry_wait')
    def test_retry_streak_remains_bounded(self):
        m,r=self.launch(max_retries=3)
        with self.s.transaction() as c:c.execute('UPDATE missions SET retry_count=3,retry_streak=3 WHERE id=?',(m['id'],))
        self.m._retry(self.m.get(m['id']),r,{'code':'http_503','message':'temporary'})
        self.assertEqual(self.m.get(m['id'])['state'],'attention')
    def test_reopen_preserves_unlimited_and_ledger(self):
        m,r=self.launch();self.s.reserve_call(r['id'],self.w.config.profile('big'),128000,'x')
        self.w.close();self.w=Workbench(self.path,lock=False);self.s=self.w.store;self.m=self.w.missions
        again=self.m.get(m['id']);self.assertEqual(again['calls'],1);self.assertIsNone(again['policy']['total_max_tokens']);self.assertEqual(again['deadline'],0)
    def test_long_demo_archives_not_accepts(self):
        m=self.create(round_max_calls=16,no_progress_rounds=3)
        self.m.tick();rid=self.m.get(m['id'])['current_run'];r=self.w.engine.wait(rid)
        self.assertEqual(r['status'],'needs_review');self.assertFalse(r['accepted_at']);self.m.tick()
        self.assertEqual(self.m.get(m['id'])['state'],'scheduled')
    def test_schema_does_not_silently_upgrade_old_grant(self):
        m=self.m.create(self.pid,{'goal':'bounded','policy':{}});self.assertEqual(m['policy']['total_max_calls'],200)

class ContainerTests(Base):
    def test_secret_file_read_and_redaction(self):
        path=self.path/'key.txt';path.write_text('secret-key-fixture\n')
        with patch.dict(os.environ,{'TEST_KEY_FILE':str(path),'TEST_KEY':''}):
            p=research_profile(api_key_env='TEST_KEY');self.w.config.save_profile(p)
            self.assertEqual(self.w.config.key(p),'secret-key-fixture');self.assertNotIn('secret-key-fixture',self.w.config.redact('secret-key-fixture'))
    def test_bad_secret_file_not_printed(self):
        with patch.dict(os.environ,{'TEST_KEY_FILE':str(self.path/'missing'),'TEST_KEY':''}):
            with self.assertRaises(AppError):credential_from_env('TEST_KEY')
    def test_stable_token_on_restart(self):
        self.assertEqual(load_access_token(self.path),load_access_token(self.path))
    def test_boot_import_no_overwrite(self):
        p=research_profile();p['id']='new';file=self.path/'profiles.json';file.write_text(dumps([p]))
        with patch.dict(os.environ,{'AOVS_PROFILES_FILE':str(file)}):
            prepare_container(self.w);p['model']='changed';file.write_text(dumps([p]));prepare_container(self.w)
        self.assertNotEqual(self.w.config.profile('new')['model'],'changed')
    def test_restart_circuit_pauses_grant(self):
        m=self.create();atomic_json(self.path/'runtime'/'container-starts.json',{'starts':[time.time()]*7})
        with patch.dict(os.environ,{'AOVS_PROFILES_FILE':''}):prepare_container(self.w)
        self.assertEqual(self.m.get(m['id'])['state'],'paused')
    def test_watchdog_explicit_restart_request(self):
        class Stop:
            def wait(self,n):return False
        self.m.restart_requested='fixture';codes=[];watchdog(self.w,Stop(),exit_fn=codes.append)
        self.assertEqual(codes,[75])
    def test_watchdog_does_not_kill_healthy_long_inference(self):
        class Stop:
            count=0
            def wait(self,n):self.count+=1;return self.count>1
        self.m.last_success=time.time();codes=[];watchdog(self.w,Stop(),exit_fn=codes.append)
        self.assertEqual(codes,[])
    def test_docker_recipe_no_socket_or_privileged(self):
        text=(ROOT.parents[2]/'compose.yaml').read_text(encoding='utf-8')
        text=text.split('  workbench:',1)[1].split('\n  gateway:',1)[0]
        self.assertNotIn('docker.sock',text);self.assertNotIn('privileged: true',text)
        self.assertIn('127.0.0.1:',text);self.assertIn('unless-stopped',text);self.assertIn('read_only: true',text)
    def test_public_origin_bound_exactly(self):
        server=Server(self.w,0,host='0.0.0.0',public_origin='http://127.0.0.1:19000');threading.Thread(target=server.serve_forever,daemon=True).start()
        try:
            url=f'http://127.0.0.1:{server.port}/api/bootstrap'
            req=urllib.request.Request(url,headers={'X-AOVS-Token':server.token,'Host':'127.0.0.1:19000','Origin':'http://127.0.0.1:19000'})
            with urllib.request.urlopen(req,timeout=3) as res:self.assertEqual(res.status,200)
            req=urllib.request.Request(url,headers={'X-AOVS-Token':server.token,'Host':'evil.test','Origin':'http://evil.test'})
            with self.assertRaises(urllib.error.HTTPError):urllib.request.urlopen(req,timeout=3)
        finally:server.shutdown();server.server_close()
    def test_posix_restart_rebind_after_http(self):
        if os.name=="nt":self.skipTest("POSIX socket semantics")
        s=Server(self.w,0);port=s.port
        thread=threading.Thread(target=s.serve_forever,daemon=True);thread.start()
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health",timeout=3) as r:r.read()
        s.shutdown();s.server_close();thread.join()
        s2=Server(self.w,port);s2.server_close()
    def test_invalid_origin_rejected(self):
        for origin in ['http://user:pass@example.com','http://example.com/path','https://example.com?x=1']:
            with self.assertRaises(AppError):Server(self.w,0,public_origin=origin)

if __name__=='__main__':unittest.main()
