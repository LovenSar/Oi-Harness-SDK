from __future__ import annotations
import copy,io,json,sqlite3,tempfile,time,unittest,zipfile,threading,urllib.request
from pathlib import Path
from unittest.mock import patch
from tests.test_research import Base,MODEL
from aovs.providers import Adapter,ModelResult,parse_result
from aovs.context import profile_fingerprint
from aovs.config import DEFAULT_PROFILE
from aovs.lab_api import post_lab,get_lab
from aovs.capabilities import probe
from aovs.research_tools import dispatch
from aovs.research import ResearchStore
from aovs.experiments import run_suite,PolicyRegistry
from aovs.util import AppError,digest,dumps
from aovs.server import Server


def call_response(calls):
    tools=[{'id':str(i),'type':'function','function':{'name':n,'arguments':dumps(a)}} for i,(n,a) in enumerate(calls)]
    return parse_result('chat',{'choices':[{'message':{'role':'assistant','tool_calls':tools,'content':None},'finish_reason':'tool_calls'}],'usage':{'prompt_tokens':150,'completion_tokens':50}})

class ReviewerTests(Base):
    runtime_mode="legacy"
    def test_tool_review_rechecks_source_and_records_blocker(self):
        source=self.src;self.reads=0
        class Fixture(Adapter):
            def complete(inner,p,key,body,meta=None):
                if (meta or {}).get('review'):
                    self.reads+=1
                    if self.reads==1:return call_response([('read_source',{'source_id':source['id'],'start_line':1,'max_lines':3})])
                    return call_response([('review_action',{'action':'finding','payload_json':dumps({'title':'检查适用范围','severity':'blocker','evidence':'未验证Windows','remedy':'补充限定'})}),('review_action',{'action':'finish','payload_json':dumps({'summary':'有待解决阻断项'})})])
                return super().complete(p,key,body,meta)
        self.w.engine.adapter=Fixture()
        r=self.w.engine.create(self.pid,'研究KEYTERM',['demo'],'demo',max_calls=20,max_budget=600000);r=self.w.engine.wait(r['id'])
        self.assertEqual(r['status'],'needs_review',r['error']);self.assertEqual(self.reads,2)
        self.assertEqual(len(self.s.objects(self.pid,'finding')),1)
        with self.assertRaises(AppError):self.s.accept_report(r['id'])
    def test_review_multi_call_approval_resume_not_duplicate(self):
        suite=self.w.workspace.acceptance.install(self.pid,{'title':'user tests','python_tests':{'test_a.py':'import unittest\nclass A(unittest.TestCase):\n def test_a(self): self.assertTrue(True)'}})
        first=True;requests=[];source=self.src
        class Fixture(Adapter):
            def complete(inner,p,key,body,meta=None):
                nonlocal first
                if (meta or {}).get('review'):
                    requests.append(body)
                    if first:
                        first=False
                        return call_response([('read_source',{'source_id':source['id'],'start_line':1,'max_lines':2}),('review_action',{'action':'request_tests','payload_json':dumps({'suite_id':suite['id']})}),('list_sources',{})])
                    return call_response([('review_action',{'action':'finish','payload_json':dumps({'summary':'用户未批准代码测试；不称测试通过'})})])
                return super().complete(p,key,body,meta)
        self.w.engine.adapter=Fixture();r=self.w.engine.create(self.pid,'研究KEYTERM',['demo'],'demo',max_calls=20,max_budget=600000);r=self.w.engine.wait(r['id'])
        self.assertEqual(r['status'],'awaiting_approval',r['error']);a=self.s.approvals(self.pid)[0];self.w.workspace.decide(a['id'],False)
        self.w.engine.resume(r['id']);r=self.w.engine.wait(r['id']);self.assertEqual(r['status'],'needs_review',r['error'])
        msgs=requests[-1]['messages'];groups=[x for x in msgs if x.get('role')=='assistant' and x.get('tool_calls')]
        self.assertEqual(len(groups),1);self.assertEqual(len([x for x in msgs if x.get('role')=='tool']),3)
    def test_review_finish_skips_later_actions(self):
        class Fixture(Adapter):
            def complete(inner,p,key,body,meta=None):
                if (meta or {}).get('review'):return call_response([('review_action',{'action':'finish','payload_json':dumps({'summary':'done'})}),('review_action',{'action':'finding','payload_json':dumps({'title':'must not run','severity':'blocker','evidence':'x','remedy':'x'})})])
                return super().complete(p,key,body,meta)
        self.w.engine.adapter=Fixture();r=self.w.engine.create(self.pid,'研究',['demo'],'demo');r=self.w.engine.wait(r['id']);self.assertEqual(self.s.objects(self.pid,'finding'),[])
    def test_independent_request_after_report_returns_to_review(self):
        suite=self.w.workspace.acceptance.install(self.pid,{'title':'code','python_tests':{'test_a.py':'pass'}});r=self.runrec();self.report(r)
        a=post_lab(self.w,self.pid,'request_acceptance',{'run_id':r['id'],'suite_id':suite['id']});self.assertEqual(self.s.run(r['id'])['status'],'awaiting_approval')
        self.w.workspace.decide(a['id'],False);self.assertEqual(self.s.run(r['id'])['status'],'needs_review')

