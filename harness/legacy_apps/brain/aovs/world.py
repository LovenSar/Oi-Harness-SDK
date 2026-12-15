"""Bounded executable state models and counterfactual planning.

This is a finite-state, JSON-only model supplied by the user/model, not a learned
universal world simulator. Predictions never become observations automatically.
No eval(), arbitrary Python, filesystem or network actions are permitted.
"""
from __future__ import annotations
import copy
import math
import random
from collections import deque
from .util import AppError,dumps,digest,require_text,integer


def validate_model(model):
    if not isinstance(model,dict) or set(model)-{'initial','goal','actions','scope','limitations'}:raise AppError('状态模型字段无效')
    if not isinstance(model.get('initial'),dict) or not isinstance(model.get('goal'),dict):raise AppError('initial/goal 必须为对象')
    if not model['initial'] or not model['goal'] or len(model['initial'])>64 or not set(model['goal'])<=set(model['initial']):raise AppError('状态变量或目标无效')
    for k,v in {**model['initial'],**model['goal']}.items():
        require_text(k,'状态变量',80)
        if not isinstance(v,(str,int,float,bool,type(None))) or isinstance(v,float) and not math.isfinite(v):raise AppError('只支持有限标量状态')
    if not isinstance(model.get('actions'),list) or len(model['actions'])>32:raise AppError('最多32项动作')
    names=set()
    for a in model['actions']:
        if not isinstance(a,dict) or set(a)-{'name','preconditions','effects','cost'}:raise AppError('动作字段无效')
        require_text(a.get('name'),'动作名称',80)
        if a['name'] in names:raise AppError('动作名称重复')
        names.add(a['name'])
        for key in ('preconditions','effects'):
            if not isinstance(a.get(key),dict) or not set(a[key])<=set(model['initial']):raise AppError('动作引用未知状态')
            for v in a[key].values():
                if not isinstance(v,(str,int,float,bool,type(None))) or isinstance(v,float) and not math.isfinite(v):raise AppError('动作只能设置标量值')
        cost=a.get('cost',1.0)
        if isinstance(cost,bool) or not isinstance(cost,(int,float)) or not math.isfinite(cost) or cost<0:raise AppError('cost 必须为非负有限数')
    require_text(model.get('scope'),'模型适用范围',4000)
    require_text(model.get('limitations'),'模型限制',4000)
    if len(dumps(model))>64000:raise AppError('状态模型过大')
    return copy.deepcopy(model)


def transition(state,action):
    if any(state.get(k)!=v for k,v in action['preconditions'].items()):return None
    return {**state,**action['effects']}


def goal_score(state,goal):
    return sum(state.get(k)==v for k,v in goal.items())/max(1,len(goal))


def plan(model,algorithm='bfs',max_nodes=512,max_depth=12,seed=31):
    model=validate_model(model);integer(max_nodes,'max_nodes',1,5000);integer(max_depth,'max_depth',1,30)
    if algorithm not in {'bfs','mcts'}:raise AppError('算法仅支持 bfs/mcts')
    initial=model['initial'];goal=model['goal'];actions=model['actions']
    if algorithm=='bfs':
        q=deque([(initial,[],0.0)]);seen={dumps(initial)};n=0;best=(initial,[],0.0)
        while q and n<max_nodes:
            state,path,cost=q.popleft();n+=1
            if goal_score(state,goal)>goal_score(best[0],goal):best=(state,path,cost)
            if goal_score(state,goal)==1:return {'found':True,'plan':path,'predicted_state':state,'cost':cost,'nodes':n,'kind':'simulation_only'}
            if len(path)>=max_depth:continue
            for a in actions:
                nxt=transition(state,a)
                if nxt is not None and dumps(nxt) not in seen:
                    seen.add(dumps(nxt));q.append((nxt,path+[a['name']],cost+a.get('cost',1)))
        return {'found':False,'plan':best[1],'predicted_state':best[0],'cost':best[2],'nodes':n,'kind':'simulation_only'}
    # UCT over the explicit finite-state model; not MCTS over opaque model internals.
    rng=random.Random(seed)
    root={'state':initial,'path':[],'cost':0.,'visits':0,'value':0.,'children':[],'untried':list(actions),'parent':None}
    best=root
    for iteration in range(max_nodes):
        node=root
        while not node['untried'] and node['children'] and len(node['path'])<max_depth:
            node=max(node['children'],key=lambda c:c['value']/max(1,c['visits'])+1.4*math.sqrt(math.log(max(2,node['visits']))/max(1,c['visits'])))
        while node['untried'] and len(node['path'])<max_depth:
            action=node['untried'].pop(rng.randrange(len(node['untried'])));nxt=transition(node['state'],action)
            if nxt is None:continue
            child={'state':nxt,'path':node['path']+[action['name']],'cost':node['cost']+action.get('cost',1),
                   'visits':0,'value':0.,'children':[],'untried':list(actions),'parent':node}
            node['children'].append(child);node=child;break
        state=copy.deepcopy(node['state']);path=list(node['path']);cost=node['cost']
        while len(path)<max_depth and goal_score(state,goal)<1:
            valid=[a for a in actions if transition(state,a) is not None]
            if not valid:break
            action=rng.choice(valid);state=transition(state,action);path.append(action['name']);cost+=action.get('cost',1)
        reward=goal_score(state,goal)-.001*cost
        if goal_score(state,goal)>goal_score(best['state'],goal):best={'state':state,'path':path,'cost':cost}
        while node is not None:
            node['visits']+=1;node['value']+=reward;node=node['parent']
        if goal_score(best['state'],goal)==1:break
    return {'found':goal_score(best['state'],goal)==1,'plan':best['path'],'predicted_state':best['state'],'cost':best['cost'],
            'nodes':iteration+1,'kind':'simulation_only'}


def compare_prediction(predicted,observed):
    if not isinstance(observed,dict):raise AppError('实际观测应为对象')
    shared=set(predicted)&set(observed)
    return {'compared':len(shared),'matches':sum(predicted[k]==observed[k] for k in shared),
            'mismatches':{k:{'predicted':predicted[k],'observed':observed[k]} for k in shared if predicted[k]!=observed[k]},
            'missing_observations':sorted(set(predicted)-set(observed)),
            'note':'观测真实性需要来源；一致不证明世界模型完备'}
