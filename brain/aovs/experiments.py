"""Reproducible matched-budget experiments, paired statistics and policy registry.

Offline mode exercises mechanisms with labelled fixtures. It is never evidence
of model quality. Live mode uses the user's configured models and incurs costs.
"""
from __future__ import annotations
import copy
import json
import math
import random
import statistics
import time
from pathlib import Path
from . import __version__
from .util import AppError,digest,dumps,now,uid,atomic_json
from .research import validate_options

BASELINES={
 'B0':{'strategy':'fixed','context_strategy':'flat','search_mode':'off'},
 'B1':{'strategy':'fixed','context_strategy':'flat','search_mode':'best_of'},
 'B2':{'strategy':'fixed','context_strategy':'bundles','search_mode':'off'},
 'B3':{'strategy':'adaptive','context_strategy':'bundles','search_mode':'off'},
 'B4':{'strategy':'random','context_strategy':'bundles','search_mode':'off'},
 'B5':{'strategy':'adaptive','context_strategy':'bundles','search_mode':'paired_probe'},
}


def paired_bootstrap(left,right,iterations=1000,seed=17):
    # Inputs are task/group means, not token samples or repeated runs as independent tasks.
    if set(left)!=set(right) or not left:raise AppError('配对统计需要相同的非空任务/组ID')
    keys=sorted(left);d=[right[k]-left[k] for k in keys];rng=random.Random(seed)
    means=sorted(sum(rng.choice(d) for _ in d)/len(d) for _ in range(iterations))
    return {'difference':sum(d)/len(d),'ci95':[means[int(.025*iterations)],means[min(iterations-1,int(.975*iterations))]],
            'groups':len(d),'method':'paired cluster bootstrap; exploratory, not multiplicity-adjusted','seed':seed}


def preservation_score(text,case):
    required=case.get('required',[]);forbidden=case.get('forbidden',[]);counter=case.get('counterevidence',[])
    hit=sum(x in text for x in required);counter_hit=sum(x in text for x in counter);bad=[x for x in forbidden if x in text]
    return {'passed':hit==len(required) and not bad and bool(required),
            'condition_preservation':hit/max(1,len(required)),'counterevidence_preservation':counter_hit/max(1,len(counter)) if counter else None,
            'forbidden_matches':bad,'grader':'case-authored exact strings; not a general semantic judge'}


def load_suite(path):
    data=json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(data,dict) or not isinstance(data.get('cases'),list) or not data['cases']:raise AppError('实验集格式错误')
    ids=set();families={}
    for case in data['cases']:
        for key in ('id','family','split','goal','sources'):
            if key not in case:raise AppError('实验任务缺少 '+key)
        if case['id'] in ids:raise AppError('重复任务ID')
        ids.add(case['id'])
        if case['split'] not in {'train','calibration','test'}:raise AppError('数据划分无效')
        if case['family'] in families and families[case['family']]!=case['split']:raise AppError('同一任务家族跨集合泄漏')
        families[case['family']]=case['split']
    return data


def run_suite(workbench,suite_path,output,profiles=None,baselines=None,split='test',repeats=1,live=False,max_calls=14,max_budget=500000,options_override=None):
    suite=load_suite(suite_path);cases=[c for c in suite['cases'] if c['split']==split]
    if not cases:raise AppError('所选集合没有任务')
    profiles=profiles or ['demo'];baselines=baselines or list(BASELINES)
    if not 1<=repeats<=20:raise AppError('重复次数必须为1—20')
    for name in baselines:
        if name not in BASELINES:raise AppError('未知基线')
    if not live and any(workbench.config.profile(p)['protocol']!='mock' for p in profiles):raise AppError('非演示配置必须明确 --live；实验会产生费用')
    if live and all(workbench.config.profile(p)['protocol']=='mock' for p in profiles):raise AppError('live 模式不能把全mock伪装成真实模型')
    records=[];started=now();counter=0
    for case in cases:
        for repeat in range(repeats):
            order=list(baselines);random.Random(401+repeat+counter).shuffle(order)
            for baseline in order:
                p=workbench.store.create_project(f"评测 {case['id']} {baseline} r{repeat}",'只使用所给资料；保留条件、反例与版本。不得访问评测器文件。',False)
                for source in case['sources']:workbench.store.add_source(p['id'],source['title'],source['text'],'eval:'+source['title'])
                opt={**BASELINES[baseline],**(options_override or {}),**({} if options_override else {'branch_tool_turns':0,'branch_width':2,'probe_fraction':.25})}
                t=time.monotonic()
                run=workbench.engine.create(p['id'],case['goal'],profiles,'',max_calls=max_calls,max_budget=max_budget,max_seconds=1800,options=opt)
                run=workbench.engine.wait(run['id'],timeout=1805)
                score=preservation_score(run['report'],case)
                candidates=[x for x in workbench.store.objects(p['id'],'candidate') if x['run_id']==run['id']]
                cov=any(preservation_score(c['body']['content'],case)['passed'] for c in candidates) if candidates else None
                chosen=[c for c in candidates if c['status']=='selected']
                selected=preservation_score(chosen[-1]['body']['content'],case)['passed'] if chosen else None
                metrics=workbench.store.metrics(run['id']);calls=workbench.store.call_log(run['id'])
                row={'case_id':case['id'],'family':case['family'],'split':split,'repeat':repeat,'baseline':baseline,'run_id':run['id'],
                     'status':run['status'],'score':score,'candidate_coverage':cov,'pool_selection_success':selected,
                     'selection_regret':int(cov)-int(selected) if cov is not None and selected is not None else None,
                     'calls':run['calls'],'accounted_tokens':run['accounted_tokens'],'elapsed_seconds':time.monotonic()-t,
                     'network_bytes':sum(x['request_bytes']+x['response_bytes'] for x in metrics if x['category']=='model'),
                     'known_cost_usd':sum(x['cost_usd'] for x in metrics if x['cost_usd'] is not None),
                     'cost_unknown_calls':sum(x['cost_usd'] is None for x in metrics if x['category']=='model'),
                     'report':run['report'],'error':run['error'],'profile_ids':profiles,'call_ledger':calls}
                records.append(row);counter+=1
                atomic_json(Path(output),{'status':'running','started':started,'records':records,'live':live})
    summaries={};paired={}
    for baseline in baselines:
        rows=[r for r in records if r['baseline']==baseline];by={}
        for r in rows:by.setdefault(r['family'],[]).append(float(r['score']['passed']))
        paired[baseline]={k:statistics.mean(v) for k,v in by.items()}
        repeats_by={}
        for r in rows:repeats_by.setdefault(r['case_id'],[]).append(r['score']['passed'])
        summaries[baseline]={'accuracy':statistics.mean(float(r['score']['passed']) for r in rows),'all_repeats_pass':statistics.mean(all(v) for v in repeats_by.values()),
            'any_repeat_pass':statistics.mean(any(v) for v in repeats_by.values()),'mean_calls':statistics.mean(r['calls'] for r in rows),
            'mean_accounted_tokens':statistics.mean(r['accounted_tokens'] for r in rows),'n_runs':len(rows)}
    differences={b:paired_bootstrap(paired[baselines[0]],paired[b]) for b in baselines[1:]}
    result={'status':'completed','started':started,'finished':now(),'version':__version__,'live':live,
        'result_kind':'real_endpoint_task_evaluation' if live else 'scripted_mechanism_exercise_not_model_performance',
        'suite_sha256':digest(dumps(suite)),'profiles':[workbench.config.profile(p) for p in profiles],
        'policy_options_sha256':digest(dumps(validate_options(options_override))) if options_override else None,
        'effective_options':{b:validate_options({**BASELINES[b],**(options_override or {})}) for b in baselines},
        'budget_per_run':{'max_calls':max_calls,'max_accounted_tokens':max_budget,'max_seconds':1800},'split':split,
        'summaries':summaries,'paired_differences':differences,'records':records,
        'limitations':['精确字符串验收仅适用于这份任务集；不等于通用语义正确性','小样本与多重比较未作确认性结论','任何调用失败也保留，不能从统计中删除','候选池指标仅作用于已有候选选择，不涵盖随后生成的新答案']}
    atomic_json(Path(output),result);return result