class CompatibilityTests(Base):
    def test_probe_is_two_billed_calls_and_recorded(self):
        v=probe(self.w,self.pid,'demo');self.assertTrue(v['body']['tool_roundtrip_passed']);self.assertEqual(v['body']['calls'],2);self.assertFalse(v['body']['reasoning_effect_verified'])
    def test_strict_requires_exact_fingerprint(self):
        r=self.runrec({'require_capability_test':True})
        with self.assertRaises(ValueError):self.w.engine.scheduler.choose(r)
        probe(self.w,self.pid,'demo');self.assertEqual(self.w.engine.scheduler.choose(r)[0]['id'],'demo')
        p=self.w.config.profile('demo');p['model']='changed';self.w.config.save_profile(p)
        with self.assertRaises(ValueError):self.w.engine.scheduler.choose(r)
    def test_calibration_changes_actual_model_choice(self):
        second={**self.w.config.profile('demo'),'id':'better','name':'第二个测试配置'};self.w.config.save_profile(second)
        r=self.s.create_run(self.pid,'研究',['demo','better']);self.s.set_options(r['id'],{'min_calibration_samples':4})
        for profile,reward in [('demo',0),('better',1)]:
            p=self.w.config.profile(profile)
            for _ in range(4):self.s.add_sample(self.pid,profile,profile_fingerprint(p),'information','retrieve',reward,100,1,'user_verified')
        p,d=self.w.engine.scheduler.choose(r);self.assertEqual(p['id'],'better');self.assertEqual(d['mode'],'calibrated_lower_reward_per_cost')
    def test_calibration_does_not_cross_project(self):
        r=self.runrec();p=self.w.config.profile('demo');other=self.s.create_project('other')
        for _ in range(8):self.s.add_sample(other['id'],'demo',profile_fingerprint(p),'information','retrieve',1,1,1,'user_verified')
        self.assertEqual(self.w.engine.scheduler.choose(r)[1]['mode'],'uncalibrated_safe_baseline')
    def test_resume_cannot_expand_data_allowlist(self):
        self.w.config.save_profile({**self.w.config.profile('demo'),'id':'other'});r=self.runrec({'profile_allowlist':['demo']});self.s.update_run(r['id'],status='paused')
        with self.assertRaises(AppError):self.w.engine.resume(r['id'],'other')
    def test_reviewer_must_be_on_data_allowlist(self):
        self.w.config.save_profile({**self.w.config.profile('demo'),'id':'other'})
        with self.assertRaises(AppError):self.w.engine.create(self.pid,'x',['demo'],'other',options={'profile_allowlist':['demo']})
    def test_failed_request_has_unknown_cost_metric(self):
        class Fail:
            def complete(*a,**kw):raise AppError('network fixture',502)
        self.w.engine.adapter=Fail();r=self.w.engine.create(self.pid,'x',['demo']);r=self.w.engine.wait(r['id'])
        rows=self.s.metrics(r['id']);self.assertTrue(any(x['body'].get('cost_unknown') for x in rows));self.assertEqual(r['calls'],1)

