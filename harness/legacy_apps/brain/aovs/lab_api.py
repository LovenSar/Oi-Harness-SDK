"""Authenticated local-user research controls. Never registered as model tools."""
from __future__ import annotations
import json,time
from pathlib import Path
from .util import AppError,digest,dumps,now,read_bytes_limited,require_text,uid
from .research import validate_options,DEFAULT_OPTIONS
from .experiments import PolicyRegistry
from .context import profile_fingerprint
from .world import validate_model,plan,compare_prediction


def checked_run(s,pid,rid):
    r=s.store.run(rid)
    if r['project_id']!=pid:raise AppError('运行不属于项目',403)
    return r


def _approval_snapshot(st,rid):
    with st.connect() as connection:
        row=connection.execute('SELECT * FROM runs WHERE id=?',(rid,)).fetchone()
    if row is None:raise AppError('任务不存在',404)
    return dict(row)


def _await_approval(st,expected,checkpoint=None):
    """Never replace a cancellation, checkpoint or report written during preparation."""
    if expected['status'] not in {'queued','needs_review','paused','interrupted'}:
        raise AppError('任务状态已改变，未进入审批状态',409)
    with st.transaction() as connection:
        current=connection.execute('SELECT * FROM runs WHERE id=?',(expected['id'],)).fetchone()
        # updated has second precision, so compare the complete row as well.
        if current is None or dict(current)!=expected:
            raise AppError('准备审批期间任务已改变；本次审批已撤销，请刷新后重试',409)
        checkpoint=expected['checkpoint'] if checkpoint is None else dumps(checkpoint)
        changed=connection.execute("UPDATE runs SET status='awaiting_approval',checkpoint=?,updated=? "
            'WHERE id=? AND status=? AND checkpoint=? AND updated=?',
            (checkpoint,now(),expected['id'],expected['status'],expected['checkpoint'],expected['updated']))
        if changed.rowcount!=1:raise AppError('任务状态已改变，未进入审批状态',409)


def _reject_prepared(st,rid,operations,error,*,new_run=False):
    """Retain the audit trail, closing only this request's unexecuted approvals."""
    reason='审批准备失败（'+type(error).__name__+'）；本次未执行审批已撤销，请重新申请。'
    with st.transaction() as connection:
        rejected=0
        for operation in operations:
            rejected+=connection.execute("UPDATE approvals SET status='rejected',result=? "
                "WHERE run_id=? AND operation_id=? AND status='pending'",
                (dumps({'accepted':False,'error':reason}),rid,operation)).rowcount
        if new_run:
            connection.execute("UPDATE runs SET status='error',error=?,updated=? WHERE id=? AND status='queued'",
                               (reason,now(),rid))
        st.event_tx(connection,rid,'lab_approval_aborted',{'reason':reason,'rejected':rejected})


def get_lab(s,pid):
    s.store.project(pid)
    return {'project':s.store.project(pid),'objects':s.store.objects(pid),'graph':s.store.graph(pid),
            **s.store.run_summaries(pid),'sources':s.store.sources(pid),
            'profiles':s.config.public()['profiles'],'default_options':DEFAULT_OPTIONS,
            'note':'候选/模型审查/模拟预测不等于独立证明；真实接口兼容性须自行测试。'}


def get_run_lab(s,rid):
    r=s.store.run(rid);pid=r['project_id']
    with s.store.connect() as c:causal=[dict(x) for x in c.execute('SELECT * FROM causal_events WHERE event_id IN (SELECT id FROM events WHERE run_id=?) ORDER BY logical_clock',(rid,))]
    return {'run':s.public_run(r,True),'options':s.store.options(rid),'metrics':s.store.metrics(rid),
            'objects':[x for x in s.store.objects(pid) if x['run_id']==rid],'causal_events':causal}


