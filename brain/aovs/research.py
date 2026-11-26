"""Persistent research objects, dependency closure and versioned task contracts.

Only the runtime assigns verification states. Model-produced records remain
hypotheses/proposals. Version consistency is not semantic truth.
"""
from __future__ import annotations
import copy
import json
import math
import time
from collections import deque
from datetime import datetime, timezone
from .store import Store, decode_row
from .util import AppError, digest, dumps, now, uid, require_text, integer

RESEARCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS research_objects(
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), run_id TEXT,
 kind TEXT NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 1, created TEXT NOT NULL, updated TEXT NOT NULL,
 valid_from TEXT NOT NULL, valid_to TEXT);
CREATE INDEX IF NOT EXISTS research_kind ON research_objects(project_id,kind,status);
CREATE TABLE IF NOT EXISTS dependency_edges(
 project_id TEXT NOT NULL, dependent TEXT NOT NULL, dependency TEXT NOT NULL,
 relation TEXT NOT NULL, created TEXT NOT NULL,
 PRIMARY KEY(project_id,dependent,dependency,relation));
CREATE INDEX IF NOT EXISTS dependency_reverse ON dependency_edges(project_id,dependency);
CREATE TABLE IF NOT EXISTS run_options(run_id TEXT PRIMARY KEY REFERENCES runs(id),body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS object_reads(run_id TEXT NOT NULL,object_id TEXT NOT NULL,revision INTEGER NOT NULL,PRIMARY KEY(run_id,object_id));
CREATE TABLE IF NOT EXISTS object_revisions(object_id TEXT NOT NULL,revision INTEGER NOT NULL,body TEXT NOT NULL,status TEXT NOT NULL,valid_from TEXT NOT NULL,valid_to TEXT,recorded_at TEXT NOT NULL,PRIMARY KEY(object_id,revision));
CREATE TABLE IF NOT EXISTS resource_reads(
 run_id TEXT NOT NULL,resource_id TEXT NOT NULL,version TEXT NOT NULL,observed TEXT NOT NULL,
 PRIMARY KEY(run_id,resource_id));
CREATE TABLE IF NOT EXISTS metrics(
 id INTEGER PRIMARY KEY,run_id TEXT NOT NULL,category TEXT NOT NULL,started TEXT NOT NULL,
 duration REAL NOT NULL,request_bytes INTEGER NOT NULL DEFAULT 0,response_bytes INTEGER NOT NULL DEFAULT 0,
 cost_usd REAL,body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS causal_events(
 event_id INTEGER PRIMARY KEY,project_id TEXT NOT NULL,logical_clock INTEGER NOT NULL,parents TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS causal_project_clock ON causal_events(project_id,logical_clock);
CREATE TABLE IF NOT EXISTS scheduler_samples(
 id TEXT PRIMARY KEY,project_id TEXT NOT NULL,profile_id TEXT NOT NULL,fingerprint TEXT NOT NULL,
 bottleneck TEXT NOT NULL,action TEXT NOT NULL,reward REAL NOT NULL,cost REAL NOT NULL,
 latency REAL NOT NULL,origin TEXT NOT NULL,created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outbox(
 id INTEGER PRIMARY KEY,project_id TEXT NOT NULL,topic TEXT NOT NULL,body TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending',created TEXT NOT NULL,delivered TEXT);
CREATE TABLE IF NOT EXISTS subscriptions(
 project_id TEXT NOT NULL,run_id TEXT NOT NULL,topic TEXT NOT NULL,
 PRIMARY KEY(project_id,run_id,topic));
CREATE INDEX IF NOT EXISTS metrics_run ON metrics(run_id,id);
CREATE INDEX IF NOT EXISTS outbox_project_status ON outbox(project_id,status,id);
CREATE INDEX IF NOT EXISTS samples_profile ON scheduler_samples(project_id,profile_id,fingerprint,bottleneck,action,origin);
"""

DEFAULT_OPTIONS = {
    'strategy':'adaptive', 'context_strategy':'bundles', 'search_mode':'adaptive',
    'branch_width':2, 'beam_depth':1, 'branch_tool_turns':2, 'probe_fraction':0.2,
    'review_turns':4, 'conservative_dependencies':True, 'critical_sources':[],
    'stagnation_steps':3, 'min_calibration_samples':4, 'freshness_seconds':300,
    'require_capability_test':False, 'require_acceptance_suite':False,
    'profile_allowlist':[], 'random_seed':731, 'policy_id':'',
}


def validate_options(data: dict | None) -> dict:
    if data is None:data={}
    if not isinstance(data,dict) or set(data)-set(DEFAULT_OPTIONS):
        raise AppError('研究选项包含未知字段')
    p={**copy.deepcopy(DEFAULT_OPTIONS),**data}
    for key,allowed in [('strategy',{'adaptive','fixed','random'}),('context_strategy',{'bundles','flat'}),
                        ('search_mode',{'off','adaptive','best_of','beam','paired_probe'})]:
        if p[key] not in allowed:raise AppError(key+' 无效')
    for key,lo,hi in [('branch_width',2,4),('beam_depth',1,3),('branch_tool_turns',0,5),('review_turns',1,10),
                      ('stagnation_steps',2,20),('min_calibration_samples',2,50),('freshness_seconds',10,86400),('random_seed',0,2**31-1)]:
        integer(p[key],key,lo,hi)
    if isinstance(p['probe_fraction'],bool) or not isinstance(p['probe_fraction'],(int,float)) or not 0<=p['probe_fraction']<=0.5:
        raise AppError('probe_fraction 必须为0—0.5')
    for k in ('conservative_dependencies','require_capability_test','require_acceptance_suite'):
        if type(p[k]) is not bool:raise AppError(k+' 必须为布尔值')
    for k in ('critical_sources','profile_allowlist'):
        if not isinstance(p[k],list) or len(p[k])>200 or not all(isinstance(s,str) and len(s)<100 for s in p[k]):
            raise AppError(k+' 必须为有限ID数组')
    require_text(p['policy_id'],'policy_id',100,True)
    return p


class ResearchStore(Store):
    def __init__(self,path):
        super().__init__(path)
        with self.connect() as c:
            c.executescript(RESEARCH_SCHEMA)
            # Additive migration. Original v1 DB stays readable by export tools.
            c.execute("INSERT OR IGNORE INTO meta VALUES('research_schema','2')")
            if c.execute("SELECT value FROM meta WHERE key='research_schema'").fetchone()[0]!='2':
                raise AppError('不支持的研究数据库版本')
            # Source bodies and original uploads can be large; this additive
            # migration only needs metadata and must stream retained versions.
            for s in c.execute('SELECT id,project_id,sha,title,uri,active FROM sources'):
                self._object_tx(c,s['id'],s['project_id'],None,'source',{'sha':s['sha'],'title':s['title'],'uri':s['uri']},
                                'current' if s['active'] else 'stale',insert_only=True)

    def _object_tx(self,c,oid,pid,rid,kind,body,status='proposed',insert_only=False):
        current=c.execute('SELECT * FROM research_objects WHERE id=?',(oid,)).fetchone()
        if current and current['project_id']!=pid:raise AppError('对象跨项目冲突',403)
        stamp=now()
        if current and not insert_only:
            c.execute('INSERT OR IGNORE INTO object_revisions VALUES(?,?,?,?,?,?,?)',(oid,current['revision'],current['body'],current['status'],current['valid_from'],stamp,stamp))
            c.execute('UPDATE research_objects SET body=?,status=?,revision=revision+1,updated=?,valid_from=?,valid_to=NULL WHERE id=?',
                      (dumps(body),status,stamp,stamp,oid))
        elif not current:
            c.execute('INSERT INTO research_objects VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                      (oid,pid,rid,kind,dumps(body),status,1,stamp,stamp,stamp,None))
        return oid

    def object(self,pid,oid):
        with self.connect() as c:r=c.execute('SELECT * FROM research_objects WHERE project_id=? AND id=?',(pid,oid)).fetchone()
        if not r:raise AppError('研究对象不存在或不属于项目',404)
        return decode_row(r,{'body'})

    def objects(self,pid,kind=None,active_only=False):
        self.project(pid)
        sql='SELECT * FROM research_objects WHERE project_id=?';args=[pid]
        if kind:sql+=' AND kind=?';args.append(kind)
        if active_only:sql+=" AND status NOT IN ('stale','revoked','rejected','expired')"
        sql+=' ORDER BY created,id'
        with self.connect() as c:return [decode_row(r,{'body'}) for r in c.execute(sql,args)]

    def put_object(self,pid,kind,body,rid=None,status='proposed',oid=None):
        self.project(pid)
        if rid and self.run(rid)['project_id']!=pid:raise AppError('任务与项目不匹配',403)
        if len(dumps(body))>500000:raise AppError('对象过大')
        oid=oid or uid('N')
        with self.transaction() as c:self._object_tx(c,oid,pid,rid,kind,body,status)
        return self.object(pid,oid)

    def options(self,rid):
        with self.connect() as c:r=c.execute('SELECT body FROM run_options WHERE run_id=?',(rid,)).fetchone()
        return validate_options(json.loads(r[0]) if r else {})

    def set_options(self,rid,options):
        p=validate_options(options);r=self.run(rid)
        for sid in p['critical_sources']:self.source(r['project_id'],sid)
        if p['profile_allowlist'] and not (set(r['profile_ids'])|({r['reviewer_id']} if r['reviewer_id'] else set()))<=set(p['profile_allowlist']):
            raise AppError('选定模型不在允许发送资料的配置列表内',403)
        with self.transaction() as c:c.execute('INSERT OR REPLACE INTO run_options VALUES(?,?)',(rid,dumps(p)))
        return p

    def event_tx(self,c,rid,kind,data):
        c.execute('INSERT INTO events(run_id,time,kind,data) VALUES(?,?,?,?)',(rid,now(),kind,dumps(data)))
        eid=c.execute('SELECT last_insert_rowid()').fetchone()[0]
        pid=c.execute('SELECT project_id FROM runs WHERE id=?',(rid,)).fetchone()[0]
        # Seek the latest causal event rather than materializing the run's entire
        # event history on every write. Legacy events may have no causal row.
        previous=c.execute('''SELECT ce.event_id FROM events e JOIN causal_events ce ON ce.event_id=e.id
                              WHERE e.run_id=? ORDER BY e.id DESC LIMIT 1''',(rid,)).fetchone()
        prev=previous[0] if previous else None
        clock=c.execute('SELECT COALESCE(MAX(logical_clock),0)+1 FROM causal_events WHERE project_id=?',(pid,)).fetchone()[0]
        c.execute('INSERT INTO causal_events VALUES(?,?,?,?)',(eid,pid,clock,dumps([prev] if prev else [])))

    def _edge_tx(self,c,pid,dependent,dependency,relation):
        if dependent==dependency:raise AppError('不允许自依赖')
        for oid in (dependent,dependency):
            r=c.execute('SELECT project_id FROM research_objects WHERE id=?',(oid,)).fetchone()
            if not r or r[0]!=pid:raise AppError('关系对象不存在或跨项目',403)
        if relation=='depends_on':
            pending=[dependency];seen=set()
            while pending:
                node=pending.pop()
                if node==dependent:raise AppError('依赖关系会形成循环',409)
                if node in seen:continue
                seen.add(node)
                pending += [r[0] for r in c.execute("SELECT dependency FROM dependency_edges WHERE project_id=? AND dependent=? AND relation='depends_on'",(pid,node))]
        c.execute('INSERT OR IGNORE INTO dependency_edges VALUES(?,?,?,?,?)',(pid,dependent,dependency,relation,now()))

    def link(self,pid,dependent,dependency,relation='depends_on'):
        if relation not in {'depends_on','supports','contradicts','supersedes','predicts'}:raise AppError('关系类型无效')
        with self.transaction() as c:self._edge_tx(c,pid,dependent,dependency,relation)
        return {'linked':True,'dependent':dependent,'dependency':dependency,'relation':relation}

    def graph(self,pid):
        nodes=self.objects(pid)
        with self.connect() as c:edges=[dict(r) for r in c.execute('SELECT * FROM dependency_edges WHERE project_id=?',(pid,))]
        return {'nodes':nodes,'edges':edges,'semantics':'依赖/支持/反驳关系不同；图不是因果证明'}

    def _invalidate_tx(self,c,pid,oid,reason):
        q=deque([oid]);seen=set()
        while q:
            target=q.popleft()
            if target in seen:continue
            seen.add(target)
            c.execute("UPDATE research_objects SET status='stale',valid_to=COALESCE(valid_to,?),updated=? WHERE id=? AND project_id=?",
                      (now(),now(),target,pid))
            c.execute("UPDATE claims SET status='stale' WHERE id=? AND project_id=? AND status!='rejected'",(target,pid))
            c.execute("UPDATE runs SET status=CASE WHEN status IN ('accepted','needs_review') THEN 'stale' ELSE status END, accepted_at='' WHERE id=? AND project_id=?",(target,pid))
            q.extend(r[0] for r in c.execute("SELECT dependent FROM dependency_edges WHERE project_id=? AND dependency=? AND relation='depends_on'",(pid,target)))
        c.execute('INSERT INTO outbox(project_id,topic,body,created) VALUES(?,?,?,?)',
                  (pid,'evidence_changed',dumps({'changed':oid,'invalidated':sorted(seen),'reason':reason}),now()))
        return sorted(seen)

    def invalidate(self,pid,oid,reason):
        self.object(pid,oid)
        with self.transaction() as c:return self._invalidate_tx(c,pid,oid,reason)

    def _source_update_tx(self,c,pid,sid,sha,title,uri,previous):
        self._object_tx(c,sid,pid,None,'source',{'sha':sha,'title':title,'uri':uri},'current',insert_only=True)
        if previous and previous!=sid:
            self._invalidate_tx(c,pid,previous,'原始资料已更新')
            self._edge_tx(c,pid,sid,previous,'supersedes')

    def add_bundle(self,pid,title,refs,conditions,limitations,counterevidence='',mandatory=False,rid=None):
        require_text(title,'组合标题',250)
        require_text(conditions,'适用条件（未知请明确写明）',6000)
        require_text(limitations,'限制（未知请明确写明）',6000)
        require_text(counterevidence,'反证说明',6000,True)
        if type(mandatory) is not bool:raise AppError('mandatory 必须为布尔值')
        if not isinstance(refs,list) or not 1<=len(refs)<=24:raise AppError('证据组合需要1—24个原文范围')
        checked=[]
        for ref in refs:
            s=self.source(pid,ref['source_id']);lo=ref.get('start_line',1);hi=ref.get('end_line',lo)
            integer(lo,'start_line',1,2000000);integer(hi,'end_line',lo,2000000)
            if not s['active'] or hi>max(1,len(s['text'].splitlines())):raise AppError('组合引用已失效或超出行范围')
            checked.append({'source_id':s['id'],'start_line':lo,'end_line':hi,'sha':s['sha']})
        body={'title':title,'refs':checked,'conditions':conditions,'limitations':limitations,
              'counterevidence':counterevidence,'mandatory':mandatory,'semantic_verified':False}
        oid=uid('B')
        with self.transaction() as c:
            self._object_tx(c,oid,pid,rid,'bundle',body,'current')
            for ref in checked:self._edge_tx(c,pid,oid,ref['source_id'],'depends_on')
        return self.object(pid,oid)

    def bundle_content(self,pid,obj):
        if obj['status']!='current':raise AppError('证据组合已失效',409)
        body=copy.deepcopy(obj['body']);body['bundle_id']=obj['id'];body['excerpts']=[]
        for ref in body['refs']:
            s=self.source(pid,ref['source_id'])
            if not s['active'] or s['sha']!=ref['sha']:raise AppError('证据组合版本过期',409)
            lines=s['text'].splitlines() or [s['text']]
            text='\n'.join(f'L{i}: {v}' for i,v in enumerate(lines[ref['start_line']-1:ref['end_line']],ref['start_line']))
            if len(text)>64000:raise AppError('单组合片段过大，请按条件完整的更小范围拆分')
            body['excerpts'].append({**ref,'citation':f"[{s['id']}:L{ref['start_line']}-L{ref['end_line']}]",'text':text})
        return body

    def create_claim(self,rid,statement,kind,scope,limitations,citations,operation_id):
        # Legacy callers with empty fields are made explicitly unknown, never implicitly complete.
        scope=scope.strip() or '未知：尚未提取适用条件；不得按通用结论使用'
        limitations=limitations.strip() or '未知：尚未提取限制与反证；需要核查'
        out=super().create_claim(rid,statement,kind,scope,limitations,citations,operation_id)
        with self.transaction() as c:
            self._object_tx(c,out['id'],out['project_id'],rid,'claim',
                {'statement':statement,'kind':kind,'scope':scope,'limitations':limitations,'semantic_verified':False},
                out['status'],insert_only=True)
            for ref in out['citations']:self._edge_tx(c,out['project_id'],out['id'],ref['source_id'],'depends_on')
        return out

    def _extra_claim_accept_tx(self,c,row):
        for key in ('scope','limitations'):
            if not row[key].strip() or row[key].startswith('未知：'):raise AppError('条件/限制仍未知，不能接受为可复用结论',409)
        node=c.execute('SELECT status FROM research_objects WHERE id=?',(row['id'],)).fetchone()
        if node and node[0]=='stale':raise AppError('结论的传递依赖已经失效',409)
        self._check_dependency_closure_tx(c,row['project_id'],row['id'])
        c.execute("UPDATE research_objects SET status='accepted',updated=? WHERE id=?",(now(),row['id']))

    def read_resource(self,rid,resource_id,version,body=None):
        r=self.run(rid);pid=r['project_id']
        with self.transaction() as c:
            old=c.execute('SELECT body FROM research_objects WHERE id=? AND project_id=?',(resource_id,pid)).fetchone()
            if old and json.loads(old[0]).get('version')!=version:self._invalidate_tx(c,pid,resource_id,'资源版本变化')
            self._object_tx(c,resource_id,pid,None,'resource',{'version':version,**(body or {})},'current')
            c.execute('INSERT OR REPLACE INTO resource_reads VALUES(?,?,?,?)',(rid,resource_id,version,now()))

    def _report_dependencies_tx(self,c,rid,dependencies):
        option=c.execute('SELECT body FROM run_options WHERE run_id=?',(rid,)).fetchone()
        options=validate_options(json.loads(option[0]) if option else {})
        if options['conservative_dependencies']:
            for r in c.execute('SELECT source_id,sha FROM observations WHERE run_id=?',(rid,)):
                s=c.execute('SELECT active,sha,logical_key,project_id FROM sources WHERE id=?',(r['source_id'],)).fetchone()
                if s and s['active'] and s['sha']==r['sha']:dependencies[r['source_id']]=r['sha']
                # Old observations are retained as history; missing fresh successor is detected below.
                elif s:
                    successor=c.execute('SELECT id FROM sources WHERE logical_key=? AND project_id=? AND active=1',(s['logical_key'],s['project_id'])).fetchone()
                    if successor and not c.execute('SELECT 1 FROM observations WHERE run_id=? AND source_id=?',(rid,successor[0])).fetchone():
                        raise AppError('已读资料被替代但尚未阅读新版本，请先刷新证据',409,'stale')
        return dependencies

    def _report_record_tx(self,c,rid,pid,dependencies,verification):
        self._object_tx(c,rid,pid,rid,'report',{'dependencies':dependencies,'workspace_sha':verification.get('workspace_sha'),'semantics':'not_proven'},'proposed')
        c.execute("DELETE FROM dependency_edges WHERE project_id=? AND dependent=? AND relation='depends_on'",(pid,rid))
        for sid in dependencies:self._edge_tx(c,pid,rid,sid,'depends_on')
        for res in c.execute('SELECT resource_id,version FROM resource_reads WHERE run_id=?',(rid,)).fetchall():
            self._edge_tx(c,pid,rid,res['resource_id'],'depends_on')
        for observed in c.execute('SELECT object_id,revision FROM object_reads WHERE run_id=?',(rid,)).fetchall():
            node=c.execute('SELECT revision,status FROM research_objects WHERE id=?',(observed['object_id'],)).fetchone()
            if not node or node['revision']!=observed['revision'] or node['status'] in {'stale','revoked','rejected','expired'}:
                raise AppError('已使用的研究对象发生变化，需重建上下文再提交',409,'stale')
            self._edge_tx(c,pid,rid,observed['object_id'],'depends_on')
        verification['object_versions']={r['object_id']:r['revision'] for r in c.execute('SELECT * FROM object_reads WHERE run_id=?',(rid,))}
        verification['resource_versions']={r['resource_id']:r['version'] for r in c.execute('SELECT * FROM resource_reads WHERE run_id=?',(rid,))}
        verification['dependency_policy']='observed+explicit+transitive; not a proof of complete discovery'
        verification['temporal_snapshot']=now()

    def _check_dependency_closure_tx(self,c,pid,node):
        todo=[node];seen=set()
        while todo:
            target=todo.pop()
            if target in seen:continue
            seen.add(target)
            r=c.execute('SELECT status,body,valid_to FROM research_objects WHERE id=? AND project_id=?',(target,pid)).fetchone()
            if not r:raise AppError('缺少依赖对象 '+target,409)
            if r['status'] in {'stale','revoked','rejected','expired'}:raise AppError('传递依赖已失效 '+target,409,'stale')
            b=json.loads(r['body']);expires=b.get('expires_at')
            if expires and expires<now():raise AppError('依赖有效期已过 '+target,409,'stale')
            todo.extend(x[0] for x in c.execute("SELECT dependency FROM dependency_edges WHERE project_id=? AND dependent=? AND relation='depends_on'",(pid,target)))

    def _extra_accept_tx(self,c,r):
        self._check_dependency_closure_tx(c,r['project_id'],r['id'])
        v=json.loads(r['verification'])
        for resource_id,version in v.get('resource_versions',{}).items():
            obj=c.execute('SELECT status,body FROM research_objects WHERE id=?',(resource_id,)).fetchone()
            if not obj or obj['status']!='current' or json.loads(obj['body']).get('version')!=version:
                raise AppError('外部/工作区资源版本已变化',409,'stale')
        for oid,version in v.get('object_versions',{}).items():
            obj=c.execute('SELECT revision,status FROM research_objects WHERE id=?',(oid,)).fetchone()
            if not obj or obj['revision']!=version or obj['status'] in {'stale','revoked','rejected','expired'}:raise AppError('已使用的研究对象版本变化',409,'stale')
        blockers=[decode_row(x,{'body'}) for x in c.execute("SELECT * FROM research_objects WHERE run_id=? AND kind='finding' AND status='open'",(r['id'],))]
        if any(x['body'].get('severity')=='blocker' for x in blockers):raise AppError('存在未处理的阻断性审查发现；请修订或由用户明确记录处置依据',409)
        option=c.execute('SELECT body FROM run_options WHERE run_id=?',(r['id'],)).fetchone()
        if option and validate_options(json.loads(option[0]))['require_acceptance_suite']:
            self._qualified_acceptance_tx(c,r)
        c.execute("UPDATE research_objects SET status='accepted',updated=? WHERE id=?",(now(),r['id']))

    def _qualified_acceptance_tx(self,c,r):
        """All currently active user contracts, no candidate-only or obsolete checks."""
        pid,rid=r['project_id'],r['id']
        suites={x['id']:decode_row(x,{'body'}) for x in c.execute("SELECT * FROM research_objects WHERE project_id=? AND kind='acceptance_suite' AND status='active'",(pid,))}
        if not suites:raise AppError('未配置活动验收契约',409)
        latest={};report_sha=digest(r['report'])
        for row in c.execute("SELECT rowid,* FROM research_objects WHERE run_id=? AND kind='acceptance_result' ORDER BY rowid DESC",(rid,)):
            check=json.loads(row['body'])
            if check.get('candidate_id') or check.get('report_sha')!=report_sha:continue
            for sid,version in check.get('suite_versions',{}).items():
                if sid in suites and sid not in latest:latest[sid]=(row,check,version)
        ids=[]
        for sid,suite in suites.items():
            if sid not in latest:raise AppError('存在尚未验收的活动契约 '+sid,409)
            row,check,version=latest[sid]
            passed=check.get('suite_outcomes',{}).get(sid,check.get('passed',False))
            if not passed or row['status'] in {'stale','revoked','rejected'}:raise AppError('活动契约未通过 '+sid,409)
            if suite['body']['sha']!=version:raise AppError('验收规则版本变化',409)
            if hasattr(self,'workspace_snapshot') and check.get('workspace_sha')!=self.workspace_snapshot(pid):raise AppError('验收后工作区变化',409)
            if hasattr(self,'validate_acceptance_file'):self.validate_acceptance_file(pid,sid)
            self._check_dependency_closure_tx(c,pid,row['id'])
            ids.append(row['id'])
        return list(dict.fromkeys(ids))

    def record_finding(self,rid,title,severity,evidence,remedy):
        if severity not in {'blocker','warning','note'}:raise AppError('发现严重级别无效')
        for key,value in [('title',title),('evidence',evidence),('remedy',remedy)]:require_text(value,key,10000)
        r=self.run(rid)
        return self.put_object(r['project_id'],'finding',{'title':title,'severity':severity,'evidence':evidence,'remedy':remedy,'judge':'model_not_oracle'},rid,'open')

    def resolve_finding(self,pid,fid,note):
        obj=self.object(pid,fid)
        if obj['kind']!='finding':raise AppError('不是审查发现')
        require_text(note,'人工处置依据',10000)
        body={**obj['body'],'resolution':note,'resolved_by':'user','resolved_at':now()}
        return self.put_object(pid,'finding',body,obj['run_id'],'resolved',fid)

    def add_hypothesis(self,rid,statement,prediction,falsifier,test_plan):
        for key,val in [('假设',statement),('预测',prediction),('反证条件',falsifier),('区分实验',test_plan)]:require_text(val,key,6000)
        r=self.run(rid)
        return self.put_object(r['project_id'],'hypothesis',{'statement':statement,'prediction':prediction,'falsifier':falsifier,
              'test_plan':test_plan,'observations':[],'epistemic_state':'unverified'},rid,'open')

    def hypothesis_observation(self,pid,hid,observation,outcome,source_id):
        h=self.object(pid,hid)
        if h['kind']!='hypothesis':raise AppError('不是假设')
        if outcome not in {'supports','contradicts','inconclusive'}:raise AppError('假设观察类型无效')
        s=self.source(pid,source_id)
        b=h['body'];b['observations'].append({'observation':observation,'outcome':outcome,'source_id':source_id,'sha':s['sha'],'time':now()})
        b['epistemic_state']='challenged' if any(x['outcome']=='contradicts' for x in b['observations']) else 'supported_not_proven'
        obj=self.put_object(pid,'hypothesis',b,h['run_id'],'open',hid)
        self.link(pid,hid,source_id,'depends_on')
        return obj

    def metric(self,rid,category,duration,request_bytes=0,response_bytes=0,cost_usd=None,**body):
        with self.transaction() as c:c.execute('INSERT INTO metrics(run_id,category,started,duration,request_bytes,response_bytes,cost_usd,body) VALUES(?,?,?,?,?,?,?,?)',
              (rid,category,now(),max(0,duration),request_bytes,response_bytes,cost_usd,dumps(body)))

    def metrics(self,rid):
        with self.connect() as c:return [decode_row(r,{'body'}) for r in c.execute('SELECT * FROM metrics WHERE run_id=? ORDER BY id',(rid,))]

    def add_sample(self,pid,profile_id,fingerprint,bottleneck,action,reward,cost,latency,origin='operational_proxy'):
        if not all(isinstance(x,(float,int)) and not isinstance(x,bool) and math.isfinite(x) for x in (reward,cost,latency)) or not 0<=reward<=1 or cost<0 or latency<0:
            raise AppError('校准样本数值无效')
        if origin not in {'operational_proxy','heldout_grader','user_verified'}:raise AppError('样本来源无效')
        with self.transaction() as c:c.execute('INSERT INTO scheduler_samples VALUES(?,?,?,?,?,?,?,?,?,?,?)',
            (uid('K'),pid,profile_id,fingerprint,bottleneck,action,reward,cost,latency,origin,now()))

    def subscribe(self,rid,topic='evidence_changed'):
        r=self.run(rid)
        if topic not in {'evidence_changed','experiment_finished','user_update'}:raise AppError('订阅类型无效')
        with self.transaction() as c:c.execute('INSERT OR IGNORE INTO subscriptions VALUES(?,?,?)',(r['project_id'],rid,topic))

    def drain_outbox(self,pid):
        delivered=[]
        with self.transaction() as c:
            for row in c.execute("SELECT * FROM outbox WHERE project_id=? AND status='pending' ORDER BY id",(pid,)).fetchall():
                for sub in c.execute("SELECT s.run_id FROM subscriptions s JOIN runs r ON r.id=s.run_id WHERE s.project_id=? AND s.topic=? AND r.status IN ('queued','running','reviewing','interrupted','paused','error','budget','awaiting_approval')",(pid,row['topic'])).fetchall():
                    self.event_tx(c,sub[0],'subscription_delivery',{'outbox_id':row['id'],'topic':row['topic'],'payload':json.loads(row['body']), 'grants_permission':False})
                c.execute("UPDATE outbox SET status='delivered',delivered=? WHERE id=?",(now(),row['id']))
                delivered.append(row['id'])
        return delivered

    def knowledge_snapshot(self,pid):
        with self.connect() as c:
            sources={r['id']:r['sha'] for r in c.execute('SELECT id,sha FROM sources WHERE project_id=? AND active=1',(pid,))}
            max_clock=c.execute('SELECT COALESCE(MAX(logical_clock),0) FROM causal_events WHERE project_id=?',(pid,)).fetchone()[0]
        return {'project_revision':self.project(pid)['revision'],'sources':sources,'logical_clock':max_clock,
                'workspace_sha':self.workspace_snapshot(pid) if hasattr(self,'workspace_snapshot') else '', 'captured_at':now()}

    def snapshot_matches(self,pid,snapshot):
        current=self.knowledge_snapshot(pid)
        return all(current[k]==snapshot[k] for k in ('project_revision','sources','workspace_sha'))

    def create_skill(self,pid,title,procedure,conditions,dependency_ids):
        for k,v in [('名称',title),('步骤',procedure),('适用条件',conditions)]:require_text(v,k,12000)
        obj=self.put_object(pid,'skill',{'title':title,'procedure':procedure,'conditions':conditions,'validations':[], 'scope_project':pid},status='candidate')
        for dep in dependency_ids:self.link(pid,obj['id'],dep)
        return obj

    def validate_skill(self,pid,skill_id,run_id):
        obj=self.object(pid,skill_id);r=self.run(run_id)
        if obj['kind']!='skill' or obj['status'] in {'stale','revoked'} or r['project_id']!=pid or r['status']!='accepted':raise AppError('技能验证必须引用本项目已确认的独立任务；失效技能需建立新候选')
        with self.transaction() as c:
            self._check_dependency_closure_tx(c,pid,run_id)
            check_ids=self._qualified_acceptance_tx(c,r)
        b=obj['body'];entry={'run_id':run_id,'goal_hash':digest(r['goal']),'report_sha':digest(r['report']),'check_ids':check_ids}
        b['validations']=[x for x in b['validations'] if x['run_id']!=run_id]+[entry]
        result=self.put_object(pid,'skill',b,None,obj['status'],skill_id)
        # Do not depend on an applying run: that can form a skill -> run -> skill cycle.
        # Acceptance snapshots themselves are immutable and depend on protected suites.
        for check_id in check_ids:self.link(pid,skill_id,check_id)
        return result

    def promote_skill(self,pid,skill_id):
        obj=self.object(pid,skill_id)
        if obj['kind']!='skill' or obj['status'] in {'stale','revoked'}:raise AppError('此技能不能晋升')
        checks=obj['body']['validations']
        if len({x['goal_hash'] for x in checks})<2:raise AppError('至少两个不同任务通过受保护验收后才能晋升；不是泛化证明')
        with self.transaction() as c:
            self._check_dependency_closure_tx(c,pid,skill_id)
            for entry in checks:
                row=c.execute('SELECT * FROM runs WHERE id=? AND project_id=?',(entry['run_id'],pid)).fetchone()
                if not row or row['status']!='accepted' or digest(row['report'])!=entry.get('report_sha'):raise AppError('技能验证任务已改变或失效',409)
                self._check_dependency_closure_tx(c,pid,row['id'])
                self._qualified_acceptance_tx(c,row)
        return self.put_object(pid,'skill',obj['body'],None,'active',skill_id)

    def revoke_skill(self,pid,skill_id,reason):
        obj=self.object(pid,skill_id)
        if obj['kind']!='skill':raise AppError('不是技能')
        return self.put_object(pid,'skill',{**obj['body'],'revocation_reason':reason},None,'revoked',skill_id)

    def observe_object(self,rid,oid):
        run=self.run(rid);obj=self.object(run['project_id'],oid)
        if obj['status'] in {'stale','revoked','rejected','expired'}:raise AppError('研究对象已失效',409)
        with self.transaction() as c:c.execute('INSERT OR REPLACE INTO object_reads VALUES(?,?,?)',(rid,oid,obj['revision']))

    def add_review_dependencies(self,rid):
        with self.transaction() as c:
            run=c.execute('SELECT * FROM runs WHERE id=?',(rid,)).fetchone()
            deps=self._report_dependencies_tx(c,rid,json.loads(run['report_dependencies']))
            for sid in deps:self._edge_tx(c,run['project_id'],rid,sid,'depends_on')
            c.execute('UPDATE runs SET report_dependencies=? WHERE id=?',(dumps(deps),rid))

    def expire_guidance(self,rid):
        with self.transaction() as c:c.execute("UPDATE research_objects SET status='expired',valid_to=? WHERE run_id=? AND kind='guidance' AND status='temporary'",(now(),rid))