class SkillLifecycle(Base):
    def qualified(self,goal):
        r=self.s.create_run(self.pid,goal,['demo']);self.s.update_run(r['id'],status='running');self.report(r);self.w.workspace.acceptance.evaluate_text(r['id']);self.s.accept_report(r['id']);return r
    def test_two_verified_tasks_required_then_revoke(self):
        self.w.workspace.acceptance.install(self.pid,{'title':'checks','checks':[{'kind':'contains','value':'Linux'}]})
        skill=self.s.create_skill(self.pid,'核查','read then verify','Linux only',[self.src['id']])
        a=self.qualified('task A');self.s.validate_skill(self.pid,skill['id'],a['id'])
        with self.assertRaises(AppError):self.s.promote_skill(self.pid,skill['id'])
        b=self.qualified('task B');self.s.validate_skill(self.pid,skill['id'],b['id']);self.assertEqual(self.s.promote_skill(self.pid,skill['id'])['status'],'active')
        self.assertEqual(self.s.revoke_skill(self.pid,skill['id'],'condition changed')['status'],'revoked')
    def test_guidance_expiration(self):
        r=self.runrec();v=self.s.put_object(self.pid,'guidance',{'text':'temporary'},r['id'],'temporary');self.s.expire_guidance(r['id']);self.assertEqual(self.s.object(self.pid,v['id'])['status'],'expired')
    def test_world_revision_keeps_history_invalidates_prediction(self):
        w=post_lab(self.w,self.pid,'world',{'model':MODEL});pred=post_lab(self.w,self.pid,'simulate',{'model_id':w['id'],'algorithm':'bfs'});modified=copy.deepcopy(MODEL);modified['goal']={'phase':1}
        post_lab(self.w,self.pid,'world',{'model_id':w['id'],'model':modified,'reason':'new observed constraint'});self.assertEqual(self.s.object(self.pid,pred['id'])['status'],'stale')
        with self.s.connect() as c:self.assertEqual(c.execute('SELECT count(*) FROM object_revisions WHERE object_id=?',(w['id'],)).fetchone()[0],1)

class TicketTests(Base):
    def test_ticket_launch_once_waits_for_acceptance(self):
        t=self.w.tickets.create(self.pid,{'goal':'research','profiles':['demo'],'repeats':2});self.w.tickets.tick();t=self.s.object(self.pid,t['id']);self.assertEqual(len(t['body']['runs']),1)
        r=self.w.engine.wait(t['body']['runs'][0]);self.w.tickets.tick();self.assertEqual(len(self.s.object(self.pid,t['id'])['body']['runs']),1)
        self.s.accept_report(r['id']);self.w.tickets.tick();updated=self.s.object(self.pid,t['id']);self.assertEqual(updated['status'],'scheduled');self.assertEqual(updated['body']['remaining'],1)
    def test_future_ticket_not_launched(self):
        t=self.w.tickets.create(self.pid,{'goal':'future','profiles':['demo'],'not_before':'2099-01-01T00:00:00Z'});self.w.tickets.tick();self.assertEqual(self.s.object(self.pid,t['id'])['body']['runs'],[])
    def test_cancel_ticket(self):
        t=self.w.tickets.create(self.pid,{'goal':'x','profiles':['demo']});self.w.tickets.cancel(self.pid,t['id']);self.w.tickets.tick();self.assertEqual(self.s.object(self.pid,t['id'])['status'],'cancelled')
    def test_ambiguous_launch_not_replayed(self):
        t=self.s.put_object(self.pid,'ticket',{'goal':'x'},status='launching')
        from aovs.jobs import Tickets
        other=Tickets(self.w);self.assertEqual(self.s.object(self.pid,t['id'])['status'],'attention');other.close()
    def test_no_timezone_rejected(self):
        with self.assertRaises(AppError):self.w.tickets.create(self.pid,{'goal':'x','profiles':['demo'],'not_before':'2026-11-04T12:00:00'})

