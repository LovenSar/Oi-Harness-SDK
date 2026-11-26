"""Durable, explicitly authorized, bounded read-only research missions.

A mission archives unaccepted drafts, never manufactures human acceptance. Local
records are durable; remote billing/execution cannot be made exactly-once here.
All main/branch/reviewer calls use the same transactional admission ledger.
"""
from __future__ import annotations
import copy
import json
import logging
import math
import os
import random
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from logging.handlers import RotatingFileHandler
from . import __version__
from .context import profile_fingerprint
from .research import validate_options
from .util import AppError, atomic_json, digest, dumps, integer, now, require_text, uid

SCHEMA = """
CREATE TABLE IF NOT EXISTS missions(
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), goal TEXT NOT NULL,
 state TEXT NOT NULL, policy TEXT NOT NULL, created REAL NOT NULL, deadline REAL NOT NULL,
 next_at REAL NOT NULL, current_run TEXT, rounds INTEGER NOT NULL DEFAULT 0,
 calls INTEGER NOT NULL DEFAULT 0, reserved_tokens INTEGER NOT NULL DEFAULT 0,
 reserved_usd REAL NOT NULL DEFAULT 0, retry_count INTEGER NOT NULL DEFAULT 0,
 retry_streak INTEGER NOT NULL DEFAULT 0, no_progress INTEGER NOT NULL DEFAULT 0,
 progress_signature TEXT NOT NULL DEFAULT '', last_reason TEXT NOT NULL DEFAULT '',
 updated REAL NOT NULL, last_tick REAL NOT NULL DEFAULT 0);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_mission_per_project ON missions(project_id)
 WHERE state NOT IN ('completed','cancelled','expired','exhausted');
CREATE TABLE IF NOT EXISTS mission_runs(
 run_id TEXT PRIMARY KEY REFERENCES runs(id), mission_id TEXT NOT NULL REFERENCES missions(id),
 ordinal INTEGER NOT NULL, created REAL NOT NULL, UNIQUE(mission_id,ordinal));
CREATE TABLE IF NOT EXISTS mission_days(
 mission_id TEXT NOT NULL, day TEXT NOT NULL, calls INTEGER NOT NULL DEFAULT 0,
 tokens INTEGER NOT NULL DEFAULT 0, usd REAL NOT NULL DEFAULT 0, PRIMARY KEY(mission_id,day));
CREATE TABLE IF NOT EXISTS mission_admissions(
 call_id TEXT PRIMARY KEY REFERENCES calls(id), mission_id TEXT NOT NULL, day TEXT NOT NULL,
 admitted REAL NOT NULL, tokens INTEGER NOT NULL, usd REAL NOT NULL,
 cost_rate REAL NOT NULL, settled INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS mission_alerts(
 id INTEGER PRIMARY KEY, mission_id TEXT, severity TEXT NOT NULL, code TEXT NOT NULL,
 message TEXT NOT NULL, created REAL NOT NULL, acknowledged INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS mission_network(
 id INTEGER PRIMARY KEY, mission_id TEXT NOT NULL, run_id TEXT NOT NULL,
 operation_id TEXT NOT NULL, tool TEXT NOT NULL, provider TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS mission_checkpoints(
 run_id TEXT PRIMARY KEY, mission_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
 created REAL NOT NULL, body TEXT NOT NULL);
"""
DEFAULT_POLICY = {
    'resource_mode':'bounded', 'allow_unlimited_usage':False, 'require_max_1m':False,
    'profiles':['demo'], 'reviewer':'', 'max_rounds':24, 'duration_hours':168,
    'interval_seconds':300, 'round_max_calls':20, 'round_max_tokens':500000,
    'round_max_seconds':3600, 'total_max_calls':200, 'total_max_tokens':5000000,
    'daily_max_calls':100, 'daily_max_tokens':2500000,
    'max_estimated_usd':None, 'max_retries':6, 'retry_base_seconds':30,
    'retry_max_seconds':1800, 'min_call_interval_seconds':3,
    'no_progress_rounds':3, 'allow_network':False, 'allow_live':False,
    'max_network_requests':200, 'allow_paid_search':False,
    'retry_unknown_billing':False, 'continue_after_round_budget':True,
    'options':{'search_mode':'off'}, 'allow_ctfy':False, 'allow_code_execution':False,
}
UNLIMITED_FIELDS={'max_rounds','duration_hours','total_max_calls','total_max_tokens','daily_max_calls','daily_max_tokens','max_network_requests','round_max_tokens'}

def exceeds(value, limit):
    return limit is not None and value > limit

def reached(value, limit):
    return limit is not None and value >= limit

def expired(mission, epoch):
    # deadline=0 is the explicit persisted representation of no expiry.
    return mission['deadline'] != 0 and epoch >= mission['deadline']

TERMINAL={'completed','cancelled','expired','exhausted'}
AUTORUN={'scheduled','running','retry_wait','cooldown'}
SAFE_TOOLS={'list_sources','search_sources','read_source','record_claim','update_plan',
            'list_files','read_file','finish_report','read_activity','list_claims','read_previous_report',
            'search_web','fetch_url','research_action'}
SAFE_RESEARCH={'help','bundle','hypothesis','observe_hypothesis','link','graph','request_search',
               'world_model','simulate','compare_prediction','skill','guidance','render_pdf_page'}
# Revising an existing shared model can invalidate evidence used by other runs; require a user.
TRANSIENT={'http_408','http_409','http_429','http_500','http_502','http_503','http_504','network','timeout'}
QUOTA_MARKERS=('insufficient_quota','billing_hard_limit','quota_exceeded','credit balance',
               'insufficient balance','payment required','余额不足','欠费')


