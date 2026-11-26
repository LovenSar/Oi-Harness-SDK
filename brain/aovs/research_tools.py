"""Small discoverable tool surface for research state. No model-granted authority."""
from __future__ import annotations
import json
from .util import AppError,dumps,require_text,digest
from .world import validate_model,plan,compare_prediction

HELP={
 'bundle':{'title':'text','refs':[{'source_id':'S...','start_line':1,'end_line':10}],'conditions':'text','limitations':'text','counterevidence':'text'},
 'hypothesis':{'statement':'text','prediction':'text','falsifier':'text','test_plan':'text'},
 'observe_hypothesis':{'hypothesis_id':'N...','observation':'text','outcome':'supports|contradicts|inconclusive','source_id':'S...'},
 'link':{'dependent':'object id','dependency':'object id','relation':'depends_on|supports|contradicts'},
 'graph':{'kind':'bundle|hypothesis|world_model|candidate|skill|resource'},
 'request_search':{'mode':'best_of|beam|paired_probe','reason':'text'},
 'world_model':{'model':{'initial':{'x':0},'goal':{'x':1},'actions':[{'name':'step','preconditions':{'x':0},'effects':{'x':1},'cost':1}],'scope':'text','limitations':'text'}},
 'revise_world':{'model_id':'N...','model':'与world_model相同的JSON模型','reason':'修订依据'},
 'simulate':{'model_id':'N...','algorithm':'bfs|mcts','max_nodes':200},
 'compare_prediction':{'prediction_id':'N...','observed':{'x':1},'source_id':'S...'},
 'skill':{'title':'text','procedure':'text','conditions':'text','dependency_ids':['S...']},
 'guidance':{'text':'临时任务建议，不进入永久技能库'},
 'request_acceptance':{'suite_id':'V...','candidate_id':'可省略'},
 'render_pdf_page':{'source_id':'S...','page':1},
}


def dispatch(tools,rid,action,payload,opid):
    s=tools.store;r=s.run(rid);pid=r['project_id']
    if action=='help':return {'actions':HELP,'note':'预测/假设不能伪装为真实观测；只能用户晋升技能、安装验收契约、改变权限'}
    if action not in HELP:raise AppError('未知研究动作；先调用help')
    if not isinstance(payload,dict):raise AppError('payload 必须为JSON对象')
    required=set(HELP[action]) - ({'counterevidence'} if action=='bundle' else {'candidate_id'} if action=='request_acceptance' else set())
    if set(payload)-set(HELP[action]) or required-set(payload):raise AppError('研究动作字段不匹配；请先读取help定义')
    if action=='bundle':return s.add_bundle(pid,payload['title'],payload['refs'],payload['conditions'],payload['limitations'],payload.get('counterevidence',''),False,rid)
    if action=='hypothesis':return s.add_hypothesis(rid,**payload)
    if action=='observe_hypothesis':return s.hypothesis_observation(pid,payload['hypothesis_id'],payload['observation'],payload['outcome'],payload['source_id'])
    if action=='link':return s.link(pid,**payload)
    if action=='graph':
        allowed={'bundle','hypothesis','world_model','candidate','skill','resource','prediction'}
        if payload['kind'] not in allowed:raise AppError('此工具不开放内部验收/策略/校准记录',403)
        records=s.objects(pid,payload['kind'],True)[-30:]
        return {'records':records,'note':'仅对象摘要，不意味着其来源原文已读；条件/预测仍未证实'}
    if action=='request_search':
        if payload['mode'] not in {'best_of','beam','paired_probe'}:raise AppError('搜索模式无效')
        require_text(payload['reason'],'原因',5000)
        return s.put_object(pid,'search_request',payload,rid,'pending')
    if action=='world_model':
        model=validate_model(payload['model'])
        return s.put_object(pid,'world_model',{'model':model,'model_revision':1,'validated_transitions':0,'prediction_errors':[]},rid,'proposed')
    if action=='revise_world':
        obj=s.object(pid,payload['model_id'])
        if obj['kind']!='world_model':raise AppError('不是状态模型')
        require_text(payload['reason'],'修订依据',6000);model=validate_model(payload['model'])
        s.invalidate(pid,obj['id'],'状态模型修订：'+payload['reason'])
        return s.put_object(pid,'world_model',{'model':model,'validated_transitions':0,'prediction_errors':[],'revision_reason':payload['reason']},rid,'proposed',obj['id'])
    if action=='simulate':
        obj=s.object(pid,payload['model_id'])
        if obj['kind']!='world_model':raise AppError('不是状态模型')
        result=plan(obj['body']['model'],payload['algorithm'],payload['max_nodes'])
        pred=s.put_object(pid,'prediction',{'model_id':obj['id'],'model_revision':obj['revision'],**result},rid,'predicted')
        s.link(pid,pred['id'],obj['id']);return pred
    if action=='compare_prediction':
        pred=s.object(pid,payload['prediction_id']);source=s.source(pid,payload['source_id'])
        if pred['kind']!='prediction' or pred['status']=='stale':raise AppError('不是当前有效预测')
        if not source['active']:raise AppError('观测来源已失效')
        compare=compare_prediction(pred['body']['predicted_state'],payload['observed'])
        world=s.object(pid,pred['body']['model_id']);body=world['body']
        if world['status']=='stale' or pred['body'].get('model_revision')!=world['revision']:
            raise AppError('预测对应的模型版本已变化，请重新模拟')
        body['validated_transitions']+=int(not compare['mismatches'] and not compare['missing_observations'])
        if compare['mismatches']:body['prediction_errors'].append({'prediction_id':pred['id'],'source_id':source['id'],**compare})
        s.put_object(pid,'world_model',body,rid,'needs_revision' if compare['mismatches'] else 'proposed',world['id'])
        record=s.put_object(pid,'prediction_comparison',{'prediction_id':pred['id'],'observation_source':source['id'],'source_sha':source['sha'],**compare},rid,'reported_not_independently_verified')
        s.link(pid,record['id'],source['id']);s.link(pid,record['id'],pred['id'])
        return record
    if action=='skill':return s.create_skill(pid,**payload)
    if action=='guidance':
        require_text(payload['text'],'临时指导',6000)
        return s.put_object(pid,'guidance',{'text':payload['text'],'expires_with_run':rid},rid,'temporary')
    if action=='request_acceptance':
        if not hasattr(tools.workspace,'acceptance'):raise AppError('验收服务未初始化')
        a=tools.workspace.acceptance.request_docker(rid,payload['suite_id'],opid,payload.get('candidate_id'))
        return {'approval_id':a['id'],'status':'pending_user_approval'}
    if action=='render_pdf_page':
        from .vision import render_page
        return render_page(s,pid,payload['source_id'],payload['page'])
    raise AppError('研究动作未实现')
