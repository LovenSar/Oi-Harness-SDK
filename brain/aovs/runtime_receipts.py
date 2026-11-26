"""Verify and commit AOVS domain receipts against the shared runtime journal."""
from __future__ import annotations

from copy import deepcopy
import json
import sqlite3
from typing import Any, Mapping

from agent_runtime.storage_common import RuntimeStoreError

from .providers import tool_result_item
from .util import AppError, digest, dumps


class AOVSRuntimeReceiptCommitter:
    """Bind each AOVS operation to the exact durable shared-runtime result."""

    def __init__(self, domain_store: Any, runtime_store: Any):
        self.domain_store = domain_store
        self.runtime_store = runtime_store

    def _response_bindings(self, pending: Mapping[str, Any], run_result: Any):
        results_by_id = {result.call_id: result for result in run_result.tool_results}
        calls_by_id = {call.id: call for call in run_result.tool_calls}
        bindings = self.runtime_store.domain_operation_bindings(run_result.run_id)
        invocations = self.runtime_store.list_tool_invocations(run_result.run_id)
        if (not isinstance(bindings, list) or not isinstance(invocations, list) or
                any(not isinstance(item, Mapping) for item in bindings + invocations)):
            raise AppError("共享运行持久调用记录结构无效",409,
                           "runtime_ledger_mismatch")
        binding_ids = [item.get("call_id") for item in bindings]
        invocation_ids = [item.get("call_id") for item in invocations]
        if any(not isinstance(call_id, str) or not call_id.strip()
               for call_id in binding_ids + invocation_ids):
            raise AppError("共享运行持久调用标识无效",409,
                           "runtime_ledger_mismatch")
        bindings_by_id = {item["call_id"]: item for item in bindings}
        invocations_by_id = {item["call_id"]: item for item in invocations}
        pending_calls = pending.get("calls", [])
        if (not isinstance(pending_calls, list) or
                any(not isinstance(call, Mapping) for call in pending_calls)):
            raise AppError("AOVS检查点中的工具调用列表无效", 409,
                           "runtime_checkpoint_invalid")
        pending_ids = [call.get("id") for call in pending_calls]
        if any(not isinstance(call_id, str) or not call_id.strip()
               for call_id in pending_ids):
            raise AppError("AOVS检查点中的调用标识无效",409,
                           "runtime_checkpoint_invalid")
        pending_by_id = {call["id"]: call for call in pending_calls}
        runtime_ids = [call.id for call in run_result.tool_calls]
        result_ids = [result.call_id for result in run_result.tool_results]
        if (pending_ids != runtime_ids or runtime_ids != result_ids or
                runtime_ids != invocation_ids or len(set(runtime_ids)) != len(runtime_ids)):
            raise AppError("AOVS检查点与共享调用账本的调用顺序不一致",409,
                           "runtime_ledger_mismatch")
        if (set(binding_ids) != set(runtime_ids) or
                len(set(binding_ids)) != len(binding_ids) or
                set(bindings_by_id) != set(runtime_ids) or
                set(invocations_by_id) != set(runtime_ids) or
                len(bindings_by_id) != len(bindings) or
                len(invocations_by_id) != len(invocations)):
            raise AppError("AOVS共享运行缺少完整的领域操作绑定",409,
                           "runtime_ledger_mismatch")
        for ordinal, call_id in enumerate(runtime_ids):
            pending_call = pending_by_id[call_id]
            runtime_call = calls_by_id[call_id]
            result = results_by_id[call_id]
            binding = bindings_by_id[call_id]
            invocation = invocations_by_id[call_id]
            if (runtime_call.ordinal != ordinal or
                    invocation.get("ordinal") != ordinal or
                    binding.get("run_id") != run_result.run_id):
                raise AppError("AOVS共享调用顺序与持久运行账本不一致",409,
                               "runtime_ledger_mismatch")
            try:
                pending_arguments = (json.loads(pending_call["arguments"])
                                     if isinstance(pending_call.get("arguments"), str)
                                     else pending_call.get("arguments"))
            except (TypeError, ValueError) as exc:
                raise AppError("AOVS检查点中的工具参数损坏",409,
                               "runtime_checkpoint_invalid") from exc
            if not isinstance(pending_arguments, dict):
                raise AppError("AOVS检查点中的工具参数不是对象",409,
                               "runtime_checkpoint_invalid")
            runtime_arguments = runtime_call.arguments
            ledger_arguments = invocation.get("arguments")
            if (runtime_call.name != pending_call.get("name") or
                    invocation.get("name") != pending_call.get("name") or
                    result.name != pending_call.get("name") or
                    not isinstance(runtime_arguments, Mapping) or
                    not isinstance(ledger_arguments, Mapping)):
                raise AppError("AOVS检查点、共享调用及持久调用身份不一致",409,
                               "runtime_ledger_mismatch")
            try:
                def canonical(value):
                    return json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                                      sort_keys=True, allow_nan=False)

                arguments_match = (
                    canonical(dict(runtime_arguments)) == canonical(pending_arguments) and
                    canonical(dict(ledger_arguments)) == canonical(pending_arguments)
                )
            except (TypeError, ValueError) as exc:
                raise AppError("AOVS共享调用参数不能按协议编码",409,
                               "runtime_ledger_mismatch") from exc
            if not arguments_match:
                raise AppError("AOVS检查点、共享调用及持久参数不一致",409,
                               "runtime_ledger_mismatch")
            if result.side_effect_unknown:
                expected_state = "unknown_result_committed"
            elif (result.status in {"approval_required", "blocked", "rejected", "not_started"}
                  or (result.status == "cancelled" and result.error == "not started")):
                expected_state = "not_started_result_committed"
            else:
                expected_state = "result_committed"
            expected_result = result.to_payload()
            if (binding.get("state") != expected_state or
                    invocation.get("state") != expected_state):
                raise AppError("共享调用的领域绑定与持久状态不一致",409,
                               "runtime_ledger_mismatch")
            if invocation.get("result") != expected_result:
                raise AppError("共享调用的内存结果与已提交账本不一致",409,
                               "runtime_ledger_mismatch")
        return pending_calls, results_by_id, calls_by_id, bindings_by_id

    def _operation_receipt(self, rid: str, pending: Mapping[str, Any], call: Mapping[str, Any],
                           result: Any, runtime_call: Any, binding: Mapping[str, Any]):
        call_id = str(call.get("id") or "")
        call_name = str(call.get("name") or "")
        operation_id = f"{rid}:{pending.get('step', 0)}:{call_id}"
        if (runtime_call is None or runtime_call.name != call_name or
                runtime_call.domain != "research" or
                runtime_call.domain_operation_id != operation_id or
                binding.get("name") != call_name or binding.get("domain") != "research" or
                binding.get("operation_id") != operation_id):
            raise AppError("AOVS调用与共享账本的领域操作标识不一致",409,
                           "runtime_ledger_mismatch")
        try:
            arguments = (json.loads(call["arguments"])
                         if isinstance(call.get("arguments"), str)
                         else call.get("arguments"))
        except (TypeError,ValueError) as exc:
            raise AppError("AOVS检查点中的工具参数损坏",409,
                           "runtime_checkpoint_invalid") from exc
        if not isinstance(arguments,dict):
            raise AppError("AOVS检查点中的工具参数不是对象",409,
                           "runtime_checkpoint_invalid")
        receipt = self.domain_store.operation_snapshot(operation_id)
        domain_unknown = False
        if receipt is None:
            if (binding["state"] != "not_started_result_committed" or
                    result.side_effect_unknown):
                receipt = self.domain_store.record_runtime_unknown(
                    rid, operation_id, call_name, arguments,
                    "共享运行账本已有工具结果，但AOVS操作回执缺失。",
                )
                domain_unknown = True
        else:
            if (receipt["run_id"] != rid or receipt["name"] != call_name or
                    receipt["args_hash"] != digest(dumps(arguments))):
                raise AppError("共享调用与AOVS领域操作账本身份不匹配",409,
                               "runtime_ledger_mismatch")
            if receipt["status"] not in {"started", "unknown", "done", "reconciled"}:
                raise AppError("AOVS操作账本包含不支持的状态",409,
                               "runtime_ledger_mismatch")
            if receipt["status"] in {"started", "unknown"}:
                if receipt["status"] == "started":
                    self.domain_store.mark_operation_unknown(
                        operation_id, "共享运行结束时AOVS操作账本仍处于未完成状态。",
                    )
                    receipt = self.domain_store.operation_snapshot(operation_id)
                    if receipt is None:
                        raise AppError("AOVS未知操作回执无法重新读取",409,
                                       "runtime_ledger_mismatch")
                domain_unknown = True
        return operation_id, receipt, domain_unknown

    def _record_domain_receipt(self, domain_run_id: str, operation_id: str,
                               receipt: Mapping[str, Any] | None,
                               receipt_status: str) -> None:
        try:
            arguments = self.domain_store.operation_arguments(domain_run_id, operation_id)
        except AppError:
            raise
        except (sqlite3.DatabaseError, OSError, ValueError) as exc:
            raise AppError("研究检查点中的操作参数无法读取",409,
                           "runtime_ledger_mismatch") from exc
        args_hash = digest(dumps(arguments))
        if receipt is None:
            payload = None
        else:
            if receipt.get("args_hash") != args_hash:
                raise AppError("研究回执参数摘要与原始调用不一致",409,
                               "runtime_ledger_mismatch")
            payload = {
                "domain": "research", "operation_id": operation_id,
                "status": receipt_status, "domain_run_id": receipt.get("run_id", ""),
                "name": receipt.get("name", ""),
                "args_sha256": receipt.get("args_hash", ""),
                "result": receipt.get("result", {}),
            }
        try:
            invocations = self.runtime_store.domain_operation_invocations(
                "research", operation_id,
            )
            if not invocations:
                raise AppError("共享运行账本中找不到对应的研究调用",409,
                               "runtime_ledger_mismatch")
            for invocation in invocations:
                if (invocation.get("domain") != "research" or
                        invocation.get("operation_id") != operation_id or
                        not isinstance(invocation.get("arguments"), Mapping) or
                        not isinstance(invocation.get("result"), Mapping)):
                    raise AppError("共享运行账本中的研究调用绑定无效",409,
                                   "runtime_ledger_mismatch")
                runtime_arguments = json.dumps(
                    dict(invocation["arguments"]), ensure_ascii=False,
                    separators=(",", ":"), sort_keys=True, allow_nan=False,
                )
                domain_arguments = json.dumps(
                    arguments, ensure_ascii=False, separators=(",", ":"),
                    sort_keys=True, allow_nan=False,
                )
                if (receipt is not None and
                        invocation.get("name") != receipt.get("name")):
                    raise AppError("研究回执工具名称与共享调用不一致",409,
                                   "runtime_ledger_mismatch")
                if runtime_arguments != domain_arguments:
                    raise AppError("研究检查点参数与共享调用参数不一致",409,
                                   "runtime_ledger_mismatch")
                if receipt is not None and (
                        receipt.get("args_hash") != args_hash):
                    raise AppError("研究回执与共享调用参数不一致",409,
                                   "runtime_ledger_mismatch")
                receipt_value = payload if payload is not None else {
                    "domain": "research", "operation_id": operation_id,
                    "status": receipt_status, "name": invocation["name"],
                    "args_sha256": args_hash,
                    "runtime_result_sha256": digest(dumps(dict(invocation["result"]))),
                }
                head = self.runtime_store.domain_receipt_head(
                    invocation["run_id"], invocation["call_id"],
                )
                supersedes = ""
                if (head and head.get("receipt_sha256") and
                        receipt_status == "reconciled"):
                    supersedes = head["receipt_sha256"]
                self.runtime_store.record_domain_receipt(
                    invocation["session_id"], invocation["run_id"],
                    invocation["call_id"], "research", operation_id,
                    receipt_status, receipt_value, supersedes_sha256=supersedes,
                )
        except AppError:
            raise
        except (RuntimeStoreError, sqlite3.DatabaseError, OSError, ValueError) as exc:
            code = ("runtime_reconciliation_sync" if receipt_status == "reconciled"
                    else "runtime_receipt_ack")
            message = ("共享运行账本的人工核对记录未同步；可安全重试。"
                       if receipt_status == "reconciled" else
                       "共享运行账本未能确认研究操作回执；任务已停止，可安全恢复。")
            raise AppError(message, 409, code) from exc

    def acknowledge_reconciled_operation(self, domain_run_id: str,
                                         receipt: Mapping[str, Any]) -> None:
        result = receipt.get("result") if isinstance(receipt, Mapping) else None
        if (not isinstance(receipt, Mapping) or receipt.get("status") != "reconciled" or
                not isinstance(receipt.get("operation_id"), str) or
                not isinstance(result, Mapping) or
                result.get("human_reconciliation") is not True or
                result.get("human_reported_outcome") not in {"completed", "not_executed"} or
                not isinstance(result.get("evidence"), str) or
                not result["evidence"].strip()):
            raise AppError("研究人工核对回执结构无效",409,"runtime_ledger_mismatch")
        self._record_domain_receipt(
            domain_run_id, receipt["operation_id"], receipt, "reconciled",
        )

    def sync_pending_reconciliations(self, domain_run_id: str,
                                    checkpoint: Mapping[str, Any]) -> None:
        if not isinstance(checkpoint, Mapping):
            raise AppError("AOVS恢复检查点结构无效；停止续跑",409,
                           "runtime_checkpoint_invalid")
        operation_ids = set()
        pending = checkpoint.get("pending")
        if isinstance(pending, Mapping):
            step = pending.get("step", 0)
            calls = pending.get("calls", [])
            results = pending.get("results", [])
            if (type(step) is not int or step < 0 or not isinstance(calls, list) or
                    not isinstance(results, list) or
                    any(not isinstance(item, Mapping) or not isinstance(item.get("id"), str)
                        for item in calls) or
                    any(not isinstance(item, Mapping) for item in results)):
                raise AppError("AOVS待执行调用检查点损坏；停止续跑",409,
                               "runtime_checkpoint_invalid")
            call_ids = {item["id"] for item in calls}
            for item in results:
                result = item.get("result")
                call_id = item.get("call_id")
                if (call_id in call_ids and isinstance(result, Mapping) and
                        result.get("human_reconciliation") is True):
                    operation_ids.add(f"{domain_run_id}:{step}:{call_id}")
        review_state = checkpoint.get("review_state")
        review = review_state.get("pending") if isinstance(review_state, Mapping) else None
        if isinstance(review, Mapping):
            turn = review_state.get("turn", 0)
            calls = review.get("calls", [])
            results = review.get("results", [])
            if (type(turn) is not int or turn < 0 or not isinstance(calls, list) or
                    not isinstance(results, list) or
                    any(not isinstance(item, Mapping) or not isinstance(item.get("id"), str)
                        for item in calls) or
                    any(not isinstance(item, Mapping) for item in results)):
                raise AppError("AOVS审查检查点损坏；停止续跑",409,
                               "runtime_checkpoint_invalid")
            for index, result in enumerate(results):
                call_id = calls[index]["id"] if index < len(calls) else None
                if (call_id and result.get("human_reconciliation") is True):
                    operation_ids.add(f"{domain_run_id}:review:{turn}:{call_id}")
        for operation_id in sorted(operation_ids):
            receipt = self.domain_store.operation_snapshot(operation_id)
            result = receipt.get("result") if isinstance(receipt, Mapping) else None
            if (receipt is None or receipt.get("status") != "reconciled" or
                    not isinstance(result, Mapping) or
                    result.get("human_reconciliation") is not True):
                raise AppError("AOVS人工核对与研究操作账本不一致",409,
                               "runtime_ledger_mismatch")
            self.acknowledge_reconciled_operation(domain_run_id, receipt)

    def sync_pending_approvals(self, domain_run_id: str,
                               checkpoint: Mapping[str, Any]) -> None:
        if not isinstance(checkpoint, Mapping):
            raise AppError("AOVS恢复检查点结构无效；停止续跑",409,
                           "runtime_checkpoint_invalid")
        pending_batches = []
        pending = checkpoint.get("pending")
        if isinstance(pending, Mapping) and pending.get("runtime_core") is True:
            step = pending.get("step", 0)
            if type(step) is not int or step < 0:
                raise AppError("AOVS审批检查点损坏；停止续跑",409,
                               "runtime_checkpoint_invalid")
            pending_batches.append((pending, str(step)))
        review_state = checkpoint.get("review_state")
        review = review_state.get("pending") if isinstance(review_state, Mapping) else None
        if isinstance(review, Mapping) and review.get("runtime_core") is True:
            turn = review_state.get("turn")
            if type(turn) is not int or turn < 0:
                raise AppError("AOVS审查审批检查点损坏；停止续跑",409,
                               "runtime_checkpoint_invalid")
            pending_batches.append((review, f"review:{turn}"))
        if not pending_batches:
            return
        domain_run = self.domain_store.run(domain_run_id)
        if (not isinstance(domain_run, Mapping) or
                not isinstance(domain_run.get("status"), str)):
            raise AppError("AOVS审批所属任务记录无效",409,
                           "runtime_ledger_mismatch")
        run_outcome = "cancelled" if domain_run["status"] == "cancelled" else "completed"
        for pending, prefix in pending_batches:
            calls = pending.get("calls", [])
            results = pending.get("results", [])
            if (not isinstance(calls, list) or not isinstance(results, list) or
                    any(not isinstance(item, Mapping) or
                        not isinstance(item.get("id"), str) or not item["id"].strip()
                        for item in calls) or
                    any(not isinstance(item, Mapping) for item in results)):
                raise AppError("AOVS审批检查点损坏；停止续跑",409,
                               "runtime_checkpoint_invalid")
            call_ids = [item["id"] for item in calls]
            if len(set(call_ids)) != len(call_ids):
                raise AppError("AOVS审批检查点包含重复调用标识",409,
                               "runtime_checkpoint_invalid")
            calls_by_id = {item["id"]: item for item in calls}
            for item in results:
                result = item.get("result")
                approval_id = result.get("approval_id") if isinstance(result, Mapping) else None
                if approval_id is None:
                    continue
                call_id = item.get("call_id")
                if not isinstance(call_id, str) or not call_id.strip():
                    raise AppError("AOVS审批缺少工具调用标识",409,
                                   "runtime_checkpoint_invalid")
                call = calls_by_id.get(call_id)
                if (not isinstance(approval_id, str) or not approval_id.strip() or call is None):
                    raise AppError("AOVS审批与工具调用的检查点关联无效",409,
                                   "runtime_checkpoint_invalid")
                operation_id = f"{domain_run_id}:{prefix}:{call_id}"
                try:
                    with self.domain_store.connect() as db:
                        approval = db.execute("""SELECT id,run_id,operation_id,status,result
                            FROM approvals WHERE id=?""", (approval_id,)).fetchone()
                    if (approval is None or approval["run_id"] != domain_run_id or
                            approval["operation_id"] != operation_id):
                        raise AppError("AOVS审批记录与工具调用不匹配",409,
                                       "runtime_ledger_mismatch")
                    if approval["status"] in {"pending", "executing"}:
                        continue
                    if approval["status"] not in {"approved", "rejected", "failed"}:
                        raise AppError("AOVS审批结果状态无效",409,
                                       "runtime_ledger_mismatch")
                    approval_result = json.loads(approval["result"] or "null")
                    if not isinstance(approval_result, dict):
                        raise AppError("AOVS审批结果载荷无效",409,
                                       "runtime_ledger_mismatch")
                    invocations = self.runtime_store.domain_operation_invocations(
                        "research", operation_id,
                    )
                    if not invocations:
                        raise AppError("共享运行账本缺少已审批的领域调用",409,
                                       "runtime_ledger_mismatch")
                    for invocation in invocations:
                        if (not isinstance(invocation, Mapping) or
                                invocation.get("call_id") != call_id or
                                invocation.get("name") != call.get("name") or
                                invocation.get("domain") != "research" or
                                invocation.get("operation_id") != operation_id):
                            raise AppError("共享审批调用与研究检查点不一致",409,
                                           "runtime_ledger_mismatch")
                        deferred = self.runtime_store.record_domain_approval(
                            invocation["session_id"], invocation["run_id"], call_id,
                            operation_id, approval_id, approval["status"],
                            digest(dumps(approval_result)), run_outcome=run_outcome,
                        )
                        if not isinstance(deferred, Mapping):
                            raise AppError("共享审批记录返回了无效结果",409,
                                           "runtime_approval_sync")
                except AppError:
                    raise
                except (RuntimeStoreError, sqlite3.DatabaseError, OSError,
                        TypeError, ValueError) as exc:
                    raise AppError(
                        "审批结果尚未同步到共享运行账本；可安全重试恢复。",409,
                        "runtime_approval_sync",
                    ) from exc

    def _authoritative_result(self, operation_id: str, result: Any,
                              receipt: Mapping[str, Any] | None,
                              domain_unknown: bool) -> tuple[dict[str, Any], bool]:
        try:
            domain_result = json.loads(result.output)
            if not isinstance(domain_result, dict):
                domain_result = {"value": domain_result}
        except (TypeError, ValueError):
            domain_result = {"error": result.error or result.output}
        recovered = False
        if domain_unknown:
            domain_result = {
                "status": "outcome_unknown", "operation_id": operation_id,
                "side_effect_unknown": True,
                "error": "AOVS领域操作账本未确认该调用结果。",
            }
        elif receipt is not None and receipt["status"] in {"done", "reconciled"}:
            authoritative = receipt["result"]
            if result.side_effect_unknown or domain_result != authoritative:
                domain_result = authoritative
                recovered = True
        elif result.side_effect_unknown:
            domain_result["side_effect_unknown"] = True
            domain_result.setdefault("status", "outcome_unknown")
        return domain_result, recovered

    def commit(self, rid: str, checkpoint: dict,
               run_result: Any) -> bool:
        pending = checkpoint.get("pending")
        if not isinstance(pending, dict):
            return False
        try:
            bindings = self._response_bindings(pending, run_result)
        except AppError as exc:
            if exc.code in {"runtime_ledger_mismatch", "runtime_checkpoint_invalid"}:
                self._quarantine_mismatched_batch(
                    rid, pending, str(exc),
                )
            raise
        except (RuntimeStoreError, sqlite3.DatabaseError, OSError) as exc:
            message = "共享运行持久账本无法完整读取；相关操作已隔离。"
            self._quarantine_mismatched_batch(rid, pending, message)
            raise AppError(message, 409, "runtime_ledger_mismatch") from exc
        try:
            return self._commit_runtime_results_verified(
                rid, checkpoint, run_result, bindings,
            )
        except AppError as exc:
            if exc.code in {"runtime_ledger_mismatch", "runtime_checkpoint_invalid"}:
                self._quarantine_mismatched_batch(rid, pending, str(exc))
            raise

    def commit_review(self, rid: str, checkpoint: dict,
                      run_result: Any) -> bool:
        state = checkpoint.get("review_state")
        pending = state.get("pending") if isinstance(state, Mapping) else None
        if not isinstance(pending, dict) or pending.get("runtime_core") is not True:
            return False
        try:
            bindings = self._response_bindings(pending, run_result)
        except AppError as exc:
            if exc.code in {"runtime_ledger_mismatch", "runtime_checkpoint_invalid"}:
                self._quarantine_mismatched_batch(rid, pending, str(exc))
            raise
        except (RuntimeStoreError, sqlite3.DatabaseError, OSError) as exc:
            message = "共享运行持久账本无法完整读取；审查调用已隔离。"
            self._quarantine_mismatched_batch(rid, pending, message)
            raise AppError(message, 409, "runtime_ledger_mismatch") from exc
        try:
            return self._commit_runtime_results_verified(
                rid, checkpoint, run_result, bindings, review=True,
            )
        except AppError as exc:
            if exc.code in {"runtime_ledger_mismatch", "runtime_checkpoint_invalid"}:
                self._quarantine_mismatched_batch(rid, pending, str(exc))
            raise

    def _quarantine_mismatched_batch(self, rid: str, pending: Any, error: str) -> None:
        calls = pending.get("calls") if isinstance(pending, Mapping) else None
        if not isinstance(calls, list) or not calls:
            self.domain_store.require_reconciliation(rid, "", error)
            return
        step = pending.get("step", 0)
        for call in calls:
            if not isinstance(call, Mapping):
                self.domain_store.require_reconciliation(rid, "", error)
                continue
            call_id = call.get("id")
            name = call.get("name")
            try:
                arguments = (json.loads(call["arguments"])
                             if isinstance(call.get("arguments"), str)
                             else call.get("arguments"))
            except (TypeError, ValueError):
                arguments = None
            if (not isinstance(call_id, str) or not call_id.strip() or
                    not isinstance(name, str) or not name.strip() or
                    not isinstance(arguments, dict)):
                self.domain_store.require_reconciliation(
                    rid, f"{rid}:{step}:invalid-call", error,
                )
                continue
            operation_id = f"{rid}:{step}:{call_id}"
            self.domain_store.quarantine_runtime_operation(
                rid, operation_id, name, arguments, error,
            )

    def _commit_runtime_results_verified(self, rid: str, checkpoint: dict,
                                         run_result: Any, bindings: tuple,
                                         *, review: bool = False) -> bool:
        state = checkpoint.get("review_state") if review else None
        pending = (state.get("pending") if isinstance(state, Mapping)
                   else None) if review else checkpoint.get("pending")
        if not isinstance(pending, dict):
            return False
        pending_calls, results_by_id, calls_by_id, bindings_by_id = bindings
        completed = []
        recovered_domain_receipt = False
        for call in pending_calls:
            call_id = str(call.get("id") or "")
            result = results_by_id.get(call_id)
            if result is None:
                raise AppError("共享调用没有对应的工具结果；停止研究续跑",409,
                               "runtime_ledger_mismatch")
            operation_id, receipt, domain_unknown = self._operation_receipt(
                rid, pending, call, result, calls_by_id.get(call_id),
                bindings_by_id[call_id],
            )
            receipt_status = ("unknown" if domain_unknown else
                              "not_started" if receipt is None else receipt["status"])
            if receipt_status not in {"not_started", "unknown", "done", "reconciled"}:
                raise AppError("研究操作回执状态不能提交到共享账本",409,
                               "runtime_ledger_mismatch")
            self._record_domain_receipt(rid, operation_id, receipt, receipt_status)
            domain_result, recovered = self._authoritative_result(
                operation_id, result, receipt, domain_unknown)
            recovered_domain_receipt = recovered_domain_receipt or recovered
            if (domain_unknown or recovered) and not review:
                checkpoint["force_rebuild"] = True
            completed.append({"call_id": result.call_id, "name": call["name"],
                              "result": domain_result})
            if (domain_result.get("side_effect_unknown") or
                    domain_result.get("status") == "outcome_unknown"):
                break
        pending["results"] = completed
        pending["next"] = len(completed)
        if review:
            pending["runtime_results_committed"] = True
        else:
            pending["core_history_committed"] = True
            history = deepcopy(checkpoint.get("history", []))
            history.extend(deepcopy(pending.get("items", [])))
            protocol = str(pending.get("protocol", checkpoint.get("protocol", "chat_completions")))
            history.extend(tool_result_item(protocol, item["call_id"], item["result"])
                           for item in completed)
            checkpoint["history"] = history
        self.domain_store.update_run(rid, checkpoint=checkpoint)
        has_unknown = any(item["result"].get("side_effect_unknown") or
                          item["result"].get("status") == "outcome_unknown"
                          for item in completed)
        return recovered_domain_receipt and not has_unknown