def utc_day(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime('%Y-%m-%d')


def next_day(epoch):
    return (int(epoch)//86400+1)*86400+1


def bounded_float(value,name,lo,hi):
    if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value) or not lo<=value<=hi:
        raise AppError(f'{name} 必须是 {lo}—{hi} 的有限数字')
    return value


class Missions:
    def __init__(self, service, clock=None, rng=None):
        self.w=service; self.s=service.store
        self.clock=clock or time.time; self.rng=rng or random.SystemRandom()
        self.lock=threading.RLock(); self.stop_event=threading.Event(); self.thread=None
        self.started=self.clock(); self.last_success=self.started; self.last_maintenance=0.; self.last_backup=0.
        self.restart_requested=None
        self.runtime=self.w.directory/'runtime'; self.runtime.mkdir(parents=True,exist_ok=True)
        self.logger=logging.getLogger('aovs.missions.'+str(id(self)))
        self.logger.setLevel(logging.INFO); self.logger.propagate=False
        try:
            handler=RotatingFileHandler(self.runtime/'missions.log',maxBytes=2*1024*1024,backupCount=3,encoding='utf-8')
            self.logger.addHandler(handler)
            handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
            self._initialize()
        except BaseException as exc:
            try:self.close()
            except BaseException as cleanup_error:
                exc.add_note('托管组件清理失败：'+type(cleanup_error).__name__)
            raise

    def _initialize(self):
        with self.s.connect() as c:c.executescript(SCHEMA)
        self.s.missions=self
        self.s.authorize_call_tx=self.reserve_tx
        self.s.settle_mission_call_tx=self.settle_tx
        self.w.engine.missions=self
        settings_path=self.runtime/'settings.json'
        defaults={'min_free_bytes':512*1024*1024,'max_data_bytes':10*1024**3,
                  'backup_interval_seconds':21600,'backup_keep':3,'tick_seconds':3}
        if os.environ.get('AOVS_CONTAINER')=='1':
            defaults['max_data_bytes']=None # Disk-free protection remains; no arbitrary total-data quota.
            defaults['min_free_bytes']=1024**3
        if settings_path.exists():
            settings=json.loads(settings_path.read_text('utf-8'))
            if set(settings)-set(defaults):raise AppError('runtime/settings.json 含未知字段')
            defaults.update(settings)
        integer(defaults['min_free_bytes'],'min_free_bytes',64*1024*1024,10**12)
        if defaults['max_data_bytes'] is not None:integer(defaults['max_data_bytes'],'max_data_bytes',64*1024*1024,10**13)
        integer(defaults['backup_interval_seconds'],'backup_interval_seconds',300,604800)
        integer(defaults['backup_keep'],'backup_keep',1,30)
        integer(defaults['tick_seconds'],'tick_seconds',1,60)
        self.settings=defaults
        self.storage_ok=True; self.storage_reason=''; self.last_size=0
        with self.s.connect() as c:
            unfinished=c.execute("SELECT COUNT(*) FROM missions WHERE state IN ('running','retry_wait','cooldown','scheduled')").fetchone()[0]
        if unfinished:self.logger.info('Recovered %s bounded missions; no draft is auto-accepted.',unfinished)
        restore_marker=self.w.directory/'RESTORE_REQUIRES_REVIEW.json'
        if restore_marker.exists():
            # A backup can be restored while the original machine still runs. Fail closed.
            with self.s.transaction() as c:
                c.execute("UPDATE missions SET state='paused',last_reason='从备份恢复；先停止原实例并核对，再明确恢复原授权',updated=? WHERE state NOT IN ('completed','cancelled','expired','exhausted')",(self.clock(),))
            for project in self.s.projects():
                for ticket in self.s.objects(project['id'],'ticket'):
                    if ticket['status'] in {'scheduled','running','launching'}:
                        self.s.put_object(project['id'],'ticket',{**ticket['body'],'attention_reason':'restored backup; reconcile original instance first'},status='attention',oid=ticket['id'])
            self.alert(None,'warning','backup_restored','恢复副本已暂停自动调度，避免原机与副本重复计费；核对后明确恢复。')
            restore_marker.replace(self.runtime/'restore-import.json')


    def _decode(self,row):
        if row is None:raise AppError('托管任务不存在',404)
        v=dict(row);v['policy']=json.loads(v['policy']);return v

    def get(self,mid):
        with self.s.connect() as c:return self._decode(c.execute('SELECT * FROM missions WHERE id=?',(mid,)).fetchone())

    def for_run(self,rid):
        with self.s.connect() as c:
            row=c.execute('SELECT m.* FROM missions m JOIN mission_runs x ON x.mission_id=m.id WHERE x.run_id=?',(rid,)).fetchone()
        return self._decode(row) if row else None

    def list(self,pid=None):
        with self.s.connect() as c:
            rows=c.execute('SELECT * FROM missions'+(' WHERE project_id=?' if pid else '')+' ORDER BY created DESC', (pid,) if pid else ()).fetchall()
        return [self._decode(x) for x in rows]

    def create(self,pid,body):
        if set(body)-{'goal','policy'}:raise AppError('托管配置包含未知字段')
        goal=require_text(body.get('goal'),'研究目标',12000)
        raw=body.get('policy',{})
        if not isinstance(raw,dict) or set(raw)-set(DEFAULT_POLICY):raise AppError('托管策略包含未知字段')
        p={**copy.deepcopy(DEFAULT_POLICY),**copy.deepcopy(raw)}
        if p['resource_mode'] not in {'bounded','research_unlimited'}:raise AppError('resource_mode 无效')
        for k in ('allow_unlimited_usage','require_max_1m','allow_network','allow_live','allow_paid_search','retry_unknown_billing','continue_after_round_budget','allow_ctfy','allow_code_execution'):
            if type(p[k]) is not bool:raise AppError(k+' 必须为布尔值')
        if p['resource_mode']=='research_unlimited':
            if not p['allow_unlimited_usage']:raise AppError('取消累计额度必须明确 allow_unlimited_usage=true')
            for k in UNLIMITED_FIELDS:
                if k in raw and raw[k] is not None:raise AppError(k+'：无限研究模式须为null，有限额度请使用bounded模式')
                p[k]=None
            if p['max_estimated_usd'] is not None:raise AppError('无限研究模式的美元上限须为null')
            if not p['continue_after_round_budget']:raise AppError('无限研究模式必须允许跨工作单元继续')
        limits={'max_rounds':(1,1000),'duration_hours':(1,720),'interval_seconds':(1,2592000),
                'round_max_calls':(1,1000),'round_max_tokens':(4096,50000000),'round_max_seconds':(60,86400),
                'total_max_calls':(1,10000),'total_max_tokens':(4096,500000000),
                'daily_max_calls':(1,10000),'daily_max_tokens':(4096,500000000),'max_retries':(0,100),
                'retry_base_seconds':(1,3600),'retry_max_seconds':(1,86400),
                'min_call_interval_seconds':(0,300),'no_progress_rounds':(1,20),'max_network_requests':(0,10000)}
        for k,(lo,hi) in limits.items():
            if p[k] is None and p['resource_mode']=='research_unlimited' and k in UNLIMITED_FIELDS:continue
            integer(p[k],k,lo,hi)
        if p['retry_max_seconds']<p['retry_base_seconds']:raise AppError('退避上限小于初始退避')
        if p['max_estimated_usd'] is not None:bounded_float(p['max_estimated_usd'],'max_estimated_usd',0.001,100000)
        profiles=p['profiles']
        if not isinstance(profiles,list) or not 1<=len(profiles)<=6 or not all(isinstance(x,str) for x in profiles) or len(set(profiles))!=len(profiles):raise AppError('请选择1—6个不同模型配置')
        if not isinstance(p['reviewer'],str):raise AppError('reviewer 应为模型配置ID或空字符串')
        configs=[self.w.config.profile(x) for x in dict.fromkeys(profiles+([p['reviewer']] if p['reviewer'] else []))]
        if p['resource_mode']=='research_unlimited':
            if 'round_max_seconds' not in raw:p['round_max_seconds']=max(14400,max(c['timeout'] for c in configs)+60)
            if p['round_max_seconds']<max(c['timeout'] for c in configs)+60:raise AppError('工作单元时长必须大于模型请求超时至少60秒，不能截短max推理')
        for cfg in configs:
            if p['require_max_1m']:
                from .config import check_research_profile
                check_research_profile(cfg)
            if cfg['protocol']!='mock' and not p['allow_live']:raise AppError('真实接口托管会计费，必须明确设置 allow_live=true')
            if p['max_estimated_usd'] is not None and any(cfg.get(k) is None for k in ('input_price_per_million','output_price_per_million')):raise AppError('启用美元估算上限前须填写每个模型的输入/输出单价；未知费用不能当0')
        project=self.s.project(pid)
        if p['allow_paid_search'] and not p['allow_network']:raise AppError('付费检索授权要求同时允许联网')
        p['search_provider']=self.w.config.search_settings()[0]['provider']
        if p['allow_network'] and not project['allow_network']:raise AppError('请先由用户在项目设置授权联网',403)
        p['options']=validate_options(p['options'])
        allowed=p['options']['profile_allowlist']
        selected=set(x['id'] for x in configs)
        if allowed and not selected<=set(allowed):raise AppError('模型超出资料发送允许列表',403)
        # Once created, the set cannot silently expand through config, fallback or a tool.
        p['options']['profile_allowlist']=sorted(selected)
        for sid in p['options']['critical_sources']:self.s.source(pid,sid)
        p['profile_fingerprints']={c['id']:profile_fingerprint(c) for c in configs}
        p['project_revision']=project['revision']
        p['authority']='explicit_user_authorized_drafts' if (p['allow_ctfy'] or p['allow_code_execution']) else 'explicit_user_read_only_drafts'
        p['suite_revisions']={o['id']:o['revision'] for o in self.s.objects(pid,'acceptance_suite') if o['status']=='active'}
        p['completion_semantics']='archive_unaccepted_draft_never_accept'
        t=self.clock();mid=uid('M')
        with self.s.transaction() as c:
            old=c.execute("SELECT id FROM missions WHERE project_id=? AND state NOT IN ('completed','cancelled','expired','exhausted')",(pid,)).fetchone()
            if old:raise AppError('此项目已有未结束的托管任务；先暂停/取消并核对',409)
            if c.execute("SELECT id FROM runs WHERE project_id=? AND status IN ('queued','running','reviewing','pause_requested','awaiting_approval')",(pid,)).fetchone():raise AppError('项目仍有执行或审批，请先处理',409)
            c.execute('INSERT INTO missions(id,project_id,goal,state,policy,created,deadline,next_at,updated) VALUES(?,?,?,?,?,?,?,?,?)',
                      (mid,pid,goal,'scheduled',dumps(p),t,0 if p['duration_hours'] is None else t+p['duration_hours']*3600,t,t))
        self.alert(mid,'info','created','已授权'+('无累计额度研究' if p['resource_mode']=='research_unlimited' else '有界研究')+'；仅保存未确认草稿，保留权限与故障保护。')
        return self.get(mid)

    def alert(self,mid,severity,code,message):
        message=self.w.config.redact(str(message))[:2400]
        with self.s.transaction() as c:
            # One entry per state transition / repeated service failure window.
            old=c.execute('SELECT code,message,created FROM mission_alerts WHERE mission_id IS ? ORDER BY id DESC LIMIT 1',(mid,)).fetchone()
            if old and old['code']==code and old['message']==message and self.clock()-old['created']<300:return
            c.execute('INSERT INTO mission_alerts(mission_id,severity,code,message,created) VALUES(?,?,?,?,?)',(mid,severity,code,message,self.clock()))
        self.logger.log(logging.WARNING if severity=='warning' else logging.INFO,'%s %s %s',mid or 'service',code,message)

    def alerts(self,limit=100):
        with self.s.connect() as c:return [dict(x) for x in c.execute('SELECT * FROM mission_alerts ORDER BY id DESC LIMIT ?',(max(1,min(int(limit),500)),))]

    def _state(self,mid,state,reason='',next_at=None):
        with self.s.transaction() as c:
            if next_at is None:c.execute('UPDATE missions SET state=?,last_reason=?,updated=? WHERE id=?',(state,reason[:2400],self.clock(),mid))
            else:c.execute('UPDATE missions SET state=?,last_reason=?,updated=?,next_at=? WHERE id=?',(state,reason[:2400],self.clock(),next_at,mid))
        self.alert(mid,'warning' if state in {'attention','exhausted','expired'} else 'info',state,reason or state)

    def _live(self,rid):
        with self.w.engine.lock:
            f=self.w.engine.active.get(rid)
            return bool(f and not f.done())

    def action(self,mid,action):
        with self.lock:
            m=self.get(mid)
            if action not in {'pause','resume','cancel'}:raise AppError('托管操作无效')
            if m['state'] in TERMINAL:raise AppError('托管任务已结束；新授权需要新建任务',409)
            if action=='resume':
                if m['state'] not in {'paused','attention'}:raise AppError('只有暂停/待处理任务可人工恢复',409)
                self.validate_authority(m)
                if expired(m,self.clock()):raise AppError('原授权已过期，需要新建有界任务',409)
                if m['current_run']:
                    r=self.s.run(m['current_run'])
                    if self._live(r['id']):raise AppError('在途调用未结束',409)
                    if r['status']=='needs_reconciliation':
                        raise AppError('任务存在结果未知的外部操作；核对前不能恢复',409,'needs_reconciliation')
                    if r['status']=='awaiting_approval':raise AppError('必须先处理人工审批；托管不会自动批准',409)
                # Explicit resume does not renew budgets, deadline or retry allowance.
                with self.s.transaction() as c:c.execute('UPDATE missions SET no_progress=0 WHERE id=?',(mid,))
                self._state(mid,'scheduled','用户明确恢复；不重置累计预算、期限或自动重试计数',self.clock())
                return self.get(mid)
            self._state(mid,'cancelled' if action=='cancel' else 'paused','用户'+('取消' if action=='cancel' else '暂停'))
            if m['current_run']:
                r=self.s.run(m['current_run'])
                if r['status'] not in {'accepted','needs_review','stale','cancelled'}:
                    try:self.w.engine.pause(r['id'],action=='cancel')
                    except AppError:pass
            return self.get(mid)

    def validate_authority(self,m):
        p=m['policy'];project=self.s.project(m['project_id'])
        if p['allow_network'] and self.w.config.search_settings()[0]['provider']!=p.get('search_provider'):
            raise AppError('检索提供方已改变；不会隐式改用另一服务，请新建托管授权',409,'mission_authority')
        if project['revision']!=p['project_revision']:raise AppError('项目目标/权限/约束已经变化；旧托管授权失效，需新建任务',409,'mission_authority')
        for name,fp in p['profile_fingerprints'].items():
            if profile_fingerprint(self.w.config.profile(name))!=fp:raise AppError('模型配置已改变；不隐式迁移或增加能力，请新建托管授权',409,'mission_authority')
        suites={o['id']:o['revision'] for o in self.s.objects(m['project_id'],'acceptance_suite') if o['status']=='active'}
        if suites!=p['suite_revisions']:raise AppError('验收规则已变化；需要重新授权托管',409,'mission_authority')

    def guard_run(self,rid):
        m=self.for_run(rid)
        if not m:return
        if m['state']!='running':raise AppError('托管任务不在授权运行状态',409,'mission_stopped')
        if expired(m,self.clock()):raise AppError('托管授权期限已到',409,'mission_expired')
        if not self.storage_ok:raise AppError('存储保护停止新工作：'+self.storage_reason,409,'mission_storage')
        self.validate_authority(m)

    def _permission_denied(self,mid,rid,reason):
        # An engine guard can finish after a user stops the mission. Only the
        # running state may enter attention, and both writes share one transaction
        # so a later cancellation cannot be overwritten by a stale run update.
        with self.s.transaction() as c:
            changed=c.execute("UPDATE missions SET state='attention',last_reason=?,updated=? WHERE id=? AND state='running'",
                              (reason[:2400],self.clock(),mid)).rowcount
            if changed:
                c.execute("UPDATE runs SET status='paused',updated=? WHERE id=? AND status IN ('queued','running','reviewing','pause_requested')",(now(),rid))
        if changed:self.alert(mid,'warning','attention',reason)

    def guard_tool(self,rid,name,args):
        m=self.for_run(rid)
        if not m:return
        self.guard_run(rid)
        denied=name not in SAFE_TOOLS
        if name in {'search_web','fetch_url'} and not m['policy']['allow_network']:denied=True
        if name=='search_web' and self.w.config.search_settings()[0]['provider']=='tavily' and not m['policy'].get('allow_paid_search',False):denied=True
        if name=='research_action' and args.get('action') not in SAFE_RESEARCH:denied=True
        if name=='ctfy_action':denied=not m['policy'].get('allow_ctfy',False)
        if name=='ctfy_action' and args.get('action')=='champion':
            try:sub=json.loads(args.get('payload_json','{}'))
            except (ValueError,TypeError):sub={}
            if sub.get('action')=='solve' and not m['policy'].get('allow_live',False):denied=True
        if name=='run_python':denied=not m['policy'].get('allow_code_execution',False)
        if denied:
            self._permission_denied(m['id'],rid,'托管未授权的工具请求：'+str(name)+'；没有执行，也没有批准')
            raise AppError('此操作超出托管授权，已暂停等待用户；不要绕过',403,'mission_permission')

    def reserve_network(self,rid,opid,name):
        """Count actual attempted GET/search operations, including uncertain retries.

        This limit is NOT a currency cap for third-party search or network services.
        Cached operation returns never reach this hook. Redirects are bounded by fetch_public.
        """
        m=self.for_run(rid)
        if not m:return
        self.guard_run(rid)
        provider=self.w.config.search_settings()[0]['provider'] if name=='search_web' else 'public_get'
        with self.s.transaction() as c:
            # Serialize admission with pause/cancel, as model-call reservations do.
            # Passing the earlier guard is not permission to start a later request.
            row=c.execute('SELECT m.*,r.status AS run_status FROM missions m JOIN mission_runs x ON x.mission_id=m.id JOIN runs r ON r.id=x.run_id WHERE x.run_id=?',(rid,)).fetchone()
            m=self._decode(row);t=self.clock()
            if m['state']!='running' or m['run_status'] not in {'running','reviewing'}:raise AppError('托管任务已停止',409,'mission_stopped')
            if expired(m,t):raise AppError('托管授权期限已到',409,'mission_expired')
            if not self.storage_ok:raise AppError('存储保护停止新工作：'+self.storage_reason,409,'mission_storage')
            n=c.execute('SELECT COUNT(*) FROM mission_network WHERE mission_id=?',(m['id'],)).fetchone()[0]
            if reached(n,m['policy']['max_network_requests']):
                raise AppError('达到托管联网工具请求上限；不会自动增加额度',409,'mission_configuration')
            c.execute('INSERT INTO mission_network(mission_id,run_id,operation_id,tool,provider,created) VALUES(?,?,?,?,?,?)',
                      (m['id'],rid,opid,name,provider,t))

    def guard_review_action(self,rid,args):
        m=self.for_run(rid)
        if not m:return
        self.guard_run(rid)
        if args.get('action') not in {'finding','finish'}:
            self._permission_denied(m['id'],rid,'审查请求执行代码；只读托管不自动批准')
            raise AppError('审查请求超出只读托管授权',403,'mission_permission')

    def reserve_tx(self,c,rid,profile,reserved,cid):
        row=c.execute('SELECT m.* FROM missions m JOIN mission_runs x ON x.mission_id=m.id WHERE x.run_id=?',(rid,)).fetchone()
        if not row:return
        m=self._decode(row);p=m['policy'];t=self.clock();day=utc_day(t)
        if m['state']!='running' or expired(m,t):raise AppError('托管停止或到期',409,'mission_expired' if expired(m,t) else 'mission_stopped')
        if profile['id'] not in p['profile_fingerprints'] or profile_fingerprint(profile)!=p['profile_fingerprints'][profile['id']]:raise AppError('托管模型指纹不匹配',403,'mission_authority')
        d=c.execute('SELECT * FROM mission_days WHERE mission_id=? AND day=?',(m['id'],day)).fetchone()
        d=dict(d) if d else {'calls':0,'tokens':0,'usd':0.}
        price=max(profile.get('input_price_per_million') or 0,profile.get('output_price_per_million') or 0)/1e6
        cost=reserved*price
        if exceeds(m['calls']+1,p['total_max_calls']) or exceeds(m['reserved_tokens']+reserved,p['total_max_tokens']):raise AppError('跨轮次总调用/预算上限已到',409,'mission_budget')
        if p['max_estimated_usd'] is not None and m['reserved_usd']+cost>p['max_estimated_usd']+1e-12:raise AppError('达到用户填写单价下的美元保守估算上限',409,'mission_budget')
        if exceeds(reserved,p['daily_max_tokens']):raise AppError('单次请求预留大于日额度；等待不会解决，请调整配置',409,'mission_configuration')
        if exceeds(d['calls']+1,p['daily_max_calls']) or exceeds(d['tokens']+reserved,p['daily_max_tokens']):raise AppError('UTC日预算用尽；等待下一个UTC日，不重置总预算',409,'mission_daily')
        c.execute('UPDATE missions SET calls=calls+1,reserved_tokens=reserved_tokens+?,reserved_usd=reserved_usd+?,updated=? WHERE id=?',(reserved,cost,t,m['id']))
        c.execute('INSERT INTO mission_days VALUES(?,?,?,?,?) ON CONFLICT(mission_id,day) DO UPDATE SET calls=calls+1,tokens=tokens+excluded.tokens,usd=usd+excluded.usd',(m['id'],day,1,reserved,cost))
        # calls row is inserted before this hook, in the SAME transaction.
        c.execute('INSERT INTO mission_admissions VALUES(?,?,?,?,?,?,?,0)',(cid,m['id'],day,t,reserved,cost,price))

    def settle_tx(self,c,cid,input_tokens,output_tokens):
        row=c.execute('SELECT * FROM mission_admissions WHERE call_id=?',(cid,)).fetchone()
        if not row or row['settled']:return
        extra=max(0,(input_tokens+output_tokens)-row['tokens']) if input_tokens is not None and output_tokens is not None else 0
        if extra:
            c.execute('UPDATE missions SET reserved_tokens=reserved_tokens+?,reserved_usd=reserved_usd+? WHERE id=?',(extra,extra*row['cost_rate'],row['mission_id']))
            c.execute('UPDATE mission_days SET tokens=tokens+?,usd=usd+? WHERE mission_id=? AND day=?',(extra,extra*row['cost_rate'],row['mission_id'],row['day']))
        # No refunds: conservative reservations remain charged, including unknown requests.
        c.execute('UPDATE mission_admissions SET settled=1 WHERE call_id=?',(cid,))

    def pace(self,rid):
        m=self.for_run(rid)
        if not m:return
        with self.s.connect() as c:
            last=c.execute('SELECT MAX(admitted) FROM mission_admissions WHERE mission_id=?',(m['id'],)).fetchone()[0]
        if last is None:return
        delay=max(0,last+m['policy']['min_call_interval_seconds']-self.clock())
        until=time.monotonic()+min(delay,m['policy']['min_call_interval_seconds'])
        while time.monotonic()<until:
            if self.stop_event.wait(min(.2,max(0,until-time.monotonic()))):raise AppError('服务正在停止',409,'mission_stopped')
            self.guard_run(rid)
            if self.w.engine._halt(rid):raise AppError('运行已暂停',409,'stopped')

    def _launch(self,m):
        p=m['policy'];t=self.clock();pid=m['project_id'];rid=uid('R')
        previous=self.s.run(m['current_run']) if m['current_run'] else None
        with self.s.transaction() as c:
            current=self._decode(c.execute('SELECT * FROM missions WHERE id=?',(m['id'],)).fetchone())
            if current['state'] not in {'scheduled','running'}:return
            if c.execute("SELECT id FROM runs WHERE project_id=? AND status IN ('queued','running','reviewing','pause_requested','awaiting_approval')",(pid,)).fetchone():return
            ordinal=current['rounds']+1
            # Run, immutable policy attachment, mapping and launch state commit together.
            c.execute('''INSERT INTO runs(id,project_id,goal,status,profile_ids,reviewer_id,rotate_every,max_calls,max_budget,max_seconds,created,updated,plan,open_questions,checkpoint)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                      (rid,pid,m['goal'],'queued',dumps(p['profiles']),p['reviewer'],4,p['round_max_calls'],0 if p['round_max_tokens'] is None else p['round_max_tokens'],p['round_max_seconds'],now(),now(),
                       previous['plan'] if previous else '',previous['open_questions'] if previous else '',dumps({})))
            c.execute('INSERT INTO run_options VALUES(?,?)',(rid,dumps(p['options'])))
            c.execute('INSERT OR IGNORE INTO subscriptions VALUES(?,?,?)',(pid,rid,'evidence_changed'))
            c.execute('INSERT INTO mission_runs VALUES(?,?,?,?)',(rid,m['id'],ordinal,t))
            c.execute("UPDATE missions SET state='running',current_run=?,rounds=?,updated=?,retry_streak=0,last_reason='' WHERE id=?",(rid,ordinal,t,m['id']))
            self.s.event_tx(c,rid,'created',{'mission_id':m['id'],'round':ordinal,'goal':m['goal'],'authority':'read_only_draft'})
            if previous:
                self.s.event_tx(c,rid,'mission_handoff',{'previous_run':previous['id'],'report_status':previous['status'],'plan_preserved':True,'semantic_fidelity_proven':False})
        self.w.engine.start(rid)

    def context_packet(self,rid):
        m=self.for_run(rid)
        if not m:return None
        with self.s.connect() as c:
            rows=c.execute('SELECT x.run_id,x.ordinal,r.status,r.report_title FROM mission_runs x JOIN runs r ON r.id=x.run_id WHERE x.mission_id=? AND x.run_id<>? ORDER BY x.ordinal DESC LIMIT 5',(m['id'],rid)).fetchall()
        p=m['policy']
        # The authority text must match the granted policy: a stale read-only wording
        # makes the model refuse tools the mission was explicitly authorized to use.
        grants=[]
        if p.get('allow_ctfy'):grants.append('已授权 ctfy 平台操作（list/import/launch/status/reset/delete/submit，含提交 flag）')
        if p.get('allow_code_execution'):grants.append('已授权 run_python 沙箱执行代码（无网络、无服务密钥挂载、仅标准库）')
        authority=('只读资料与候选记录；'+('；'.join(grants)+'；' if grants else '')+
                   '不得写工作区/批准/发布/晋升技能。不要重复包装旧报告，优先未解决问题；无新证据应明确说明。')
        packet={'mission_id':m['id'],'round':m['rounds'],'deadline_utc':datetime.fromtimestamp(m['deadline'],timezone.utc).isoformat() if m['deadline'] else None,
                'authority':authority,
                'earlier_rounds':[dict(r) for r in rows], 'earlier_rounds_are_not_independent_evidence':True,
                'resource_mode':m['policy'].get('resource_mode','bounded'),
                'total_calls_remaining':None if m['policy']['total_max_calls'] is None else m['policy']['total_max_calls']-m['calls'],
                'network_allowed':m['policy']['allow_network']}
        if p.get('allow_ctfy'):
            # Survive context rebuilds: the authoritative solved list rides in every packet.
            solved=sorted({o['body'].get('challenge_id') for o in self.s.objects(m['project_id'],'ctfy_submission')
                           if (o['body'].get('response') or {}).get('correct') is True
                           and o['body'].get('fully_solved', True)})
            if solved:
                packet['ctfy_solved_challenges']=solved
        return packet

    def _checkpoint(self,m,r,kind):
        pid=m['project_id'];signature=digest(dumps({'sources':sorted(x['sha'] for x in self.s.sources(pid)),
                    'report':r['report'],'open_questions':r['open_questions']}))
        body={'run_id':r['id'],'kind':kind,'report':r['report'],'report_title':r['report_title'],
              'status_at_archive':r['status'],'review':r['review'],'plan':r['plan'],'open_questions':r['open_questions'],
              'report_dependencies':r['report_dependencies'],'verification':r['verification'],
              'calls':r['calls'],'accounted_tokens':r['accounted_tokens'],
              'semantic_accepted':False,'note':'自动保存的待核查研究草稿/部分进度，不等于人工接收或独立证明。'}
        with self.s.transaction() as c:
            existing=c.execute('SELECT run_id FROM mission_checkpoints WHERE run_id=?',(r['id'],)).fetchone()
            if not existing:
                ordinal=c.execute('SELECT ordinal FROM mission_runs WHERE run_id=?',(r['id'],)).fetchone()[0]
                c.execute('INSERT INTO mission_checkpoints VALUES(?,?,?,?,?)',(r['id'],m['id'],ordinal,self.clock(),dumps(body)))
                np=m['no_progress']+1 if signature==m['progress_signature'] else 0
                c.execute('UPDATE missions SET no_progress=?,progress_signature=?,retry_streak=0 WHERE id=?',(np,signature,m['id']))
                self.s.event_tx(c,r['id'],'draft_checkpoint',{'mission_id':m['id'],'kind':kind,'human_accepted':False})
        # Derived readable copy: DB is source of truth, atomic JSON survives interrupted writes.
        atomic_json(self.w.directory/'drafts'/m['id']/(r['id']+'.json'),body)
        return self.get(m['id'])

    def _last_error(self,rid):
        with self.s.connect() as c:
            row=c.execute("SELECT data FROM events WHERE run_id=? AND kind='error' ORDER BY id DESC LIMIT 1",(rid,)).fetchone()
        return json.loads(row['data']) if row else {'code':'internal','message':self.s.run(rid)['error']}

    def _retry(self,m,r,err):
        code=err.get('code','internal');p=m['policy'];msg=str(err.get('message',''))
        if code=='mission_daily':self._state(m['id'],'cooldown','UTC日预算已用尽',next_day(self.clock()));return
        if code=='mission_budget':self._state(m['id'],'exhausted','托管总预算已到');return
        if code=='mission_expired':self._state(m['id'],'expired','授权期限已到');return
        if any(x in msg.lower() for x in QUOTA_MARKERS):self._state(m['id'],'attention','配额/余额错误需要人工处理，不自动重试');return
        if code not in TRANSIENT and code!='recovered':self._state(m['id'],'attention',f'{code}: {msg}');return
        with self.s.connect() as c:
            has_unknown=c.execute("SELECT COUNT(*) FROM calls WHERE run_id=? AND status='unknown'",(r['id'],)).fetchone()[0]>0
        if (code in {'network','timeout','http_408'} or (code=='recovered' and has_unknown)) and not p['retry_unknown_billing']:
            self._state(m['id'],'attention','请求执行/计费可能未知；未授权可能重复计费的重试');return
        if (m['retry_streak'] if p.get('resource_mode')=='research_unlimited' else m['retry_count'])>=p['max_retries']:
            self._state(m['id'],'attention','已耗尽整个任务的自动重试次数，未重置预算');return
        retry_after=err.get('retry_after_seconds',0)
        try:retry_after=float(retry_after or 0)
        except (TypeError,ValueError):retry_after=0
        if not math.isfinite(retry_after) or retry_after<0:retry_after=0
        delay=min(p['retry_max_seconds'],p['retry_base_seconds']*(2**min(m['retry_streak'],16)))
        delay=max(delay,retry_after)+self.rng.uniform(0,max(1,delay*.15))
        if expired(m,self.clock()+delay):
            self._state(m['id'],'expired','重试等待时间超过授权截止');return
        with self.s.transaction() as c:c.execute('UPDATE missions SET retry_count=retry_count+1,retry_streak=retry_streak+1 WHERE id=?',(m['id'],))
        self._state(m['id'],'retry_wait','有界退避 '+code+'；所有失败与未知账单保留',self.clock()+delay)

    def _resume(self,m,r):
        if self._live(r['id']):return
        if r['status']=='needs_reconciliation':
            self._state(m['id'],'attention','存在结果未知的外部操作；核对前禁止自动恢复或重放');return
        # The mission guard never bypasses a pending or unknown approval.
        with self.s.connect() as c:
            unsafe=c.execute("SELECT id FROM approvals WHERE run_id=? AND status IN ('pending','executing','unknown')",(r['id'],)).fetchone()
            unknown=c.execute("SELECT COUNT(*) FROM calls WHERE run_id=? AND status='unknown'",(r['id'],)).fetchone()[0]
        if unsafe:self._state(m['id'],'attention','存在待审批/效果未知操作，禁止自动恢复');return
        if unknown and not m['policy']['retry_unknown_billing']:
            self._state(m['id'],'attention','存在未知远端账单；未授权重复可能计费的恢复');return
        cp=r['checkpoint']
        if r['status']=='error' and self._last_error(r['id']).get('code')=='mission_daily':pass
        self._state(m['id'],'running','从持久检查点继续；不重置调用或费用')
        if r['status']=='queued':self.w.engine.start(r['id'])
        else:self.w.engine.resume(r['id'])

    def _tick_one(self,m):
        t=self.clock();p=m['policy']
        if m['state'] not in AUTORUN:return
        if m['last_tick'] and t<m['last_tick']-300:self._state(m['id'],'attention','系统时钟明显回退，停止时间预算自动推进');return
        with self.s.transaction() as c:c.execute('UPDATE missions SET last_tick=? WHERE id=?',(t,m['id']))
        if expired(m,t):
            self._state(m['id'],'expired','授权期限已到');self._stop_active(m);return
        try:self.validate_authority(m)
        except AppError as exc:
            self._state(m['id'],'attention',str(exc));self._stop_active(m);return
        if not self.storage_ok:
            self._state(m['id'],'attention','存储保护：'+self.storage_reason);self._stop_active(m);return
        if t<m['next_at']:return
        if m['state'] in {'retry_wait','cooldown'}:
            if m['current_run']:
                waiting_run=self.s.run(m['current_run'])
                if waiting_run['status']=='needs_reconciliation':
                    self._state(m['id'],'attention','外部操作结果未知；核对前不会自动恢复或重放')
                elif waiting_run['status'] in {'needs_review','accepted','budget','stale'}:
                    self._state(m['id'],'scheduled','等待结束',t)
                else:self._resume(m,waiting_run)
            else:self._state(m['id'],'scheduled','等待结束',t)
            return
        if m['current_run']:
            r=self.s.run(m['current_run'])
            if self._live(r['id']):
                # Non-cooperative socket stalls are escalated to the process supervisor.
                with self.s.connect() as c:rows=c.execute("SELECT profile_id,created FROM calls WHERE run_id=? AND status='inflight'",(r['id'],)).fetchall()
                for call in rows:
                    age=t-datetime.fromisoformat(call['created'].replace('Z','+00:00')).timestamp()
                    if age>self.w.config.profile(call['profile_id'])['timeout']+120:
                        self._state(m['id'],'attention','在途请求超过配置超时与120秒余量；需进程重启并核对未知账单')
                        self._stop_active(m);self.restart_requested={'run_id':r['id'],'reason':'stalled_request'}
                return
            if r['status'] in {'running','reviewing','pause_requested'}:
                self.s.update_run(r['id'],status='interrupted');r=self.s.run(r['id'])
            with self.s.connect() as c:
                archived=c.execute('SELECT 1 FROM mission_checkpoints WHERE run_id=?',(r['id'],)).fetchone() is not None
            if r['status']=='stale' and archived and m['state']=='scheduled':
                # Archived drafts are historical, not accepted truth. New authorized rounds
                # must be able to read updated sources instead of deadlocking on the old draft.
                self.alert(m['id'],'info','archived_draft_stale','旧草稿依赖已变化；保留历史失效状态，新轮次重新读取，不自动恢复其正确性。')
            elif r['status'] in {'needs_review','accepted'} or (r['status']=='budget' and p['continue_after_round_budget']):
                kind='unaccepted_report' if r['report'] else 'partial_progress'
                fresh=self._checkpoint(m,r,kind)
                blockers=[o for o in self.s.objects(m['project_id'],'finding') if o['run_id']==r['id'] and o['status']=='open' and o['body'].get('severity')=='blocker']
                if blockers:
                    self._state(m['id'],'attention','草稿已保存，但有未处理的阻断性审查发现');return
                if r['report'] and p['options']['require_acceptance_suite']:
                    try:
                        with self.s.connect() as c:self.s._qualified_acceptance_tx(c,r)
                    except AppError as exc:
                        self._state(m['id'],'attention','草稿已保存，验收未满足：'+str(exc));return
                if fresh['no_progress']>=p['no_progress_rounds']:
                    self._state(m['id'],'attention','连续多轮未出现新的资料/报告/未决项；循环检测停止');return
                # Archive is idempotent. Repeated scheduler ticks cannot schedule duplicates.
                if m['state']=='running':
                    if reached(m['rounds'],p['max_rounds']):self._state(m['id'],'completed','已保存全部授权轮次；报告仍待人工核查');return
                    self._state(m['id'],'scheduled','上一轮已保存为待核查草稿/部分进度',t+p['interval_seconds']);return
            elif r['status']=='error':
                if m['state']=='scheduled':self._resume(m,r)  # explicit user resume after e.g. replacing an expired credential
                else:self._retry(m,r,self._last_error(r['id']))
                return
            elif r['status']=='interrupted':
                # Only read-only missions are eligible, and possibly billed retries need consent.
                if m['state']=='scheduled':self._resume(m,r)
                else:self._retry(m,r,{'code':'recovered','message':'进程中断'})
                return
            elif r['status']=='queued':self._resume(m,r);return
            elif r['status']=='paused':
                if m['state']=='scheduled':self._resume(m,r)
                else:self._state(m['id'],'paused','执行被用户暂停，不自动推翻')
                return
            elif r['status'] in {'cancelled','awaiting_approval','incomplete','blocked','stale','budget','needs_reconciliation'}:
                self._state(m['id'],'attention','需要处理执行状态：'+r['status']);return
        if reached(m['calls'],p['total_max_calls']) or reached(m['reserved_tokens'],p['total_max_tokens']) or (p['max_estimated_usd'] is not None and m['reserved_usd']>=p['max_estimated_usd']):
            self._state(m['id'],'exhausted','跨轮次累计预算已到');return
        if reached(m['rounds'],p['max_rounds']):self._state(m['id'],'completed','授权轮次已完成');return
        with self.s.connect() as c:
            d=c.execute('SELECT * FROM mission_days WHERE mission_id=? AND day=?',(m['id'],utc_day(t))).fetchone()
        if d and (reached(d['calls'],p['daily_max_calls']) or reached(d['tokens'],p['daily_max_tokens'])):
            self._state(m['id'],'cooldown','UTC日额度等待',next_day(t));return
        self._launch(m)

    def _stop_active(self,m):
        if m['current_run']:
            try:self.w.engine.pause(m['current_run'])
            except AppError:pass

    def tick(self):
        if not self.lock.acquire(blocking=False):return
        try:
            for m in self.list():
                if self.stop_event.is_set():return
                try:self._tick_one(m)
                except Exception as exc:
                    self._state(m['id'],'attention',self.w.config.redact(str(exc)))
            self.last_success=self.clock()
        finally:self.lock.release()

    def maintenance(self,force=False):
        t=self.clock()
        if not force and t-self.last_maintenance<60:return
        self.last_maintenance=t
        free=shutil.disk_usage(self.w.directory).free
        total=0
        for path in self.w.directory.rglob('*'):
            if path.is_file() and not path.is_symlink() and 'auto_backups' not in path.relative_to(self.w.directory).parts:
                try:total+=path.stat().st_size
                except OSError:pass
        self.last_size=total
        self.storage_ok=free>=self.settings['min_free_bytes'] and (self.settings['max_data_bytes'] is None or total<=self.settings['max_data_bytes'])
        self.storage_reason='' if self.storage_ok else f'空闲字节={free}，研究数据字节={total}；达到配置阈值'
        if not self.storage_ok:self.alert(None,'warning','storage',self.storage_reason)
        self.w.engine.prune_finished()
        # Prefer a fully idle moment, but fall back to between-model-calls: the SQLite
        # backup API is safe against concurrent writers and mission rounds never write
        # the workspace mid-call. A strictly-idle-only rule starves under continuous rounds.
        with self.w.engine.lock:
            busy=any(not f.done() for f in self.w.engine.active.values())
        if busy:
            with self.s.connect() as c:
                busy=(c.execute("SELECT COUNT(*) FROM calls WHERE status='inflight'").fetchone()[0]>0 or
                      c.execute("SELECT COUNT(*) FROM approvals WHERE status='executing'").fetchone()[0]>0)
        if self.storage_ok and not busy and (force or t-self.last_backup>=self.settings['backup_interval_seconds']):
            folder=self.w.directory/'auto_backups';folder.mkdir(exist_ok=True)
            candidates=sorted(folder.glob('aovs-auto-*.zip'))
            if not force and candidates and t-candidates[-1].stat().st_mtime<self.settings['backup_interval_seconds']:
                self.last_backup=t;return
            target=folder/('aovs-auto-'+datetime.fromtimestamp(t,timezone.utc).strftime('%Y%m%dT%H%M%S')+'.zip')
            # backup publishes and syncs the final file and directory. Do not
            # rename it again or prune older recovery points before that succeeds.
            with self.w.workspace.lock,self.s.lock:self.w.backup(target)
            self.last_backup=t
            for old in sorted(folder.glob('aovs-auto-*.zip'))[:-self.settings['backup_keep']]:old.unlink()
            self.alert(None,'info','backup','空闲点备份已保存；包含敏感资料，不含专用API密钥。')
        with self.s.connect() as c:c.execute('PRAGMA wal_checkpoint(PASSIVE)')

    def heartbeat(self):
        import os
        granted=any(m['policy'].get('allow_ctfy') or m['policy'].get('allow_code_execution') for m in self.list())
        body={'pid':os.getpid(),'updated_epoch':self.clock(),'scheduler_last_success':self.last_success,
              'storage_ok':self.storage_ok,'storage_reason':self.storage_reason,'data_bytes':self.last_size,
              'restart_requested':self.restart_requested,
              'mode':'authorized_tool_grants_drafts' if granted else 'read_only_research_or_bounded_drafts',
              'version':__version__}
        atomic_json(self.runtime/'heartbeat.json',body)
        return body

    def status(self):
        missions=self.list()
        for m in missions:
            with self.s.connect() as c:
                m['network_requests']=c.execute('SELECT COUNT(*) FROM mission_network WHERE mission_id=?',(m['id'],)).fetchone()[0]
                m['runs']=[dict(x) for x in c.execute('SELECT x.run_id,x.ordinal,r.status,r.calls,r.accounted_tokens FROM mission_runs x JOIN runs r ON r.id=x.run_id WHERE x.mission_id=? ORDER BY x.ordinal',(m['id'],))]
        return {'missions':missions,'alerts':self.alerts(),'settings':self.settings,
                'storage_ok':self.storage_ok,'data_bytes':self.last_size,'last_tick':self.last_success,
                'default_policy':DEFAULT_POLICY,'online':bool(self.thread and self.thread.is_alive()),
                'notice':'自动归档草稿≠接受结论；没有自动写入/代码执行/发布；机器关机或睡眠期间不执行。'}

    def start(self):
        if self.thread and self.thread.is_alive():return
        def loop():
            while not self.stop_event.is_set():
                try:
                    self.maintenance();self.tick();self.heartbeat()
                except Exception as exc:
                    self.logger.error('Unattended service error: %s',self.w.config.redact(str(exc)))
                    try:self.alert(None,'warning','service_error',self.w.config.redact(str(exc)))
                    except Exception:pass
                    # Do not falsely refresh health; external supervisor may restart a stuck worker.
                self.stop_event.wait(self.settings['tick_seconds'])
        self.thread=threading.Thread(target=loop,name='aovs-mission-scheduler',daemon=True);self.thread.start()

    def close(self):
        self.stop_event.set()
        if self.thread:self.thread.join()
        for h in list(self.logger.handlers):h.close();self.logger.removeHandler(h)
