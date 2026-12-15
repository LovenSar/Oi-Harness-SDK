from __future__ import annotations
import copy,json,tempfile,unittest,zipfile,io
from pathlib import Path
from unittest.mock import patch
from aovs.service import Workbench
from aovs.research import validate_options,DEFAULT_OPTIONS
from aovs.context import ContextBuilder,profile_fingerprint
from aovs.config import DEFAULT_PROFILE
from aovs.controller import Scheduler
from aovs.tools import SPECS
from aovs.util import AppError,digest,dumps
from aovs.world import plan,validate_model,transition,compare_prediction
from aovs.verification import validate_suite
from aovs.experiments import preservation_score,paired_bootstrap,PolicyRegistry,load_suite

class Base(unittest.TestCase):
    runtime_mode="core"
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name).resolve();self.w=Workbench(self.root,lock=False,runtime_mode=self.runtime_mode);self.s=self.w.store
        self.p=self.s.create_project('研究验收','必须保留条件与反证',False);self.pid=self.p['id']
        self.src=self.s.add_source(self.pid,'重要资料','KEYTERM 只在Linux测试。\n没有进行Windows验证。\n本例不代表通用性能。','source:A')
    def tearDown(self):self.w.close();self.tmp.cleanup()
    def runrec(self,options=None):
        r=self.s.create_run(self.pid,'研究KEYTERM条件',['demo']);self.s.set_options(r['id'],options or {});self.s.update_run(r['id'],status='running');return self.s.run(r['id'])
    def read(self,r,s=None):
        x=s or self.src;self.s.read_source(self.pid,x['id'],1,120,r['id'])
    def report(self,r):
        self.read(r);self.s.submit_report(r['id'],'报告','只在Linux测试；没有Windows验证。 '+f"[{self.src['id']}:L1-L3]",self.p['revision']);self.s.update_run(r['id'],status='needs_review')
    def bundle(self,mandatory=True):
        return self.s.add_bundle(self.pid,'条件整体',[{'source_id':self.src['id'],'start_line':1,'end_line':3}],'Linux','无Windows验证','没有跨平台证明',mandatory)

class Options(Base):
    def test_unknown_rejected(self):
        with self.assertRaises(AppError):validate_options({'typo':1})
    def test_bad_enum_rejected(self):
        with self.assertRaises(AppError):validate_options({'strategy':'magic'})
    def test_bool_str_rejected(self):
        with self.assertRaises(AppError):validate_options({'conservative_dependencies':'true'})
    def test_probe_budget_rejected(self):
        with self.assertRaises(AppError):validate_options({'probe_fraction':.9})
    def test_allowlist_blocks_model(self):
        r=self.runrec()
        with self.assertRaises(AppError):self.s.set_options(r['id'],{'profile_allowlist':['different']})
    def test_roundtrip(self):
        r=self.runrec({'strategy':'fixed','branch_width':3});self.assertEqual(self.s.options(r['id'])['branch_width'],3)