class PackagingAndAPI(Base):
    def test_complete_prior_research_import_idempotent(self):
        a=self.w.seed_previous(self.pid);b=self.w.seed_previous(self.pid);self.assertEqual(a['imported'],b['imported']);self.assertGreaterEqual(len(a['imported']),11)
    def test_export_contains_research_graph_and_options(self):
        r=self.runrec();self.bundle();raw=self.w.project_export(self.pid)
        with zipfile.ZipFile(io.BytesIO(raw)) as z:self.assertIn('research/graph.json',z.namelist());self.assertIn('runs/'+r['id']+'/research-options.json',z.namelist());self.assertNotIn('secrets.json',z.namelist())
    def test_backup_includes_protected_suites(self):
        suite=self.w.workspace.acceptance.install(self.pid,{'title':'verify','checks':[{'kind':'contains','value':'x'}]});target=self.root/'backup.zip';self.w.backup(target)
        with zipfile.ZipFile(target) as z:self.assertIn('acceptance/'+self.pid+'/'+suite['body']['filename'],z.namelist())
    def test_migrate_original_store(self):
        from aovs.store import Store
        f=self.root/'original.sqlite';old=Store(f);p=old.create_project('legacy');old.add_source(p['id'],'original','content','original:1');new=ResearchStore(f)
        self.assertEqual(new.project(p['id'])['title'],'legacy');self.assertEqual(len(new.objects(p['id'],'source')),1)
    def test_research_http_authenticated(self):
        server=Server(self.w,0);threading.Thread(target=server.serve_forever,daemon=True).start()
        try:
            req=urllib.request.Request(server.origin+'/api/projects/'+self.pid+'/research',headers={'X-AOVS-Token':server.token})
            with urllib.request.urlopen(req) as r:body=json.load(r)
            self.assertEqual(body['project']['id'],self.pid)
            req=urllib.request.Request(server.origin+'/api/projects/'+self.pid+'/research/world',headers={'X-AOVS-Token':server.token,'Content-Type':'application/json'},data=dumps({'model':MODEL}).encode())
            with urllib.request.urlopen(req) as r:obj=json.load(r)
            self.assertEqual(obj['kind'],'world_model')
        finally:server.shutdown();server.server_close()
    def test_lab_endpoint_no_auth_for_static_only(self):
        server=Server(self.w,0);threading.Thread(target=server.serve_forever,daemon=True).start()
        try:
            with urllib.request.urlopen(server.origin+'/lab') as r:self.assertIn('研究控制台',r.read().decode())
            with self.assertRaises(urllib.error.HTTPError):urllib.request.urlopen(server.origin+'/api/projects/'+self.pid+'/research')
        finally:server.shutdown();server.server_close()
    def test_policy_eval_records_exact_configuration_hash(self):
        reg=PolicyRegistry(self.s);p=reg.propose(self.pid,'test',{'search_mode':'off'})
        output=self.root/'eval.json';suite=Path(__file__).resolve().parents[1]/'examples/eval_tasks.json'
        result=run_suite(self.w,suite,output,baselines=['B5'],split='calibration',options_override=p['body']['options'])
        reg.register_evaluation(self.pid,p['id'],result);self.assertEqual(result['policy_options_sha256'],digest(dumps(p['body']['options'])))

class VisionTests(Base):
    def test_optional_pdf_render_and_native_messages(self):
        try:import pypdfium2;from reportlab.pdfgen.canvas import Canvas
        except ImportError:self.skipTest('optional PDF renderer or development fixture dependency unavailable')
        from aovs.vision import render_page,image_message
        b=io.BytesIO();c=Canvas(b);c.drawString(50,780,'AOVS synthetic chart: 10 / 20');c.save();raw=b.getvalue()
        s=self.s.add_source(self.pid,'synthetic PDF','synthetic extracted text','fixture:pdf',raw=raw,media_type='application/pdf');render=render_page(self.s,self.pid,s['id'],1)
        self.assertTrue(render['rendered']);self.assertFalse(render['viewed_by_model'])
        self.assertIsNone(image_message(self.s,self.pid,render,DEFAULT_PROFILE))
        chat=image_message(self.s,self.pid,render,{**DEFAULT_PROFILE,'protocol':'chat','vision':True});self.assertEqual(chat['content'][1]['type'],'image_url')
        response=image_message(self.s,self.pid,render,{**DEFAULT_PROFILE,'protocol':'responses','vision':True});self.assertEqual(response['content'][1]['type'],'input_image')
    def test_plaintext_not_pdf(self):
        from aovs.vision import render_page
        with self.assertRaises(AppError):render_page(self.s,self.pid,self.src['id'],1)
