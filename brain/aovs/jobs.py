"""Local durable, bounded research tickets. No automatic approval or cost-limit bypass.

A crash during task creation is ambiguous: the ticket is stopped for human
reconciliation, not blindly relaunched. Each repeat waits for previous acceptance.
"""
from __future__ import annotations
import logging,threading,time
from datetime import datetime,timezone,timedelta
from .research import validate_options
from .util import AppError,integer,now,require_text,uid

class Tickets:
    def __init__(self,service):
        self.w=service;self.s=service.store;self.lock=threading.Lock();self.stop_event=threading.Event();self.thread=None
        self.last_error='';self.last_success=None
        # A prior launch may have created a run before persisting its ID.
        for p in self.s.projects():
            for t in self.s.objects(p['id'],'ticket'):
                if t['status']=='launching':self.s.put_object(p['id'],'ticket',{**t['body'],'recovery_note':'启动结果未知，请检查任务列表；没有自动重放'},status='attention',oid=t['id'])
    def create(self,pid,b):
        require_text(b.get('goal'),'任务目标',12000)
        profiles=b.get('profiles');reviewer=b.get('reviewer','')
        if not isinstance(profiles,list) or not 1<=len(profiles)<=6:raise AppError('请选择1—6个模型配置')
        for x in profiles:self.w.config.profile(x)
        if reviewer:self.w.config.profile(reviewer)
        count=integer(b.get('repeats',1),'执行次数',1,1000);interval=integer(b.get('interval_seconds',3600),'间隔秒',60,86400*30)
        max_calls=integer(b.get('max_calls',20),'调用上限',1,1000);max_budget=integer(b.get('max_budget',400000),'账本预算',4096,50000000)
        due=b.get('not_before',now())
        try:datetime.fromisoformat(due.replace('Z','+00:00'))
        except (ValueError,AttributeError):raise AppError('not_before 应为带时区的ISO时间')
        parsed=datetime.fromisoformat(due.replace('Z','+00:00'))
        if parsed.tzinfo is None:raise AppError('时间必须包含时区')
        due=parsed.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        body={'goal':b['goal'],'profiles':profiles,'reviewer':reviewer,'remaining':count,'interval_seconds':interval,'not_before':due,
            'options':validate_options(b.get('options')),'max_calls':max_calls,'max_budget':max_budget,'runs':[],
            'authority':'explicit_local_user','repeat_gate':'previous_run_accepted','autoresume_ambiguous':False}
        return self.s.put_object(pid,'ticket',body,status='scheduled')
    def cancel(self,pid,tid):
        # Serialize with claim/create/link so cancellation cannot be overwritten
        # by a snapshot read before it, or discard the ID of a submitted run.
        with self.lock:
            t=self.s.object(pid,tid)
            if t['kind']!='ticket':raise AppError('不是研究任务单')
            # Cancelling the schedule does not cancel an already submitted run.
            return self.s.put_object(pid,'ticket',t['body'],status='cancelled',oid=tid)

    def _record_error(self,exc,tid=None):
        self.last_error=self.w.config.redact(str(exc))[:2000]
        logging.getLogger(__name__).error('Ticket scheduler error%s: %s',
            ' ('+tid+')' if tid else '',self.last_error)

    def _tick_one(self,pid,t):
        b=t['body'];status=t['status']
        if status=='running':
            r=self.s.run(b['runs'][-1])
            if r['status']=='accepted':
                b['remaining']-=1;b['not_before']=(datetime.now(timezone.utc)+timedelta(seconds=b['interval_seconds'])).strftime('%Y-%m-%dT%H:%M:%SZ')
                self.s.put_object(pid,'ticket',b,status='completed' if b['remaining']==0 else 'scheduled',oid=t['id'])
            elif r['status'] in {'error','budget','blocked','incomplete','cancelled','stale','interrupted','needs_reconciliation'}:
                self.s.put_object(pid,'ticket',{**b,'attention_reason':r['status']},status='attention',oid=t['id'])
            return
        if status!='scheduled' or b['not_before']>now():return
        self.s.put_object(pid,'ticket',{**b,'launch_nonce':uid('launch_')},status='launching',oid=t['id'])
        r=self.w.engine.create(pid,b['goal'],b['profiles'],b['reviewer'],max_calls=b['max_calls'],max_budget=b['max_budget'],options=b['options'])
        b['runs'].append(r['id']);self.s.put_object(pid,'ticket',b,status='running',oid=t['id'])
        self.s.event(r['id'],'ticket_assignment',{'ticket_id':t['id'],'remaining':b['remaining']})

    def tick(self):
        if not self.lock.acquire(blocking=False):return
        try:
            failed=False
            for p in self.s.projects():
                for t in self.s.objects(p['id'],'ticket'):
                    if self.stop_event.is_set():return
                    try:
                        self._tick_one(p['id'],t)
                    except Exception as exc:
                        failed=True;self._record_error(exc,t['id'])
                        try:
                            self.s.put_object(p['id'],'ticket',{**t['body'],'attention_reason':self.last_error},status='attention',oid=t['id'])
                        except Exception as persist_exc:
                            # A broken ticket must not starve unrelated schedules,
                            # even when its diagnostic state cannot be persisted.
                            self._record_error(persist_exc,t['id'])
            if not failed:
                self.last_error='';self.last_success=time.time()
        finally:self.lock.release()
    def start(self):
        if self.thread and self.thread.is_alive():return
        def loop():
            while not self.stop_event.wait(3):
                try:self.tick()
                except Exception as exc:self._record_error(exc)
        self.thread=threading.Thread(target=loop,name='aovs-ticket-worker',daemon=True);self.thread.start()
    def close(self):
        self.stop_event.set()
        if self.thread:self.thread.join(timeout=5)