class Evidence(Base):
    def test_bundle_requires_conditions(self):
        with self.assertRaises(AppError):self.s.add_bundle(self.pid,'x',[{'source_id':self.src['id']}],'','unknown')
    def test_bundle_reads_complete_group(self):
        b=self.bundle();v=self.s.bundle_content(self.pid,b);self.assertIn('没有进行Windows',v['excerpts'][0]['text']);self.assertEqual(v['limitations'],'无Windows验证')
    def test_bundle_expired_after_update(self):
        b=self.bundle();self.s.add_source(self.pid,'new','new','source:A');self.assertEqual(self.s.object(self.pid,b['id'])['status'],'stale')
    def test_cycle_rejected(self):
        a=self.s.put_object(self.pid,'test',{});b=self.s.put_object(self.pid,'test',{});self.s.link(self.pid,a['id'],b['id'])
        with self.assertRaises(AppError):self.s.link(self.pid,b['id'],a['id'])
    def test_transitive_invalidation(self):
        b=self.bundle();a=self.s.put_object(self.pid,'test',{});self.s.link(self.pid,a['id'],b['id']);self.s.add_source(self.pid,'new','changed','source:A');self.assertEqual(self.s.object(self.pid,a['id'])['status'],'stale')
    def test_support_is_not_dependency(self):
        a=self.s.put_object(self.pid,'test',{});self.s.link(self.pid,a['id'],self.src['id'],'supports');self.s.add_source(self.pid,'new','changed','source:A');self.assertNotEqual(self.s.object(self.pid,a['id'])['status'],'stale')
    def test_cross_project_edge_rejected(self):
        p=self.s.create_project('other');a=self.s.put_object(p['id'],'test',{})
        with self.assertRaises(AppError):self.s.link(self.pid,a['id'],self.src['id'])
    def test_unknown_scope_is_explicit_and_cannot_accept(self):
        r=self.runrec();self.read(r);c=self.s.create_claim(r['id'],'Windows验证完成','reported','','',[f"[{self.src['id']}:L1-L3]"],'claim-x')
        self.assertTrue(c['scope'].startswith('未知：'))
        with self.assertRaises(AppError):self.s.decide_claim(self.pid,c['id'],True)
    def test_observed_uncited_invalidation(self):
        r=self.runrec();b=self.s.add_source(self.pid,'B','背景条件','source:B');self.read(r,b);self.report(r);self.s.accept_report(r['id']);self.s.add_source(self.pid,'B','背景改变','source:B');self.assertEqual(self.s.run(r['id'])['status'],'stale')
    def test_source_change_requires_reread(self):
        r=self.runrec();self.read(r);self.s.add_source(self.pid,'A new','NEW','source:A')
        with self.assertRaises(AppError):self.s.submit_report(r['id'],'x','无引用报告',1)
    def test_reread_successor_unblocks(self):
        r=self.runrec();self.read(r);new=self.s.add_source(self.pid,'A new','NEW','source:A');self.read(r,new);self.s.submit_report(r['id'],'x','无引用报告',1);self.assertIn(new['id'],self.s.run(r['id'])['report_dependencies'])
    def test_unknown_external_dependency_can_be_tracked(self):
        r=self.runrec();self.s.read_resource(r['id'],'Fexternal','v1',{'label':'user recorded environment'});self.report(r);self.s.read_resource(r['id'],'Fexternal','v2');self.assertEqual(self.s.run(r['id'])['status'],'stale')
    def test_object_revision_change_blocks_submit(self):
        r=self.runrec();a=self.s.put_object(self.pid,'rule',{'a':1},status='current');self.s.observe_object(r['id'],a['id']);self.s.put_object(self.pid,'rule',{'a':2},status='current',oid=a['id'])
        with self.assertRaises(AppError):self.report(r)
    def test_causal_chain_and_outbox_once(self):
        r=self.runrec();self.s.subscribe(r['id']);self.s.event(r['id'],'x',{});self.s.event(r['id'],'y',{});self.s.add_source(self.pid,'new','new','source:A')
        self.assertTrue(self.s.drain_outbox(self.pid));self.assertEqual(self.s.drain_outbox(self.pid),[])
        with self.s.connect() as c:rows=c.execute('SELECT * FROM causal_events ORDER BY logical_clock').fetchall()
        self.assertGreater(len(rows),1);self.assertIn(rows[-2]['event_id'],json.loads(rows[-1]['parents']))
    def test_snapshot_ignores_clock_not_source(self):
        r=self.runrec();snap=self.s.knowledge_snapshot(self.pid);self.s.event(r['id'],'note',{});self.assertTrue(self.s.snapshot_matches(self.pid,snap));self.s.add_source(self.pid,'B','new','new:B');self.assertFalse(self.s.snapshot_matches(self.pid,snap))

class Context(Base):
    def build(self,r,p=None):return ContextBuilder(self.s).build(r,p or self.w.config.profile('demo'),SPECS)
    def test_evidence_before_100_cards_regression(self):
        for i in range(100):self.s.add_source(self.pid,'长标题'+str(i)+'z'*260,'irrelevant','noise:'+str(i))
        r=self.runrec();out=self.build(r);serialized=dumps(out);self.assertIn('没有进行Windows验证',serialized)
    def test_mandatory_bundle_all_members(self):
        b=self.bundle();r=self.runrec();out=self.build(r);self.assertIn(b['id'],dumps(out));self.assertIn('没有进行Windows',dumps(out))
    def test_mandatory_over_budget_fails_not_truncates(self):
        big=self.s.add_source(self.pid,'BIG','A'*25000,'large');self.s.add_bundle(self.pid,'must',[{'source_id':big['id']}],'conditions','limitations','',True);r=self.runrec()
        with self.assertRaises(AppError):self.build(r)
    def test_conditions_across_50_rebuilds(self):
        self.bundle();r=self.runrec()
        # smaller-budget fixture is calibrated to the registered tool surface (SPECS grew
        # with ctfy_action/run_python); it must stay below demo's 16000 but above the
        # mandatory-bundle build size, which is ~13300 proxy tokens.
        profiles=[self.w.config.profile('demo'),{**self.w.config.profile('demo'),'id':'smaller','input_budget':13400}]
        for i in range(50):
            out=self.build(self.s.run(r['id']),profiles[i%2]);self.assertIn('没有进行Windows',dumps(out))
        self.assertEqual(len(self.s.objects(self.pid,'handoff')),50)
    def test_proposed_claim_not_reinjected_as_fact(self):
        r=self.runrec();self.read(r);self.s.create_claim(r['id'],'ZZUNVERIFIEDSECRET','reported','Linux','none',[f"[{self.src['id']}:L1-L3]"],'op')
        self.assertNotIn('ZZUNVERIFIEDSECRET',dumps(self.build(r)))
    def test_handoff_contract_hash(self):
        r=self.runrec();self.build(r);h=self.s.objects(self.pid,'handoff')[-1];self.assertIn('contract_hash',h['body'])