def post_lab(s,pid,action,b):
    s.store.project(pid);st=s.store;reg=PolicyRegistry(st)
    if action=='ticket':return s.tickets.create(pid,b)
    if action=='cancel_ticket':return s.tickets.cancel(pid,b['ticket_id'])
    if action=='bundle':return st.add_bundle(pid,b['title'],b['refs'],b['conditions'],b['limitations'],b.get('counterevidence',''),b.get('mandatory',False))
    if action=='link':return st.link(pid,b['dependent'],b['dependency'],b.get('relation','depends_on'))
    if action=='invalidate':return {'invalidated':st.invalidate(pid,b['object_id'],require_text(b['reason'],'失效原因',6000) or b['reason'])}
    if action=='resolve_finding':return st.resolve_finding(pid,b['object_id'],b['note'])
    if action=='install_acceptance':return s.workspace.acceptance.install(pid,b['suite'])
    if action=='check_acceptance':
        r=checked_run(s,pid,b['run_id']);return s.workspace.acceptance.evaluate_text(r['id'],b.get('suite_id'))
    if action=='request_acceptance':
        # Consistent with workspace decisions/backups; no external calls in this section.
        with s.workspace.lock,st.lock:
            r=checked_run(s,pid,b['run_id'])
            if r['status'] not in {'needs_review','paused','interrupted'}:raise AppError('请先暂停任务或等待报告，再申请独立验收',409)
            expected=_approval_snapshot(st,r['id']);operation=uid('user-check-')
            try:
                approval=s.workspace.acceptance.request_docker(r['id'],b['suite_id'],operation,b.get('candidate_id'))
                cp=json.loads(expected['checkpoint']);cp['user_acceptance_return_state']=r['status']
                _await_approval(st,expected,cp)
                return approval
            except BaseException as exc:
                try:_reject_prepared(st,r['id'],[operation],exc)
                except BaseException as cleanup_error:exc.add_note('审批撤销失败：'+type(cleanup_error).__name__)
                raise
    if action=='apply_candidate':
        with s.workspace.lock,st.lock:
            c=st.object(pid,b['candidate_id'])
            if c['kind']!='candidate' or c['status'] not in {'selected','eligible'}:raise AppError('候选不可应用',409)
            if not st.snapshot_matches(pid,c['body']['snapshot']):raise AppError('候选原始快照已改变，不能直接应用',409)
            files=c['body'].get('files',[])
            if not isinstance(files,list) or not 1<=len(files)<=1000:raise AppError('候选需包含1—1000个文件补丁')
            original=st.run(c['run_id'])
            r=st.create_run(pid,'应用并验证候选 '+c['id']+'。'+original['goal'],original['profile_ids'],original['reviewer_id'])
            approvals=[];operations=[]
            try:
                expected_run=_approval_snapshot(st,r['id'])
                if expected_run['status']!='queued':raise AppError('新候选任务已改变，未生成审批',409)
                st.set_options(r['id'],st.options(original['id']))
                for f in files:
                    from .util import safe_workspace_path
                    path=safe_workspace_path(s.workspace.root(pid),f['path'])
                    expected=digest(read_bytes_limited(path,2_000_000,'工作区文件超出2MB限制')) if path.exists() else ''
                    operation=uid('candidate-write-');operations.append(operation)
                    approvals.append(s.workspace.request_write(r['id'],f['path'],f['content'],expected,operation)['id'])
                _await_approval(st,expected_run)
            except BaseException as exc:
                try:_reject_prepared(st,r['id'],operations,exc,new_run=True)
                except BaseException as cleanup_error:exc.add_note('审批撤销失败：'+type(cleanup_error).__name__)
                raise
            return {'run_id':r['id'],'approvals':approvals,'note':'逐项人工批准，之后继续此任务验证；不是原子多文件提交'}
    if action=='capability':
        from .capabilities import probe
        return probe(s,pid,b['profile_id'])
    if action=='sample':
        # Local user attestation, never settable through a model tool or operational self-rating.
        require_text(b.get('evidence'),'校准依据',6000)
        p=s.config.profile(b['profile_id'])
        if b['bottleneck'] not in {'information','generation','selection','execution','freshness','representation'}:raise AppError('瓶颈类别无效')
        if b['action'] not in {'retrieve','generate','verify','recover','explore','reframe'}:raise AppError('动作无效')
        st.add_sample(pid,p['id'],profile_fingerprint(p),b['bottleneck'],b['action'],b['reward'],b['cost'],b['latency'],'user_verified')
        return st.put_object(pid,'calibration_attestation',{'profile_id':p['id'],'evidence':b['evidence'],'reward':b['reward'],'bottleneck':b['bottleneck'],'action':b['action'],'quality_basis':'user_attestation_not_independent_automatic_proof'},status='recorded')
    if action=='skill':return st.create_skill(pid,b['title'],b['procedure'],b['conditions'],b.get('dependency_ids',[]))
    if action=='validate_skill':
        checked_run(s,pid,b['run_id']);return st.validate_skill(pid,b['skill_id'],b['run_id'])
    if action=='promote_skill':return st.promote_skill(pid,b['skill_id'])
    if action=='revoke_skill':
        require_text(b['reason'],'撤销原因',6000);return st.revoke_skill(pid,b['skill_id'],b['reason'])
    if action=='policy':return reg.propose(pid,b['title'],b['options'],b.get('parent_id'))
    if action=='policy_candidates':return {'candidates':reg.generate(pid,b['policy_id'])}
    if action=='policy_evaluation':return reg.register_evaluation(pid,b['policy_id'],b['result'])
    if action=='policy_publish':
        if type(b.get('allow_fixture',False)) is not bool:raise AppError('allow_fixture须为布尔值')
        return reg.publish(pid,b['policy_id'],b.get('allow_fixture',False))
    if action=='policy_rollback':return reg.rollback(pid,b['policy_id'])
    if action=='world':
        m=validate_model(b['model']);old=b.get('model_id')
        if old:
            if st.object(pid,old)['kind']!='world_model':raise AppError('对象不是状态模型')
            st.invalidate(pid,old,'用户修订状态模型')
        return st.put_object(pid,'world_model',{'model':m,'validated_transitions':0,'prediction_errors':[],'revision_reason':b.get('reason','user-defined initial model')},status='proposed',oid=old)
    if action=='simulate':
        obj=st.object(pid,b['model_id'])
        if obj['kind']!='world_model':raise AppError('不是状态模型')
        result=plan(obj['body']['model'],b.get('algorithm','bfs'),b.get('max_nodes',300),b.get('max_depth',12))
        pred=st.put_object(pid,'prediction',{'model_id':obj['id'],'model_revision':obj['revision'],**result},status='predicted');st.link(pid,pred['id'],obj['id']);return pred
    if action=='compare_prediction':
        pred=st.object(pid,b['prediction_id'])
        if pred['kind']!='prediction' or pred['status']=='stale':raise AppError('不是当前有效预测')
        source=st.source(pid,b['source_id'])
        if not source['active']:raise AppError('观测来源已失效')
        comparison=compare_prediction(pred['body']['predicted_state'],b['observed'])
        record=st.put_object(pid,'prediction_comparison',{'prediction_id':pred['id'],'observation_source':source['id'],'source_sha':source['sha'],'origin':'user_reported',**comparison},status='reported')
        st.link(pid,record['id'],source['id']);st.link(pid,record['id'],pred['id']);return record
    if action=='render':
        from .vision import render_page
        return render_page(st,pid,b['source_id'],b['page'])
    if action=='object_history':
        st.object(pid,b['object_id'])
        with st.connect() as c:rows=[dict(x) for x in c.execute('SELECT * FROM object_revisions WHERE object_id=? ORDER BY revision',(b['object_id'],))]
        for row in rows:row['body']=json.loads(row['body'])
        return {'revisions':rows}
    raise AppError('研究控制动作不存在',404)
