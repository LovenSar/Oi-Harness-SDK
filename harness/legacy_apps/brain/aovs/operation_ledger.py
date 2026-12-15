"""Authoritative operation receipts and reconciliation for AOVS tools."""
from __future__ import annotations

import json

from .util import AppError, digest, dumps, now, require_text


class OperationLedgerMixin:
    """Keep side-effect identity, results, and human reconciliation together."""

    def operation(self,opid: str,rid: str,name: str,args: dict) -> dict | None:
        h=digest(dumps(args))
        with self.transaction() as c:
            row=c.execute("SELECT * FROM operations WHERE id=?",(opid,)).fetchone()
            if row:
                if row["run_id"]!=rid or row["args_hash"] != h or row["name"]!=name:
                    raise AppError("操作标识属于另一任务或参数不同",409)
                if row["status"] in {"done","reconciled"}:return json.loads(row["result"])
                error=AppError("此前操作的副作用结果未知；核对完成前不会重放",409,"needs_reconciliation")
                error.operation_id=opid
                error.operation_name=name
                raise error
            c.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?)",(opid,rid,name,h,"started","",now()))
        return None

    def operation_snapshot(self,opid: str) -> dict | None:
        """Read the authoritative research operation receipt for runtime recovery."""
        with self.connect() as c:
            row=c.execute("SELECT id,run_id,name,args_hash,status,result FROM operations WHERE id=?",
                          (opid,)).fetchone()
        if row is None:return None
        try:result=json.loads(row["result"]) if row["result"] else {}
        except (TypeError,ValueError) as exc:
            raise AppError("研究操作账本结果损坏；停止共享运行恢复",409,
                           "runtime_ledger_mismatch") from exc
        if not isinstance(result,dict):
            raise AppError("研究操作账本结果格式无效；停止共享运行恢复",409,
                           "runtime_ledger_mismatch")
        return {"operation_id":row["id"],"run_id":row["run_id"],"name":row["name"],
                "args_hash":row["args_hash"],"status":row["status"],"result":result}

    def operation_arguments(self,rid: str,opid: str) -> dict:
        """Read the original argument order from the durable pending response."""
        run=self.run(rid)
        match=self._operation_call(run["checkpoint"],rid,opid)
        if not match:
            raise AppError("研究检查点中找不到对应操作参数",409,
                           "runtime_ledger_mismatch")
        _stage,_pending,_index,call=match
        try:
            arguments=(json.loads(call["arguments"])
                       if isinstance(call.get("arguments"),str)
                       else call.get("arguments"))
        except (KeyError,TypeError,ValueError) as exc:
            raise AppError("研究操作参数损坏",409,"runtime_ledger_mismatch") from exc
        if not isinstance(arguments,dict):
            raise AppError("研究操作参数不是对象",409,"runtime_ledger_mismatch")
        with self.connect() as c:
            row=c.execute("SELECT run_id,name,args_hash FROM operations WHERE id=?",
                          (opid,)).fetchone()
        if row and (row["run_id"]!=rid or row["name"]!=call.get("name") or
                    row["args_hash"]!=digest(dumps(arguments))):
            raise AppError("研究操作参数与原始调用不一致",409,
                           "runtime_ledger_mismatch")
        return arguments

    def record_runtime_unknown(self,rid: str,opid: str,name: str,args: dict,
                               error: str) -> dict:
        """Make a missing domain receipt reconcilable before any later model call."""
        args_hash=digest(dumps(args))
        message=error[:1000] or "共享调用已提交，但研究操作回执缺失。"
        result=dumps({"status":"outcome_unknown","error":message,
                      "side_effect_unknown":True})
        with self.transaction() as c:
            run=c.execute("SELECT status FROM runs WHERE id=?",(rid,)).fetchone()
            if run is None:raise AppError("任务不存在",404)
            operation=c.execute("SELECT run_id,name,args_hash,status FROM operations WHERE id=?",
                                (opid,)).fetchone()
            if operation is None:
                c.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?)",
                          (opid,rid,name,args_hash,"unknown",result,now()))
            else:
                if (operation["run_id"]!=rid or operation["name"]!=name or
                        operation["args_hash"]!=args_hash):
                    raise AppError("共享调用与研究操作账本身份冲突；停止恢复",409,
                                   "runtime_ledger_mismatch")
                if operation["status"]=="started":
                    c.execute("UPDATE operations SET status='unknown',result=? WHERE id=?",
                              (result,opid))
            if run["status"]!="needs_reconciliation":
                changed=c.execute("UPDATE runs SET status='needs_reconciliation',error=?,"
                                  "accepted_at='',updated=? WHERE id=? AND status IN "
                                  "('queued','running','reviewing','pause_requested')",
                                  (message,now(),rid)).rowcount
                if changed!=1:
                    raise AppError("任务状态已变化；无法登记共享账本差异",409,
                                   "runtime_ledger_mismatch")
                self.event_tx(c,rid,"needs_reconciliation",{
                    "operation_id":opid,"message":message,
                    "note":"共享运行账本缺少对应研究操作回执；已停止后续调用并开放人工核对。",
                })
        snapshot=self.operation_snapshot(opid)
        if snapshot is None:
            raise AppError("无法读取刚登记的研究操作回执",409,"runtime_ledger_mismatch")
        return snapshot

    def quarantine_runtime_operation(self,rid: str,opid: str,name: str,args: dict,
                                     error: str) -> None:
        """Block replay when a shared-runtime receipt disagrees with AOVS state."""
        args_hash=digest(dumps(args))
        message=error[:1000] or "共享运行与研究账本不一致；需要核对。"
        with self.transaction() as c:
            run=c.execute("SELECT status FROM runs WHERE id=?",(rid,)).fetchone()
            if not run:raise AppError("任务不存在",404)
            if run["status"] not in {
                "queued","running","reviewing","pause_requested","needs_reconciliation",
            }:
                raise AppError("任务状态已变化；无法隔离账本分叉",409,
                               "runtime_ledger_mismatch")
            operation=c.execute(
                "SELECT run_id,name,args_hash,status,result FROM operations WHERE id=?",
                (opid,),
            ).fetchone()
            previous_status="missing"
            binding_matches=False
            previous_result_hash=""
            if operation is None:
                c.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?)",
                          (opid,rid,name,args_hash,"unknown",dumps({
                              "status":"outcome_unknown","side_effect_unknown":True,
                              "error":message,"reason":"runtime_ledger_mismatch",
                          }),now()))
            else:
                previous_status=operation["status"]
                binding_matches=(operation["run_id"]==rid and
                                 operation["name"]==name and
                                 operation["args_hash"]==args_hash)
                previous_result_hash=digest(operation["result"] or "")
                if previous_status not in {"started","unknown","done","reconciled"}:
                    raise AppError("研究操作账本状态无效；无法隔离",409,
                                   "runtime_ledger_mismatch")
                if operation["run_id"]==rid:
                    previous_result=operation["result"] or ""
                    try:
                        prior_payload=json.loads(previous_result)
                        if (isinstance(prior_payload,dict) and
                                prior_payload.get("reason")=="runtime_ledger_mismatch" and
                                isinstance(prior_payload.get("previous_result_json"),str)):
                            previous_result=prior_payload["previous_result_json"]
                    except (TypeError,ValueError):
                        pass
                    preserved={
                        "status":"outcome_unknown","side_effect_unknown":True,
                        "error":message,"reason":"runtime_ledger_mismatch",
                        "previous_status":previous_status,
                        "previous_result_json":previous_result,
                        "previous_result_sha256":digest(previous_result),
                    }
                    c.execute("UPDATE operations SET status='unknown',result=? WHERE id=?",
                              (dumps(preserved),opid))
            c.execute("UPDATE runs SET status='needs_reconciliation',error=?,accepted_at='',updated=? "
                      "WHERE id=?",
                      (message,now(),rid))
            self.event_tx(c,rid,"needs_reconciliation",{
                "operation_id":opid,"name":name,"message":message,
                "reason":"runtime_ledger_mismatch",
                "previous_operation_status":previous_status,
                "previous_result_sha256":previous_result_hash,
                "operation_binding_matches":binding_matches,
                "note":"共享运行回执与研究状态不一致；操作已隔离，续跑前必须核对。",
            })

    @staticmethod
    def _operation_call(cp: dict,rid: str,opid: str):
        if not isinstance(cp,dict):return None
        pending=cp.get("pending")
        calls=pending.get("calls",[]) if isinstance(pending,dict) else []
        for index,call in enumerate(calls if isinstance(calls,list) else []):
            if not isinstance(call,dict):continue
            expected=f"{rid}:{pending.get('step',0)}:{call.get('id','')}"
            if expected==opid:return "main",pending,index,call
        review_state=cp.get("review_state")
        review=review_state.get("pending") if isinstance(review_state,dict) else None
        review_calls=review.get("calls",[]) if isinstance(review,dict) else []
        turn=review_state.get("turn",0) if isinstance(review_state,dict) else 0
        for index,call in enumerate(review_calls if isinstance(review_calls,list) else []):
            if not isinstance(call,dict):continue
            expected=f"{rid}:review:{turn}:{call.get('id','')}"
            if expected==opid:return "review",review,index,call
        return None

    def reconciliation_details(self,rid: str) -> list[dict]:
        run=self.run(rid)
        if run["status"]!="needs_reconciliation":return []
        cp=run["checkpoint"]
        with self.connect() as c:
            rows=c.execute("SELECT id,name,args_hash,status,result FROM operations WHERE run_id=? AND status IN ('started','unknown') ORDER BY created,id",(rid,)).fetchall()
        result=[]
        for row in rows:
            item={"operation_id":row["id"],"name":row["name"],"status":row["status"],"matched":False}
            match=self._operation_call(cp,rid,row["id"])
            if match:
                stage,pending,index,call=match
                try:args=json.loads(call["arguments"]) if isinstance(call["arguments"],str) else call["arguments"]
                except (KeyError,TypeError,ValueError):args=None
                if isinstance(args,dict) and digest(dumps(args))==row["args_hash"] and call.get("name")==row["name"]:
                    try:operation_result=json.loads(row["result"]) if row["result"] else {}
                    except (TypeError,ValueError):operation_result={}
                    item.update(matched=True,stage=stage,call_id=call.get("id"),arguments=args,
                                error=operation_result.get("error","") if isinstance(operation_result,dict) else "")
            result.append(item)
        return result

    def reconcile_operation(self,rid: str,opid: str,outcome: str,evidence: str,confirmed: bool) -> dict:
        if not isinstance(outcome,str) or outcome not in {"completed","not_executed"}:
            raise AppError("核对结果必须是 completed 或 not_executed")
        if confirmed is not True:raise AppError("必须明确确认核对结果")
        require_text(evidence,"核对证据",8000)
        with self.transaction() as c:
            run=c.execute("SELECT status,checkpoint FROM runs WHERE id=?",(rid,)).fetchone()
            if not run:raise AppError("任务不存在",404)
            operation=c.execute("SELECT name,args_hash,status,result FROM operations WHERE id=? AND run_id=?",(opid,rid)).fetchone()
            if operation and operation["status"]=="reconciled":
                try:saved=json.loads(operation["result"])
                except (TypeError,ValueError) as exc:
                    raise AppError("已保存的核对回执损坏",409,"invalid_checkpoint") from exc
                if (not isinstance(saved,dict) or saved.get("human_reconciliation") is not True or
                        saved.get("human_reported_outcome")!=outcome or
                        saved.get("evidence")!=evidence.strip()):
                    raise AppError("操作已用不同核对结果处理",409,"reconciliation_conflict")
                return self.run(rid)
            if run["status"]!="needs_reconciliation":raise AppError("任务当前不需要核对",409)
            if not operation or operation["status"] not in {"started","unknown"}:
                raise AppError("操作不存在或已经处理",409)
            cp=json.loads(run["checkpoint"]);match=self._operation_call(cp,rid,opid)
            if not match:raise AppError("检查点中找不到该操作对应的工具调用；任务继续保持停止",409,"unmatched_operation")
            stage,pending,index,call=match
            try:args=json.loads(call["arguments"]) if isinstance(call["arguments"],str) else call["arguments"]
            except (KeyError,TypeError,ValueError) as exc:raise AppError("检查点中的工具参数损坏；任务继续保持停止",409,"invalid_checkpoint") from exc
            if not isinstance(args,dict) or call.get("name")!=operation["name"] or digest(dumps(args))!=operation["args_hash"]:
                raise AppError("操作参数与检查点不匹配；任务继续保持停止",409,"operation_mismatch")
            calls=pending.get("calls",[]);results=pending.get("results",[])
            if (not isinstance(calls,list) or not isinstance(results,list) or index>=len(calls) or
                    len(results)>index+1 or any(not isinstance(item,dict) for item in results)):
                raise AppError("待执行批次与检查点位置不一致；任务继续保持停止",409,"invalid_checkpoint")
            if stage=="main":
                next_index=pending.get("next")
                if type(next_index) is not int or next_index not in {index,index+1} or len(results)!=next_index:
                    raise AppError("待执行调用序号不连续；任务继续保持停止",409,"invalid_checkpoint")
                if len(results)==index+1:
                    current=results[index]
                    current_result=current.get("result")
                    if (current.get("call_id")!=call.get("id") or not isinstance(current_result,dict) or
                            not (current_result.get("status")=="outcome_unknown" or
                                 current_result.get("side_effect_unknown") is True)):
                        raise AppError("检查点已有非未知调用结果；拒绝覆盖",409,"invalid_checkpoint")
            else:
                if len(results) not in {index,index+1}:
                    raise AppError("审查调用结果序号不连续；任务继续保持停止",409,"invalid_checkpoint")
                if len(results)==index+1:
                    current=results[index]
                    if not (current.get("status")=="outcome_unknown" or current.get("side_effect_unknown") is True):
                        raise AppError("审查检查点已有非未知调用结果；拒绝覆盖",409,"invalid_checkpoint")
            human_result={"status":"human_reconciled","human_reconciliation":True,
                          "human_reported_outcome":outcome,"evidence":evidence.strip(),
                          "authoritative_receipt":False,"side_effect_unknown":False,
                          "note":"这是本地用户记录的核对结论，不是系统验证的外部回执。"}
            if stage=="main":
                entry={"call_id":call["id"],"name":call["name"],"result":human_result}
                if len(results)==index:results.append(entry)
                else:results[index]=entry
                for tail in calls[index+1:]:
                    results.append({"call_id":tail["id"],"name":tail["name"],"result":{
                        "error":"此前的外部操作经过人工核对；本批剩余调用未执行，请重新规划。",
                        "code":"batch_aborted","not_executed":True}})
                pending["results"]=results;pending["next"]=len(calls)
            else:
                if len(results)==index:results.append(human_result)
                else:results[index]=human_result
                for _ in calls[index+1:]:
                    results.append({"skipped":"此前的外部操作待核对；本批剩余审查调用未执行，请重新审查。",
                                    "code":"batch_aborted","not_executed":True})
                pending["results"]=results
            aborted_calls=[{"call_id":tail.get("id"),"name":tail.get("name")}
                           for tail in calls[index+1:index+33]]
            reconciled=json.dumps(human_result,ensure_ascii=False,separators=(",",":"))
            changed=c.execute("UPDATE operations SET status='reconciled',result=? WHERE id=? AND status IN ('started','unknown')",
                              (reconciled,opid)).rowcount
            if changed!=1:raise AppError("操作状态已变化；请重新载入任务",409)
            unresolved=c.execute("SELECT COUNT(*) FROM operations WHERE run_id=? AND status IN ('started','unknown')",(rid,)).fetchone()[0]
            status="needs_reconciliation" if unresolved else "paused"
            error="仍有其他未核对操作；继续执行已禁止。" if unresolved else ""
            run_changed=c.execute("UPDATE runs SET status=?,checkpoint=?,error=?,updated=? WHERE id=? AND status='needs_reconciliation'",
                                  (status,dumps(cp),error,now(),rid)).rowcount
            if run_changed!=1:raise AppError("任务状态已变化；请重新载入后核对",409)
            self.event_tx(c,rid,"operation_reconciled",{
                "operation_id":opid,"name":operation["name"],"stage":stage,
                "human_reported_outcome":outcome,"evidence":evidence.strip(),
                "authoritative_receipt":False,"remaining_operations":unresolved,
                "aborted_call_count":len(calls)-index-1,"aborted_calls":aborted_calls,
                "aborted_calls_truncated":len(calls)-index-1>len(aborted_calls),
                "note":"人工核对只更新账本和检查点，不重放副作用；后续工具请求已中止。",
            })
        return self.run(rid)

    def finish_operation(self,opid: str,result: dict) -> None:
        with self.transaction() as c:
            changed=c.execute("UPDATE operations SET status='done',result=? WHERE id=? AND status='started'",
                              (dumps(result),opid)).rowcount
            if changed!=1:raise AppError("操作账本状态已变化；结果需要核对",409,"needs_reconciliation")

    def mark_operation_unknown(self,opid: str,error: str) -> bool:
        result={"status":"outcome_unknown","error":error,"side_effect_unknown":True}
        with self.transaction() as c:
            changed=c.execute("UPDATE operations SET status='unknown',result=? WHERE id=? AND status='started'",
                              (dumps(result),opid)).rowcount
        return changed==1

    def require_reconciliation(self,rid: str,opid: str,error: str) -> None:
        with self.transaction() as c:
            run=c.execute("SELECT status FROM runs WHERE id=?",(rid,)).fetchone()
            if not run:raise AppError("任务不存在",404)
            if run["status"]!="needs_reconciliation":
                message=error[:1000] or "操作副作用结果未知；需要人工核对。"
                c.execute("UPDATE runs SET status='needs_reconciliation',error=?,accepted_at='',updated=? WHERE id=?",
                          (message,now(),rid))
                self.event_tx(c,rid,"needs_reconciliation",{
                    "operation_id":opid,"message":message,
                    "note":"副作用结果未知；不会自动重放后续操作。",
                })