class AcceptanceTests(Base):
    def suite(self,**extra):return self.w.workspace.acceptance.install(self.pid,{'title':'保护条件','checks':[{'kind':'contains','value':'Linux'}],**extra})
    def test_empty_suite_rejected(self):
        with self.assertRaises(AppError):validate_suite({'title':'empty','checks':[]})
    def test_text_suite_pass_and_required_gate(self):
        suite=self.suite();r=self.runrec({'require_acceptance_suite':True});self.report(r)
        with self.assertRaises(AppError):self.s.accept_report(r['id'])
        result=self.w.workspace.acceptance.evaluate_text(r['id']);self.assertTrue(result['passed']);self.s.accept_report(r['id'])
    def test_changed_protected_file_detected(self):
        suite=self.suite();path=self.root/'acceptance'/self.pid/suite['body']['filename'];path.write_text('{}')
        with self.assertRaises(AppError):self.w.workspace.acceptance.load(self.pid,suite['id'])
    def test_fail_suite_does_not_pass(self):
        self.suite(checks=[{'kind':'contains','value':'NOT_PRESENT'}]);r=self.runrec({'require_acceptance_suite':True});self.report(r);self.assertFalse(self.w.workspace.acceptance.evaluate_text(r['id'])['passed'])
        with self.assertRaises(AppError):self.s.accept_report(r['id'])
    def test_blocker_blocks_accept_until_user_resolution(self):
        r=self.runrec();self.report(r);f=self.s.record_finding(r['id'],'contradiction','blocker','line1','reread')
        with self.assertRaises(AppError):self.s.accept_report(r['id'])
        self.s.resolve_finding(self.pid,f['id'],'用户保留限制，接受特定范围');self.s.accept_report(r['id'])
    def test_no_docker_no_host_execution(self):
        suite=self.suite(python_tests={'test_one.py':'raise RuntimeError("never on host")'});r=self.runrec();self.report(r);a=self.w.workspace.acceptance.request_docker(r['id'],suite['id'],'op-test')
        with patch('aovs.verification.shutil.which',return_value=None):
            with self.assertRaises(AppError):self.w.workspace.acceptance.docker(self.pid,r['id'],a['payload'])
    def test_model_cannot_install_suite(self):
        r=self.runrec()
        with self.assertRaises(AppError):self.w.engine.tools.execute(r['id'],'research_action',{'action':'install_suite','payload_json':'{}'},'x',1)
    def test_review_cannot_write(self):
        r=self.runrec();self.s.update_run(r['id'],status='reviewing')
        with self.assertRaises(AppError):self.w.engine.reviewer._tool(r['id'],'write_file',{'path':'x','content':'y'},'no')

MODEL={'initial':{'phase':0,'tested':False},'goal':{'phase':1,'tested':True},'actions':[
 {'name':'edit','preconditions':{'phase':0},'effects':{'phase':1},'cost':1},
 {'name':'test','preconditions':{'phase':1},'effects':{'tested':True},'cost':2}], 'scope':'synthetic finite task','limitations':'not real environment'}
class WorldTests(unittest.TestCase):
    def test_bfs(self):self.assertEqual(plan(MODEL)['plan'],['edit','test'])
    def test_mcts(self):self.assertTrue(plan(MODEL,'mcts',200,8)['found'])
    def test_precondition_reject(self):self.assertIsNone(transition(MODEL['initial'],MODEL['actions'][1]))
    def test_limit_respected(self):self.assertFalse(plan(MODEL,max_nodes=1)['found'])
    def test_prediction_error(self):self.assertIn('phase',compare_prediction({'phase':1},{'phase':0})['mismatches'])
    def test_incomplete_observation(self):self.assertEqual(compare_prediction({'a':1},{})['missing_observations'],['a'])
    def test_nonfinite_rejected(self):
        m=copy.deepcopy(MODEL);m['actions'][0]['cost']=float('nan')
        with self.assertRaises(AppError):validate_model(m)
    def test_unknown_state_rejected(self):
        m=copy.deepcopy(MODEL);m['actions'][0]['effects']={'undeclared':0}
        with self.assertRaises(AppError):validate_model(m)