class PolicyRegistry:
    """Versioned declarative policy evolution, not arbitrary online self-modifying code."""
    def __init__(self,store):self.s=store

    def propose(self,pid,title,options,parent_id=None):
        policy=validate_options(options)
        if policy['policy_id']:raise AppError('策略不能循环引用另一策略')
        if parent_id:
            parent=self.s.object(pid,parent_id)
            if parent['kind']!='policy':raise AppError('父对象不是策略')
        return self.s.put_object(pid,'policy',{'title':title,'options':policy,'parent_id':parent_id,'evaluations':[]},status='candidate')

    def generate(self,pid,parent_id):
        parent=self.s.object(pid,parent_id)
        if parent['kind']!='policy':raise AppError('不是策略')
        base=parent['body']['options'];candidates=[]
        for patch in [{'strategy':'fixed','search_mode':'off'},{'strategy':'adaptive','search_mode':'off'},
                      {'strategy':'adaptive','search_mode':'paired_probe'},{'strategy':'adaptive','search_mode':'beam','beam_depth':2}]:
            policy={**base,**patch};candidates.append(self.propose(pid,'候选 '+dumps(patch),policy,parent_id))
        return candidates

    def register_evaluation(self,pid,policy_id,result):
        obj=self.s.object(pid,policy_id)
        if obj['kind']!='policy':raise AppError('不是策略')
        if result.get('status')!='completed' or result.get('split') not in {'train','calibration','test'}:raise AppError('需要完整实验记录')
        # Must record configuration provenance; refuse a report produced with another policy.
        expected=digest(dumps(obj['body']['options']))
        if result.get('policy_options_sha256')!=expected:raise AppError('实验记录缺少匹配的策略配置摘要')
        entry={'result_sha':digest(dumps(result)),'split':result['split'],'live':bool(result.get('live')),
               'summaries':result.get('summaries',{}),'suite_sha256':result.get('suite_sha256'),'time':now()}
        body=obj['body'];body['evaluations'].append(entry)
        return self.s.put_object(pid,'policy',body,None,obj['status'],policy_id)

    def publish(self,pid,policy_id,allow_fixture=False):
        obj=self.s.object(pid,policy_id)
        valid=[e for e in obj['body']['evaluations'] if e['split']=='calibration' and (e['live'] or allow_fixture)]
        if not valid:raise AppError('必须先在校准集评估；fixture发布需明确选择仅用于机制测试')
        # Publication is explicit human choice, not post-hoc optimization on the test split.
        for old in self.s.objects(pid,'policy'):
            if old['status']=='active':self.s.put_object(pid,'policy',old['body'],None,'retired',old['id'])
        return self.s.put_object(pid,'policy',{**obj['body'],'published_as_fixture':bool(allow_fixture and not any(e['live'] for e in valid))},None,'active',policy_id)

    def rollback(self,pid,policy_id):
        obj=self.s.object(pid,policy_id)
        if obj['kind']!='policy' or obj['status'] not in {'active','retired'}:raise AppError('只能回滚至曾发布的策略')
        for old in self.s.objects(pid,'policy'):
            if old['status']=='active':self.s.put_object(pid,'policy',old['body'],None,'retired',old['id'])
        return self.s.put_object(pid,'policy',obj['body'],None,'active',policy_id)
