"""Observable bottleneck routing with cost/freshness-aware calibrated choices.

Calibration is scoped to an exact model-profile fingerprint. Operational rewards
are stored but excluded from quality-based selection. With no held-out/user
verification, transparent conservative heuristics are used.
"""
from __future__ import annotations
import json
import math
import random
from datetime import datetime,timedelta,timezone
from .util import dumps,digest,now
from .context import profile_fingerprint

ACTIONS={'retrieve','generate','verify','recover','explore','reframe','stop'}

class Scheduler:
    def __init__(self,store,config):self.store,self.config=store,config

    def diagnose(self,run):
        rid=run['id'];options=self.store.options(rid)
        with self.store.connect() as c:
            count=c.execute('SELECT COUNT(*) FROM observations WHERE run_id=?',(rid,)).fetchone()[0]
            rows=c.execute("SELECT kind,data FROM events WHERE run_id=? AND kind IN ('tool_result','incomplete_output','error','subscription_delivery') ORDER BY id DESC LIMIT ?",(rid,options['stagnation_steps'])).fetchall()
        results=[json.loads(r['data']) for r in rows]
        tool_errors=sum(bool(d.get('result',{}).get('error')) for d in results)
        updates=any(r['kind']=='subscription_delivery' for r in rows)
        repeated=len(results)>=options['stagnation_steps'] and len({digest(dumps(d.get('result',d))) for d in results})<=1
        stale=any(x['status']=='stale' for x in self.store.objects(run['project_id'],'claim'))
        if tool_errors>=2:return 'execution',{'tool_errors':tool_errors},'recover'
        if updates or stale:return 'freshness',{'changed_evidence':True},'verify'
        if not count:return 'information',{'observed_spans':0},'retrieve'
        if repeated:return 'generation',{'repeated_results':len(results)},'explore'
        hypotheses=[h for h in self.store.objects(run['project_id'],'hypothesis',True) if h['body'].get('epistemic_state')=='challenged']
        if hypotheses:return 'representation',{'challenged_hypotheses':len(hypotheses)},'reframe'
        candidates=[x for x in self.store.objects(run['project_id'],'candidate',True) if x['run_id']==rid]
        if candidates and not any(c['status']=='selected' for c in candidates):return 'selection',{'candidates':len(candidates)},'verify'
        return 'progress',{'observed_spans':count},'generate'

    def choose(self,run):
        options=self.store.options(run['id']);bottleneck,signals,action=self.diagnose(run)
        mission=self.store.missions.for_run(run['id']) if hasattr(self.store,'missions') else None
        quality_first=bool(mission and mission['policy'].get('resource_mode')=='research_unlimited')
        profiles=[self.config.profile(i) for i in run['profile_ids']]
        allow=options['profile_allowlist']
        if allow:profiles=[p for p in profiles if p['id'] in allow]
        if not profiles:raise ValueError('没有被授权的模型配置')
        if options['require_capability_test']:
            tested=[]
            for p in profiles:
                entries=[x for x in self.store.objects(run['project_id'],'capability') if x['body'].get('fingerprint')==profile_fingerprint(p) and x['body'].get('tool_roundtrip_passed')]
                if entries:tested.append(p)
            if not tested:raise ValueError('尚无通过工具往返兼容测试的配置；先测试或明确关闭严格模式')
            profiles=tested
        baseline=profiles[(run['step']//run['rotate_every'])%len(profiles)]
        selected=baseline;mode='uncalibrated_safe_baseline';scores=[]
        with self.store.connect() as c:
            cutoff=(datetime.now(timezone.utc)-timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
            changed=c.execute("SELECT COUNT(*) FROM outbox WHERE project_id=? AND topic='evidence_changed' AND created>=?",(run['project_id'],cutoff)).fetchone()[0]
        hazard=changed/3600.0
        if options['strategy']=='random':
            rng=random.Random(options['random_seed']+run['step']);selected=rng.choice(profiles);action=rng.choice(['retrieve','generate','verify','reframe']);mode='random_control'
        elif options['strategy']=='fixed':action='generate';mode='fixed_baseline'
        else:
            with self.store.connect() as c:
                for p in profiles:
                    samples=c.execute("SELECT reward,cost,latency FROM scheduler_samples WHERE project_id=? AND profile_id=? AND fingerprint=? AND bottleneck=? AND action=? AND origin IN ('heldout_grader','user_verified')",
                                      (run['project_id'],p['id'],profile_fingerprint(p),bottleneck,action)).fetchall()
                    if len(samples)<options['min_calibration_samples']:continue
                    n=len(samples);mean=sum(s['reward'] for s in samples)/n
                    variance=sum((s['reward']-mean)**2 for s in samples)/max(1,n-1)
                    lower=max(0,mean-1.96*math.sqrt(variance/n+1/(4*n*n)))
                    cost=sum(s['cost'] for s in samples)/n;latency=sum(s['latency'] for s in samples)/n
                    score=lower*math.exp(-hazard*latency)/(1 if quality_first else 1+cost/1000+latency/60)
                    scores.append({'profile_id':p['id'],'n':n,'mean_reward':mean,'lower_estimate':lower,'cost':cost,'latency':latency,'score':score})
            # Never compare one calibrated profile against imaginary performance for another.
            if len(scores)==len(profiles):
                winner=max(scores,key=lambda x:(x['score'],x['profile_id']))
                selected=next(p for p in profiles if p['id']==winner['profile_id']);mode='calibrated_quality_first' if quality_first else 'calibrated_lower_reward_per_cost'
        requests=[o for o in self.store.objects(run['project_id'],'search_request',True)
                  if o['run_id']==run['id'] and o['status'] in {'pending','processing'}]
        processing=[o for o in requests if o['status']=='processing']
        pending=[o for o in requests if o['status']=='pending']
        if processing:
            action='explore'
            signals['requested_search']=processing[0]['id']
            signals['search_recovery']=True
        elif pending:
            action='explore'
            signals['requested_search']=pending[0]['id']
        if options['search_mode'] in {'best_of','beam','paired_probe'} and run['step']==0:action='explore'
        if options['search_mode']=='off' and action=='explore':action='reframe'
        decision={'action':action,'bottleneck':bottleneck,'signals':signals,'profile_id':selected['id'],
            'mode':mode,'scores':scores,'estimated_change_rate_per_second':hazard,'remaining_calls':run['max_calls']-run['calls'],
            'note':'收益来自已记录的独立/人工验证样本；未校准时明确回退，不声称最优'}
        self.store.event(run['id'],'scheduling_decision',decision)
        self.store.put_object(run['project_id'],'decision',decision,run['id'],'recorded')
        return selected,decision

    def feedback(self,run,decision,before,cost,latency):
        with self.store.connect() as c:
            after=c.execute('SELECT COUNT(*) FROM observations WHERE run_id=?',(run['id'],)).fetchone()[0]
        reward=1.0 if after>before else 0.0
        p=self.config.profile(decision['profile_id'])
        self.store.add_sample(run['project_id'],p['id'],profile_fingerprint(p),decision['bottleneck'],decision['action'],reward,cost,latency,'operational_proxy')
