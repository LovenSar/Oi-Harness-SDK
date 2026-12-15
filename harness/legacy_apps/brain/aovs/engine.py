from __future__ import annotations
from .counting import count_request, method as counting_method
import copy
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from .context import ContextBuilder,profile_fingerprint
from .providers import Adapter,build_request,tool_result_item
from .tools import Tools,SPECS
from .util import AppError,digest,dumps,integer,now,require_text,short_error,text_tokens,uid

ACTIVE={"queued","running","reviewing","pause_requested"}
RESUMABLE={"paused","interrupted","budget","error","incomplete","blocked"}

class Engine:
    def __init__(self,store,config,workspace,adapter=None,*,runtime_store=None,
                 runtime_mode="core"):
        if runtime_mode not in {"legacy","core"}:
            raise ValueError("runtime_mode must be legacy or core")
        if runtime_mode=="core" and runtime_store is None:
            raise ValueError("core runtime mode requires a durable runtime store")
        self.store,self.config,self.workspace=store,config,workspace
        self.adapter=adapter or Adapter()
        self.runtime_mode,self.runtime_store=runtime_mode,runtime_store
        self.context=ContextBuilder(store)
        self.tools=Tools(store,config,workspace)
        self.core_bridge=None
        if runtime_mode=="core":
            from .runtime_bridge import AOVSCoreBridge
            self.core_bridge=AOVSCoreBridge(store,runtime_store,config,workspace,self.adapter,self.tools)
        self.pool=ThreadPoolExecutor(max_workers=2,thread_name_prefix="aovs")
        self.lock=threading.RLock()
        self.active={};self.project_locks={};self.cancel_events={}
        self.closed=False
        from .controller import Scheduler
        from .branches import BranchExplorer
        from .reviewer import Reviewer
        self.scheduler=Scheduler(store,config)
        self.explorer=BranchExplorer(self)
        self.reviewer=Reviewer(self)
        self.running_clocks={}
        self.missions=None

    def create(self,pid: str,goal: str,profiles: list[str],reviewer: str = "",rotate_every: int = 4,
               max_calls: int = 20,max_budget: int = 400000,max_seconds: int = 7200,
               options: dict | None = None,request_id: str | None = None) -> dict:
        if not isinstance(profiles,list) or not 1<=len(profiles)<=6 or len(set(profiles))!=len(profiles):
            raise AppError("请选择1—6个不同模型；顺序用于阶段接力")
        for p in profiles:self.config.profile(p)
        if reviewer:self.config.profile(reviewer)
        integer(rotate_every,"轮换间隔",1,30)
        integer(max_calls,"调用上限",1,1000)
        integer(max_budget,"总预算",4096,50000000)
        integer(max_seconds,"运行秒数上限",60,86400)
        if options and options.get("policy_id"):
            selected=self.store.object(pid,options["policy_id"])
            if selected["kind"]!="policy" or selected["status"]!="active":raise AppError("策略尚未发布",409)
            options={**selected["body"]["options"],**options}
        from .research import validate_options
        options=validate_options(options)
        for sid in options['critical_sources']:self.store.source(pid,sid)
        allow=options['profile_allowlist']
        if allow and not (set(profiles)|({reviewer} if reviewer else set()))<=set(allow):raise AppError('选定模型不在资料发送允许列表内',403)
        created=True
        if request_id is not None:
            from .util import digest,dumps
            fingerprint=digest(dumps({
                "project_id":pid,"goal":goal,"profiles":profiles,"reviewer":reviewer,
                "rotate_every":rotate_every,"max_calls":max_calls,"max_budget":max_budget,
                "max_seconds":max_seconds,"options":options,
            }))
            r,created=self.store.create_run_idempotent(
                pid,goal,profiles,reviewer,rotate_every,max_calls,max_budget,max_seconds,
                request_id,fingerprint,
            )
        else:
            r=self.store.create_run(pid,goal,profiles,reviewer,rotate_every,max_calls,max_budget,max_seconds)
        if hasattr(self.store,"set_options"):
            if created or r["status"]=="queued":
                self.store.set_options(r["id"],options)
            self.store.subscribe(r["id"])
        if created or r["status"]=="queued":
            self.start(r["id"],idempotent=True)
        return self.store.run(r["id"])

    def start(self,rid: str,*,idempotent: bool = False) -> None:
        with self.lock:
            if self.closed:raise AppError("运行时正在关闭",409)
            future=self.active.get(rid)
            if future and not future.done():
                if idempotent:return
                raise AppError("该任务仍有活动调用，请等其返回或达到超时后再操作",409)
            self.active[rid]=self.pool.submit(self._worker,rid)

    def pause(self,rid: str,cancel: bool = False) -> None:
        # Serialize user control commands with resume/start before taking the
        # store lock, so a newer pause cannot be lost when both snapshots say paused.
        with self.lock:
            with self.store.transaction() as c:
                r=c.execute("SELECT status FROM runs WHERE id=?",(rid,)).fetchone()
                if not r:raise AppError("任务不存在",404)
                if r["status"]=="needs_reconciliation":
                    raise AppError("存在结果未知的外部操作；核对前不能取消或覆盖该状态",409,"needs_reconciliation")
                if r["status"] in {"accepted","needs_review","stale"} or (
                        r["status"]=="cancelled" and not cancel):
                    raise AppError("任务已结束；需要新建后续任务",409)
                already_cancelled = r["status"] == "cancelled"
                if not already_cancelled:
                    status="cancelled" if cancel else ("pause_requested" if r["status"] in ACTIVE else "paused")
                    c.execute("UPDATE runs SET status=?,updated=? WHERE id=?",(status,now(),rid))
                    event=self.cancel_events.get(rid)
                    if event:event.set()
                    if cancel:
                        c.execute("UPDATE approvals SET status='rejected',result=? WHERE run_id=? AND status='pending'",
                                  (dumps({'accepted':False,'error':'任务已取消'}),rid))
                    self.store.event_tx(c,rid,"cancel_requested" if cancel else "pause_requested",{"note":"不启动新工具；在途HTTP可能继续并计费，取消并非提供方退款或即时终止。"})
            if cancel and self.runtime_mode=="core":
                checkpoint=self.store.run(rid)["checkpoint"]
                self.core_bridge.receipt_committer.sync_pending_approvals(rid,checkpoint)

    def resume(self,rid: str,profile_id: str = "",note: str = "",max_calls=None,max_budget=None,max_seconds=None) -> dict:
        with self.lock:
            if self.closed:raise AppError("运行时正在关闭",409)
            future=self.active.get(rid)
            if future and not future.done():raise AppError("在途调用尚未返回，暂不能继续/切换",409)
            r=self.store.run(rid)
            self.sync_domain_outcomes(rid)
            if self.runtime_mode=="core":
                self.core_bridge.receipt_committer.sync_pending_reconciliations(
                    rid,r["checkpoint"],
                )
                self.core_bridge.receipt_committer.sync_pending_approvals(
                    rid,r["checkpoint"],
                )
                r=self.store.run(rid)
            if r["status"] not in RESUMABLE:raise AppError("当前状态不能继续；有待审批时先处理审批",409)
            fields={"status":"queued","error":""}
            cp=r["checkpoint"]
            events=[]
            if profile_id:
                self.config.profile(profile_id)
                allow=self.store.options(rid)['profile_allowlist']
                if allow and profile_id not in allow:raise AppError('新模型不在项目任务的资料发送允许列表中',403)
                # Complete pending local tools under the old provider's protocol before handoff.
                cp["requested_profile"]=profile_id
                fields["profile_ids"]=[profile_id]
                events.append(("handoff",{"from":cp.get("profile_id"),"to":profile_id,"explicit_user_authorization":True}))
            for name,val,low,high in [("max_calls",max_calls,1,1000),("max_budget",max_budget,4096,50000000),("max_seconds",max_seconds,60,86400)]:
                if val is not None:integer(val,name,low,high);fields[name]=val
            if note:
                if not isinstance(note,str) or len(note)>8000:raise AppError("补充要求不得超过8000字符")
                events.append(("user_note",{"text":note}))
                cp["force_rebuild"]=True
            if r["status"] in {"incomplete","blocked"}:cp["force_rebuild"]=True
            fields["checkpoint"]=cp
            encoded={key:dumps(value) if key in {'checkpoint','profile_ids'} else value for key,value in fields.items()}
            encoded['updated']=now()
            with self.store.transaction() as c:
                changed=c.execute('UPDATE runs SET '+','.join(f'{key}=?' for key in encoded)+' WHERE id=? AND status=?',
                                  (*encoded.values(),rid,r['status'])).rowcount
                if not changed:raise AppError('任务状态已变化；没有恢复，请刷新后核对',409,'stopped')
                for kind,data in events:self.store.event_tx(c,rid,kind,data)
            self.start(rid)
        return self.store.run(rid)

    def sync_domain_outcomes(self,rid: str) -> list[dict]:
        run=self.store.run(rid)
        checkpoint=run.get("checkpoint")
        if not isinstance(checkpoint,dict):
            raise AppError("研究任务检查点结构无效",409,"runtime_checkpoint_invalid")
        if checkpoint.get("runtime_mode")!="core-v1":return []
        if self.runtime_mode!="core" or self.core_bridge is None:
            raise AppError("此研究任务绑定共享运行时；同步领域结果需要以 core 模式打开",
                           409,"runtime_mode_mismatch")
        return self.core_bridge.outcome_sync.sync_run(rid)

    def recover_domain_outcomes(self) -> int:
        if self.runtime_mode!="core" or self.core_bridge is None:return 0
        run_ids=self.store.core_outcome_run_ids()
        for rid in run_ids:self.core_bridge.outcome_sync.sync_run(rid)
        return len(run_ids)

    def accept_report(self,rid: str) -> dict:
        run=self.store.run(rid)
        checkpoint=run.get("checkpoint")
        core_bound=(isinstance(checkpoint,dict) and
                    checkpoint.get("runtime_mode")=="core-v1")
        if core_bound:self.sync_domain_outcomes(rid)
        with self.workspace.lock:
            current=self.store.run(rid)
            if current["status"]!="accepted":self.store.accept_report(rid)
        if core_bound:self.sync_domain_outcomes(rid)
        return self.store.run(rid)

    def reconcile(self,rid: str,operation_id: str,outcome: str,evidence: str,confirmed: bool) -> dict:
        require_text(operation_id,"操作标识",300)
        require_text(evidence,"核对证据",8000)
        if confirmed is not True:raise AppError("必须明确确认核对结果")
        if not isinstance(outcome,str) or outcome not in {"completed","not_executed"}:raise AppError("核对结果无效")
        with self.lock:
            future=self.active.get(rid)
            if future and not future.done():
                raise AppError("运行器仍在收尾；请等待其退出后再核对",409,"needs_reconciliation")
            run=self.store.reconcile_operation(rid,operation_id,outcome,evidence,confirmed)
            if self.runtime_mode=="core":
                receipt=self.store.operation_snapshot(operation_id)
                if receipt is None:
                    raise AppError("研究操作核对回执无法读取",409,"runtime_ledger_mismatch")
                self.core_bridge.receipt_committer.acknowledge_reconciled_operation(rid,receipt)
                self.sync_domain_outcomes(rid)
            return self.store.run(rid)

    def _set_active_status(self,rid: str,status: str,error: str | None = None) -> bool:
        """Commit worker status only while it still owns an active run."""
        values={'status':status,'updated':now()}
        if error is not None:values['error']=error
        with self.store.transaction() as c:
            changed=c.execute('UPDATE runs SET '+','.join(f'{key}=?' for key in values)+
                              " WHERE id=? AND status IN ('queued','running','reviewing')",(*values.values(),rid)).rowcount
            if not changed:
                c.execute("UPDATE runs SET status='paused',updated=? WHERE id=? AND status='pause_requested'",(now(),rid))
        return bool(changed)

    def _halt(self,rid: str) -> bool:
        r=self.store.run(rid)
        if r["status"]=="pause_requested":
            with self.store.transaction() as c:
                c.execute("UPDATE runs SET status='paused',updated=? WHERE id=? AND status='pause_requested'",(now(),rid))
            return True
        return r["status"] not in {"running","reviewing","queued"}

    def _worker(self,rid: str) -> None:
        if self.store.run(rid)["checkpoint"].get("runtime_mode")=="legacy-v1":
            # 进行中的旧任务按原格式结束，不切换到 run 级 driver 编排。
            self._legacy_worker(rid)
            return
        if self.runtime_mode != "core":
            self._legacy_worker(rid)
            return
        from agent_runtime.task_driver import TaskDriver
        from .run_adapter import AOVSRunAdapter

        initial = self.store.run(rid)
        base_elapsed = initial["elapsed"]
        with self.lock:
            plock = self.project_locks.setdefault(
                initial["project_id"], threading.Lock())
        while not plock.acquire(timeout=.25):
            if self._halt(rid) or self.closed:
                return
        start = time.monotonic()
        try:
            if self._halt(rid):
                return
            cancel_event = threading.Event()
            with self.lock:
                self.cancel_events[rid] = cancel_event
            self.running_clocks[rid] = (base_elapsed, start)
            adapter = AOVSRunAdapter(self, rid, cancel_event=cancel_event)
            TaskDriver(self.runtime_store, adapter).run()
        except Exception as exc:
            code = exc.code if isinstance(exc, AppError) else 'internal'
            status = 'budget' if code == 'budget' else 'error'
            msg = self.config.redact(
                str(exc) if isinstance(exc, AppError) else short_error(exc))
            with self.store.transaction() as c:
                current = c.execute(
                    'SELECT status FROM runs WHERE id=?', (rid,)).fetchone()[0]
                if current in {'queued', 'running', 'reviewing'}:
                    c.execute(
                        'UPDATE runs SET status=?,error=?,updated=? WHERE id=?',
                        (status, msg, now(), rid))
                elif current == 'pause_requested':
                    c.execute(
                        "UPDATE runs SET status='paused',error=?,updated=? WHERE id=?",
                        (msg, now(), rid))
                self.store.event_tx(c, rid, 'error', {
                    'code': code, 'message': msg,
                    'retry_after_seconds': getattr(
                        exc, 'retry_after_seconds', None)})
        finally:
            self.store.update_run(
                rid, elapsed=base_elapsed + time.monotonic() - start)
            with self.store.transaction() as c:
                c.execute(
                    "UPDATE runs SET status='paused',updated=? "
                    "WHERE id=? AND status='pause_requested'",
                    (now(), rid))
            self.running_clocks.pop(rid, None)
            with self.lock:
                self.cancel_events.pop(rid, None)
            plock.release()

    def _legacy_worker(self,rid: str) -> None:
        start=time.monotonic();initial=self.store.run(rid);base_elapsed=initial["elapsed"]
        with self.lock:
            plock=self.project_locks.setdefault(initial["project_id"],threading.Lock())
        # One writer per project, two concurrent projects. Waiting is visible as queued.
        while not plock.acquire(timeout=.25):
            if self._halt(rid) or self.closed:return
        try:
            r=self.store.run(rid)
            if self._halt(rid):return
            if not self._set_active_status(rid,'running',error=''):return
            cancel_event=threading.Event()
            with self.lock:self.cancel_events[rid]=cancel_event
            start=time.monotonic()  # Queue waiting is not active execution time.
            self.running_clocks[rid]=(base_elapsed,start)
            while not self._halt(rid):
                r=self.store.run(rid)
                elapsed=base_elapsed+time.monotonic()-start
                self.store.update_run(rid,elapsed=elapsed)
                if elapsed>=r["max_seconds"]:raise AppError("达到累计运行时间预算；可调整上限后继续",409,"budget")
                cp=r["checkpoint"]
                if cp.get("runtime_mode")=="core-v1" and self.runtime_mode!="core":
                    raise AppError("此研究任务已绑定共享运行时；请以 --runtime core 恢复，拒绝切回旧循环",
                                   409,"runtime_mode_mismatch")
                if cp.get("phase")=="review" and r["report"]:
                    self._review(rid)
                    return
                if cp.get("pending"):
                    if (self.runtime_mode=="core" and
                            not cp["pending"].get("core_history_committed")):
                        if cp["pending"].get("next",0)!=0 or cp["pending"].get("results"):
                            raise AppError("共享运行时发现部分旧检查点；拒绝切回旧工具循环",409,
                                           "runtime_recovery_required")
                        profile=cp.get("profile")
                        if not isinstance(profile,dict):
                            raise AppError("共享运行时检查点缺少模型配置；拒绝重建旧请求",409,
                                           "runtime_checkpoint_invalid")
                        saved_result,_=self.core_bridge.run(
                            r,profile,cp,"",self._demo_source(r["project_id"]),cancel_event,
                            self._invoke,saved_response=True)
                        if saved_result.status.value=="persistence_error":
                            raise AppError(saved_result.error or "共享运行时保存失败",409,
                                           "runtime_persistence")
                        if saved_result.status.value=="cancelled" and self._halt(rid):return
                        cp=self.store.run(rid)["checkpoint"]
                    self._pending(rid,cp)
                    if self._halt(rid):return
                    r=self.store.run(rid);cp=r["checkpoint"]
                    if r["report"] and cp.pop("report_ready",False):
                        self.store.update_run(rid,checkpoint=cp)
                        self._review(rid)
                        return
                r=self.store.run(rid);cp=r["checkpoint"]
                self.store.drain_outbox(r["project_id"])
                p,decision=self.scheduler.choose(r)
                profile_id=p["id"]
                options=self.store.options(rid)
                if decision["action"] in {"recover","reframe","verify"}:cp["force_rebuild"]=True
                guidance="\n运行时本轮建议："+decision["action"]+"；可观察瓶颈："+decision["bottleneck"]+"。建议不是事实证明。"
                current_revision=self.store.project(r["project_id"])["revision"]
                need_rebuild=(not cp.get("history") or cp.get("force_rebuild") or cp.get("profile_id")!=profile_id
                             or cp.get("fingerprint")!=profile_fingerprint(p) or cp.get("project_revision")!=current_revision
                             or cp.get("epoch_steps",0)>=p["rebuild_every"])
                payload=None
                if not need_rebuild:
                    payload=build_request(p,cp["instructions"]+guidance,cp["history"],SPECS)
                    need_rebuild=count_request(p,payload)>p["input_budget"]
                if need_rebuild:
                    payload=None
                    old=cp.get("profile_id")
                    instructions,history,info=self.context.build(r,p,SPECS)
                    cp={"instructions":instructions,"history":history,"profile_id":profile_id,"protocol":p["protocol"],
                        "profile":p,"fingerprint":profile_fingerprint(p),"project_revision":info["project_revision"],
                        "epoch_steps":0,"epoch_id":uid("E"),
                        "runtime_mode":"core-v1" if self.runtime_mode=="core" else "legacy-v1"}
                    self.store.update_run(rid,checkpoint=cp)
                    self.store.event(rid,"context_built",{**info,"from_profile":old,"to_profile":profile_id,"epoch_id":cp["epoch_id"],
                        "note":"重建上下文；原始资料、事件与候选结论未删除。厂商续接字段不跨后端复制。"})
                if decision["signals"].get("search_recovery") or (
                        decision["action"]=="explore" and options["search_mode"]!="off"):
                    payload=None
                    mode=options["search_mode"] if options["search_mode"]!="adaptive" else "paired_probe"
                    request_id=decision["signals"].get("requested_search")
                    if decision["signals"].get("search_recovery"):
                        search_result=self.explorer.resume_request(rid,request_id)
                        if search_result.get("needs_reconciliation"):
                            self.store.require_reconciliation(
                                rid,f"search:{request_id}",
                                search_result.get("reason") or
                                "搜索请求结果未知；请核对后再继续，不会重放模型调用。")
                            return
                    else:
                        if request_id:
                            obj=self.store.object(r["project_id"],request_id);mode=obj["body"]["mode"]
                            self.store.put_object(r["project_id"],"search_request",obj["body"],rid,"processing",request_id)
                        search_result=self.explorer.run(rid,p,cp["instructions"],cp["history"],mode,request_id=request_id)
                        if request_id:
                            if search_result.get("skipped") or search_result.get("needs_reconciliation"):
                                self.store.require_reconciliation(
                                    rid,f"search:{request_id}",
                                    search_result.get("reason") or search_result.get("skipped") or
                                    "搜索请求结果未知；请核对后再继续，不会重放模型调用。")
                                return
                            saved=self.store.object(r["project_id"],request_id)
                            self.store.put_object(
                                r["project_id"],"search_request",
                                {**saved["body"],"result":search_result},rid,"completed",request_id)
                    chosen=search_result.get("selected_id")
                    if chosen:
                        candidate=self.store.object(r["project_id"],chosen)
                        cp["history"].append({"role":"user","content":"隔离候选建议（尚未验收；不得视为独立证据）："+candidate["body"]["content"][:12000]})
                    if count_request(p,build_request(p,cp["instructions"]+guidance,cp["history"],SPECS))>p["input_budget"]:
                        cp["instructions"],cp["history"],_=self.context.build(self.store.run(rid),p,SPECS)
                    self.store.update_run(rid,checkpoint=cp)
                # Action guidance is per-call, not a persistent global reflection.
                if payload is None:
                    payload=build_request(p,cp["instructions"]+guidance,cp["history"],SPECS)
                if self.runtime_mode=="core":
                    outcome,last_text=self.core_bridge.run(
                        r,p,cp,guidance,self._demo_source(r["project_id"]),cancel_event,
                        self._invoke)
                    if outcome.status.value in {"incomplete","blocked"}:
                        kind="incomplete_output" if outcome.status.value=="incomplete" else "blocked_output"
                        if kind=="incomplete_output":
                            self.store.event(rid,kind,{"text":last_text,"finish":"incomplete",
                                                       "tools_executed":False})
                            self._set_active_status(rid,"incomplete",error="输出或推理预算耗尽：未执行该响应的任何工具。调整模型输出预算后继续。")
                        else:
                            self.store.event(rid,kind,{"text":last_text})
                            self._set_active_status(rid,"blocked",error="提供方未完成该请求；请检查任务和返回说明。没有自动切换其他模型绕过限制。")
                        return
                    if outcome.status.value=="persistence_error":
                        raise AppError(outcome.error or "共享运行时保存失败",409,
                                       "runtime_persistence")
                    if outcome.status.value=="cancelled":
                        if self._halt(rid):return
                        raise AppError(outcome.error or "共享运行时已取消",409,"budget")
                    current_cp=self.store.run(rid)["checkpoint"]
                    if outcome.status.value in {"budget_exceeded","deadline_exceeded"} and (
                            current_cp.get("pending") and
                            not current_cp["pending"].get("core_history_committed")):
                        raise AppError(outcome.error or "共享运行预算已耗尽",409,"budget")
                    if (self.runtime_mode=="core" and current_cp.get("pending") and
                            not current_cp["pending"].get("core_history_committed")):
                        raise AppError("共享运行时检查点尚未提交结果；拒绝执行旧工具循环",409,
                                       "runtime_recovery_required")
                    if current_cp.get("pending"):
                        self._pending(rid,current_cp)
                    if self._halt(rid):return
                    current=self.store.run(rid);current_cp=current["checkpoint"]
                    if current_cp.pop("report_ready",False):
                        self.store.update_run(rid,checkpoint=current_cp)
                        self._review(rid);return
                    if outcome.status.value in {"budget_exceeded","deadline_exceeded"}:
                        raise AppError(outcome.error or "共享运行预算已耗尽",409,"budget")
                    if outcome.status.value=="needs_reconciliation":
                        if current["status"]!="needs_reconciliation":
                            raise AppError("共享运行时报告副作用未知，但AOVS核对账本未就绪",409,
                                           "runtime_reconciliation")
                        return
                    if outcome.status.value not in {"completed","empty","waiting_approval",
                                                     "max_turns"}:
                        raise AppError(outcome.error or "共享运行时未能完成本轮",502,
                                       outcome.error_kind or "runtime_error")
                    continue
                result=self._invoke(rid,p,payload,{"step":r["step"],"source":self._demo_source(r["project_id"])})
                if result.incomplete:
                    self.store.event(rid,"incomplete_output",{"text":result.text,"finish":result.finish,"tools_executed":False})
                    self._set_active_status(rid,'incomplete',error="输出或推理预算耗尽：未执行该响应的任何工具。调整模型输出预算后继续。")
                    return
                if result.blocked:
                    self.store.event(rid,"blocked_output",{"text":result.text})
                    self._set_active_status(rid,'blocked',error="提供方未完成该请求；请检查任务和返回说明。没有自动切换其他模型绕过限制。")
                    return
                if result.text:
                    self.store.event(rid,"assistant",{"text":result.text,"profile_id":profile_id})
                cp["pending"]={"items":result.native_items,"calls":result.calls,"text":result.text,"results":[],"next":0,"step":r["step"],"finish":result.finish}
                self.store.update_run(rid,checkpoint=cp)
                if self._halt(rid):return
                self._pending(rid,cp)
                r=self.store.run(rid);cp=r["checkpoint"]
                if self._halt(rid):return
                if cp.pop("report_ready",False):
                    self.store.update_run(rid,checkpoint=cp)
                    self._review(rid);return
        except Exception as exc:
            code=exc.code if isinstance(exc,AppError) else 'internal'
            status='budget' if code=='budget' else 'error'
            msg=self.config.redact(str(exc) if isinstance(exc,AppError) else short_error(exc))
            # Recovery must never pair this failure's run status with a previous
            # error event, which could authorize a retry with unknown billing.
            with self.store.transaction() as c:
                current=c.execute('SELECT status FROM runs WHERE id=?',(rid,)).fetchone()[0]
                if current in {'queued','running','reviewing'}:
                    c.execute('UPDATE runs SET status=?,error=?,updated=? WHERE id=?',(status,msg,now(),rid))
                elif current=='pause_requested':
                    c.execute("UPDATE runs SET status='paused',error=?,updated=? WHERE id=?",(msg,now(),rid))
                self.store.event_tx(c,rid,'error',{'code':code,'message':msg,
                    'retry_after_seconds':getattr(exc,'retry_after_seconds',None)})
        finally:
            self.store.update_run(rid,elapsed=base_elapsed+time.monotonic()-start)
            self.running_clocks.pop(rid,None)
            with self.lock:self.cancel_events.pop(rid,None)
            plock.release()

    def _demo_source(self,pid):
        sources=self.store.sources(pid)
        return self.store.source(pid,sources[0]["id"]) if sources else None

    def _invoke(self,rid: str,p: dict,payload: dict,meta: dict,*,cancel_event=None):
        if cancel_event is not None and cancel_event.is_set():
            raise AppError("模型请求已取消，尚未准入调用",409,"cancelled")
        if self._halt(rid):raise AppError("任务已暂停",409,"stopped")
        if self.missions:
            self.missions.guard_run(rid)
            self.missions.pace(rid)
        if rid in self.running_clocks:
            base,started=self.running_clocks[rid]
            elapsed=base+time.monotonic()-started
            self.store.update_run(rid,elapsed=elapsed)
            if elapsed>=self.store.run(rid)["max_seconds"]:raise AppError("累计时间预算已耗尽",409,"budget")
        mission=self.missions.for_run(rid) if self.missions else None
        if mission and mission['policy'].get('resource_mode')=='research_unlimited':
            current=self.store.run(rid)
            if current['max_seconds']-current['elapsed']<p['timeout']:
                raise AppError('为完整最高推理请求保留时间；保存本工作单元并在下一轮继续，不缩短模型超时',409,'budget')
        estimate=count_request(p,payload)
        if estimate>p["input_budget"]:raise AppError("完整请求超过输入预算；工具输出可能过大。重建上下文后重试。",409,"context")
        key=self.config.key(p)
        if p["protocol"]!="mock" and p["provider"]!="local" and not key:
            raise AppError("该模型未配置 API Key；尚未发出请求",400,"credential")
        if cancel_event is not None:
            import inspect
            try:
                parameters=inspect.signature(self.adapter.complete).parameters.values()
                supports_cancel=any(item.name=="cancel_event" or
                                    item.kind==inspect.Parameter.VAR_KEYWORD
                                    for item in parameters)
            except (TypeError,ValueError):supports_cancel=False
            if not supports_cancel:
                raise AppError("模型传输不支持运行取消；拒绝在共享内核中启动请求",409,
                               "invalid_request")
        reserve=estimate+p["max_output_tokens"]
        cid=self.store.reserve_call(rid,p,reserve,digest(dumps(payload)))
        start=time.monotonic()
        self.store.event(rid,"call_started",{"call_id":cid,"profile_id":p["id"],"model":p["model"],"protocol":p["protocol"],"input_proxy":estimate,"reserved":reserve,"count_method":counting_method(p),"effective_reasoning_effort":p["reasoning_effort"],"reasoning_policy":p.get("reasoning_policy","configured"),"context_window":p["context_window"],"max_output_tokens":p["max_output_tokens"]})
        try:
            # Respect remaining wall budget as far as a synchronous socket timeout permits.
            adjusted=copy.deepcopy(p)
            r=self.store.run(rid)
            adjusted["timeout"]=max(1,min(p["timeout"],int(r["max_seconds"]-r["elapsed"])))
            if self.missions:
                mission=self.missions.for_run(rid)
                if mission and mission["deadline"]:adjusted["timeout"]=max(1,min(adjusted["timeout"],int(mission["deadline"]-self.missions.clock())))
            result=(self.adapter.complete(adjusted,key,payload,meta) if cancel_event is None else
                    self.adapter.complete(adjusted,key,payload,meta,cancel_event=cancel_event))
            latency=time.monotonic()-start
            self.store.complete_call(cid,"received",result.input_tokens,result.output_tokens,latency,result.finish)
            in_price=p.get("input_price_per_million");out_price=p.get("output_price_per_million")
            known_cost=((result.input_tokens*in_price+result.output_tokens*out_price)/1000000) if in_price is not None and out_price is not None and result.input_tokens is not None and result.output_tokens is not None else None
            self.store.metric(rid,"model",latency,cost_usd=known_cost,request_bytes=len(dumps(payload).encode()),
                response_bytes=len(dumps({"text":result.text,"calls":result.calls,"items":result.native_items}).encode()),
                profile_id=p["id"],stage="review" if meta.get("review") else "selection" if meta.get("selection") else "branch" if meta.get("branch") else "main",
                input_tokens=result.input_tokens,output_tokens=result.output_tokens)
            self.store.event(rid,"call_finished",{"call_id":cid,"profile_id":p["id"],"latency_seconds":round(latency,3),"finish":result.finish,
               "input_tokens":result.input_tokens,"output_tokens":result.output_tokens,"usage_source":"provider" if result.input_tokens is not None else "reserved_proxy",
               "tool_count":len(result.calls),"mock":p["protocol"]=="mock"})
            return result
        except Exception as exc:
            error=self.config.redact(str(exc))
            self.store.complete_call(cid,"error_or_unknown",None,None,time.monotonic()-start,"error",error)
            self.store.metric(rid,'model',time.monotonic()-start,request_bytes=len(dumps(payload).encode()),
                              profile_id=p['id'],stage='failed_or_unknown',cost_unknown=True,error=error)
            # No hidden retry: an ambiguous request may already be billed.
            raise

    def _pending(self,rid: str,cp: dict) -> None:
        pending=cp.get("pending")
        if not pending:return
        if (self.runtime_mode=="core" and pending.get("runtime_core") and
                not pending.get("core_history_committed")):
            raise AppError("共享运行时检查点尚未提交结果；拒绝执行旧工具循环",409,
                           "runtime_recovery_required")
        r=self.store.run(rid)
        if self.store.project(r["project_id"])["revision"]!=cp["project_revision"]:
            self.store.event(rid,"pending_discarded",{"reason":"项目授权或约束变化；剩余工具未执行"})
            cp.pop("pending",None);cp["force_rebuild"]=True
            self.store.update_run(rid,checkpoint=cp);return
        calls=pending["calls"]
        # After an approval, refresh the returned tool result; don't pretend 'pending' is success.
        changed=False
        for item in pending["results"]:
            aid=item["result"].get("approval_id")
            if aid:
                with self.store.connect() as c:a=c.execute("SELECT status,result FROM approvals WHERE id=?",(aid,)).fetchone()
                if a and a["status"] not in {"pending","executing"}:
                    item["result"]={"approval_id":aid,"status":a["status"],"actual_result":json.loads(a["result"]) if a["result"] else {}}
                    changed=True;cp["force_rebuild"]=True
        if changed:pending["skip_remaining"]=True
        if pending.get("core_history_committed"):
            for item in pending["results"]:
                result=item["result"]
                if result.get("side_effect_unknown") or result.get("status")=="outcome_unknown":
                    opid=result.get("operation_id") or f"{rid}:{pending['step']}:{item['call_id']}"
                    self.store.require_reconciliation(rid,opid,result.get("error","工具结果未知"))
                    return
            if pending.get("next")!=len(calls) or len(pending.get("results",[]))!=len(calls):
                raise AppError("共享运行时工具结果与检查点调用数不一致；拒绝续跑",409,
                               "runtime_checkpoint_invalid")
            for item in pending["results"]:
                result=item["result"]
                if result.get("status")=="pending_user_approval":
                    self._set_active_status(rid,'awaiting_approval')
                    self.store.update_run(rid,checkpoint=cp)
                    return
                if result.get("submitted_for_human_review"):
                    pending["submitted"]=True
                    pending["skip_remaining"]=True
        while pending["next"]<len(calls):
            if self._halt(rid):self.store.update_run(rid,checkpoint=cp);return
            call=calls[pending["next"]]
            needs_reconciliation=False
            reconciliation_opid=f"{rid}:{pending['step']}:{call['id']}"
            try:
                args=json.loads(call["arguments"]) if isinstance(call["arguments"],str) else call["arguments"]
                if pending.get("skip_remaining"):
                    result={"error":"先前工具已提交报告或经过人工审批；本响应剩余操作未执行，请根据最新状态重新计划。"}
                else:
                    opid=f"{rid}:{pending['step']}:{call['id']}"
                    started=time.monotonic()
                    result=self.tools.execute(rid,call["name"],args,opid,cp["project_revision"])
                    self.store.metric(rid,"tool",time.monotonic()-started,request_bytes=len(dumps(args).encode()),response_bytes=len(dumps(result).encode()),tool=call["name"])
            except (AppError,ValueError,TypeError) as exc:
                result={"error":self.config.redact(str(exc)),"code":getattr(exc,"code","invalid_arguments")}
                if getattr(exc,"code","")=="needs_reconciliation":
                    result.update(status="outcome_unknown",side_effect_unknown=True)
                    needs_reconciliation=True
                    reconciliation_opid=getattr(exc,"operation_id",reconciliation_opid)
                if getattr(exc,"code","")=="stale":cp["force_rebuild"]=True
            pending["results"].append({"call_id":call["id"],"name":call["name"],"result":result})
            pending["next"]+=1
            self.store.event(rid,"tool_result",{"name":call["name"],"call_id":call["id"],"result":result})
            if result.get("submitted_for_human_review"):
                pending["submitted"]=True
                pending["skip_remaining"]=True
            self.store.update_run(rid,checkpoint=cp)
            if result.get("status")=="pending_user_approval":
                self._set_active_status(rid,'awaiting_approval')
                return
            if needs_reconciliation:
                self.store.require_reconciliation(rid,reconciliation_opid,result["error"])
                return
        if not pending.get("core_history_committed"):
            cp["history"].extend(pending["items"])
            for item in pending["results"]:
                cp["history"].append(tool_result_item(cp["protocol"],item["call_id"],item["result"]))
        if not calls:
            if pending["text"].strip():
                try:
                    self.store.submit_report(rid,"研究报告",pending["text"],cp["project_revision"])
                    pending["submitted"]=True
                except AppError as exc:
                    cp["history"].append({"role":"user","content":"报告引用校验失败，请修正后用finish_report提交："+str(exc)})
            else:
                cp["history"].append({"role":"user","content":"本次没有可见内容或工具动作。请使用工具继续或finish_report交付；不要声称已完成。"})
        for item in pending["results"]:
            if item["result"].get("image_handle"):
                from .vision import image_message
                message=image_message(self.store,r["project_id"],item["result"],cp["profile"])
                if message:
                    if count_request(cp["profile"],build_request(cp["profile"],cp["instructions"],cp["history"]+[message],SPECS))>cp["profile"]["input_budget"]:
                        self.store.event(rid,"vision_not_sent",{"reason":"图像保守预算超限","source_id":item["result"]["source_id"]})
                    else:
                        cp["history"].append(message)
                        self.store.event(rid,"vision_queued",{"source_id":item["result"]["source_id"],"page":item["result"]["page"],"semantic_verified":False})
        cp["epoch_steps"]=cp.get("epoch_steps",0)+1
        cp["report_ready"]=bool(pending.get("submitted"))
        if cp["report_ready"]:cp["phase"]="review"
        cp.pop("pending",None)
        self.store.update_run(rid,checkpoint=cp,step=pending["step"]+1)

    def _review(self,rid: str) -> None:
        self.reviewer.run(rid)

    def wait(self,rid: str,timeout: float = 30) -> dict:
        with self.lock:future=self.active.get(rid)
        if future:future.result(timeout=timeout)
        return self.store.run(rid)

    def prune_finished(self):
        """Bound in-memory Future retention; durable results stay in SQLite."""
        with self.lock:
            for rid in [rid for rid,f in self.active.items() if f.done()]:self.active.pop(rid,None)

    def shutdown(self):
        with self.lock:
            self.closed=True
            for rid,future in self.active.items():
                if not future.done():
                    try:self.pause(rid)
                    except AppError:pass
        self.pool.shutdown(wait=False,cancel_futures=True)