class Experiments(unittest.TestCase):
    def test_exact_grader(self):self.assertFalse(preservation_score('good bad',{'required':['good'],'forbidden':['bad']})['passed'])
    def test_counter_metric(self):self.assertEqual(preservation_score('a',{'required':['a'],'counterevidence':['b']})['counterevidence_preservation'],0)
    def test_paired_bootstrap(self):self.assertEqual(paired_bootstrap({'a':0,'b':0},{'a':1,'b':1})['ci95'],[1,1])
    def test_unpaired_rejected(self):
        with self.assertRaises(AppError):paired_bootstrap({'a':0},{'b':1})
    def test_family_leakage_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'s.json';p.write_text(dumps({'cases':[{'id':str(i),'family':'same','split':s,'goal':'g','sources':[]} for i,s in enumerate(['train','test'])]}))
            with self.assertRaises(AppError):load_suite(p)

class Policies(Base):
    def test_policy_candidates(self):
        reg=PolicyRegistry(self.s);p=reg.propose(self.pid,'baseline',{});self.assertEqual(len(reg.generate(self.pid,p['id'])),4)
    def test_no_unvalidated_publish(self):
        reg=PolicyRegistry(self.s);p=reg.propose(self.pid,'baseline',{})
        with self.assertRaises(AppError):reg.publish(self.pid,p['id'])
    def test_mismatched_evaluation_rejected(self):
        reg=PolicyRegistry(self.s);p=reg.propose(self.pid,'baseline',{})
        with self.assertRaises(AppError):reg.register_evaluation(self.pid,p['id'],{'status':'completed','split':'calibration','policy_options_sha256':'incorrect'})
    def test_test_split_cannot_select_policy(self):
        reg=PolicyRegistry(self.s);p=reg.propose(self.pid,'baseline',{});reg.register_evaluation(self.pid,p['id'],{'status':'completed','split':'test','live':True,'policy_options_sha256':digest(dumps(p['body']['options']))})
        with self.assertRaises(AppError):reg.publish(self.pid,p['id'])
    def test_fixture_publish_explicit(self):
        reg=PolicyRegistry(self.s);p=reg.propose(self.pid,'baseline',{});reg.register_evaluation(self.pid,p['id'],{'status':'completed','split':'calibration','live':False,'policy_options_sha256':digest(dumps(p['body']['options']))})
        with self.assertRaises(AppError):reg.publish(self.pid,p['id'])
        self.assertEqual(reg.publish(self.pid,p['id'],True)['status'],'active')

class SearchAndScheduler(Base):
    def test_fixture_branches_no_workspace_write(self):
        r=self.w.engine.create(self.pid,'研究KEYTERM',['demo'],'demo',max_calls=16,max_budget=800000,options={'search_mode':'best_of','branch_tool_turns':0})
        r=self.w.engine.wait(r['id']);self.assertEqual(r['status'],'needs_review',r['error']);self.assertGreaterEqual(len(self.s.objects(self.pid,'candidate')),2);self.assertEqual(self.w.workspace.files(self.pid),[])
    def test_paired_probe_actual_two_arms(self):
        r=self.w.engine.create(self.pid,'研究KEYTERM',['demo'],'',max_calls=20,max_budget=800000,options={'search_mode':'paired_probe','branch_tool_turns':0,'probe_fraction':.4})
        r=self.w.engine.wait(r['id']);self.assertEqual(r['status'],'needs_review',r['error']);self.assertEqual(len(self.s.objects(self.pid,'candidate')),2)
    def test_beam_depth(self):
        r=self.w.engine.create(self.pid,'研究KEYTERM',['demo'],'',max_calls=30,max_budget=1500000,options={'search_mode':'beam','beam_depth':2,'branch_tool_turns':0})
        r=self.w.engine.wait(r['id']);self.assertEqual(r['status'],'needs_review',r['error']);self.assertTrue(any(c['body'].get('depth')==1 for c in self.s.objects(self.pid,'candidate')))
    def test_search_uses_shared_call_limit(self):
        r=self.w.engine.create(self.pid,'研究KEYTERM',['demo'],'',max_calls=4,max_budget=500000,options={'search_mode':'best_of','branch_tool_turns':0})
        r=self.w.engine.wait(r['id']);self.assertLessEqual(r['calls'],4)
    def test_uncalibrated_is_labelled(self):
        r=self.runrec();d=self.w.engine.scheduler.choose(r);self.assertIn('uncalibrated',dumps(d))
    def test_operational_proxy_cannot_calibrate(self):
        r=self.runrec();p=self.w.config.profile('demo')
        for _ in range(8):self.s.add_sample(self.pid,'demo',profile_fingerprint(p),'information','retrieve',1,1,1)
        d=self.w.engine.scheduler.choose(r);self.assertIn('uncalibrated',dumps(d))
