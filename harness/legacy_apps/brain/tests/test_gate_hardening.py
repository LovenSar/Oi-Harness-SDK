from test_research import Base
from aovs.util import AppError
from aovs.lab_api import post_lab
from test_integration_v2 import MODEL

class GateHardening(Base):
    runtime_mode="legacy"
    def suite(self,value='Linux'):
        return self.w.workspace.acceptance.install(self.pid,{'title':'contract','checks':[{'kind':'contains','value':value}]})
    def test_subset_cannot_bypass_all_active_contracts(self):
        good=self.suite();bad=self.suite('NEVER');r=self.runrec({'require_acceptance_suite':True});self.report(r)
        self.w.workspace.acceptance.evaluate_text(r['id'],good['id'])
        with self.assertRaises(AppError):self.s.accept_report(r['id'])
    def test_two_separately_passed_contracts_satisfy_gate(self):
        a=self.suite();b=self.suite('Windows');r=self.runrec({'require_acceptance_suite':True});self.report(r)
        self.w.workspace.acceptance.evaluate_text(r['id'],a['id']);self.w.workspace.acceptance.evaluate_text(r['id'],b['id'])
        self.s.accept_report(r['id']);self.assertEqual(self.s.run(r['id'])['status'],'accepted')
    def test_latest_failed_check_overrides_old_success(self):
        a=self.suite();r=self.runrec({'require_acceptance_suite':True});self.report(r)
        result=self.w.workspace.acceptance.evaluate_text(r['id']);result['passed']=False;result['suite_outcomes'][a['id']]=False
        self.s.put_object(self.pid,'acceptance_result',result,r['id'],'failed')
        with self.assertRaises(AppError):self.s.accept_report(r['id'])
    def test_candidate_check_cannot_certify_report(self):
        a=self.suite();r=self.runrec({'require_acceptance_suite':True});self.report(r)
        result=self.w.workspace.acceptance.evaluate_text(r['id'],record=False);result['candidate_id']='fake-candidate'
        self.s.put_object(self.pid,'acceptance_result',result,r['id'],'passed')
        with self.assertRaises(AppError):self.s.accept_report(r['id'])
    def test_skill_cannot_reuse_candidate_check(self):
        self.suite();r=self.runrec();self.report(r);self.s.accept_report(r['id'])
        check=self.w.workspace.acceptance.evaluate_text(r['id'],record=False);check['candidate_id']='different-branch'
        self.s.put_object(self.pid,'acceptance_result',check,r['id'],'passed')
        skill=self.s.create_skill(self.pid,'safe','test','scope',[])
        with self.assertRaises(AppError):self.s.validate_skill(self.pid,skill['id'],r['id'])
    def test_skill_checks_invalidated_report_before_promotion(self):
        self.suite();skill=self.s.create_skill(self.pid,'s','p','c',[])
        for g in ('A','B'):
            r=self.s.create_run(self.pid,g,['demo']);self.s.set_options(r['id'],{});self.s.update_run(r['id'],status='running');self.report(r)
            self.w.workspace.acceptance.evaluate_text(r['id']);self.s.accept_report(r['id']);self.s.validate_skill(self.pid,skill['id'],r['id'])
        self.s.add_source(self.pid,'new','changed','source:A')
        with self.assertRaises(AppError):self.s.promote_skill(self.pid,skill['id'])
    def test_bad_options_do_not_leave_queued_task(self):
        before=len(self.s.runs(self.pid))
        with self.assertRaises(AppError):self.w.engine.create(self.pid,'x',['demo'],options={'search_mode':'typo'})
        self.assertEqual(len(self.s.runs(self.pid)),before)
    def test_bad_reviewer_permission_does_not_create_task(self):
        self.w.config.save_profile({**self.w.config.profile('demo'),'id':'other'});before=len(self.s.runs(self.pid))
        with self.assertRaises(AppError):self.w.engine.create(self.pid,'x',['demo'],'other',options={'profile_allowlist':['demo']})
        self.assertEqual(len(self.s.runs(self.pid)),before)
    def test_stale_prediction_cannot_compare_as_current(self):
        m=post_lab(self.w,self.pid,'world',{'model':MODEL});p=post_lab(self.w,self.pid,'simulate',{'model_id':m['id']});self.s.invalidate(self.pid,m['id'],'changed')
        with self.assertRaises(AppError):post_lab(self.w,self.pid,'compare_prediction',{'prediction_id':p['id'],'observed':{'phase':1},'source_id':self.src['id']})
    def test_new_contract_invalidates_gate_eligibility(self):
        self.suite();r=self.runrec({'require_acceptance_suite':True});self.report(r);self.w.workspace.acceptance.evaluate_text(r['id']);self.suite('new requirement')
        with self.assertRaises(AppError):self.s.accept_report(r['id'])
    def test_branch_discards_opaque_provider_history(self):
        import json
        from aovs.providers import Adapter
        seen=[]
        class Capture(Adapter):
            def complete(inner,profile,key,body,meta=None):
                if (meta or {}).get('branch'):seen.append(json.dumps(body))
                return super().complete(profile,key,body,meta)
        self.w.engine.adapter=Capture();r=self.runrec({'search_mode':'best_of','branch_tool_turns':0})
        profile=self.w.config.profile('demo');ins,h,_=self.w.engine.context.build(r,profile,[])
        h.append({'type':'reasoning','encrypted_content':'OTHER_PROVIDER_PRIVATE_SENTINEL'})
        self.w.engine.explorer.run(r['id'],profile,ins,h,'best_of')
        self.assertTrue(seen);self.assertTrue(all('OTHER_PROVIDER_PRIVATE_SENTINEL' not in x for x in seen))
