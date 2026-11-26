"""Resume one persisted tool call after an exact, one-time approval."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import uuid4

from .contracts import ModelResponse, RunResult, RunStatus, ToolCall
from .deadlines import schedule_deadline_cancellation
from .policy import ApprovalGrant, CapabilityPolicy, PolicyAction, PolicyRequest
from .storage_common import RuntimeStoreError


class ApprovalResumer:
    """Execute a persisted approved call through an AgentRuntime tool pipeline."""

    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime

    def resume(self, source_run_id: str, call_id: str, approved_by: str) -> RunResult:
        runtime = self.runtime
        if runtime.journal is None:
            raise RuntimeStoreError("approval continuation requires a durable runtime journal")
        if not isinstance(runtime.policy, CapabilityPolicy):
            raise RuntimeStoreError("approval continuation requires CapabilityPolicy")
        if not isinstance(approved_by, str) or not approved_by.strip():
            raise RuntimeStoreError("approved_by must be non-empty text")
        records = runtime.journal.list_approval_requests(source_run_id)
        approval = next((row for row in records if row["call_id"] == call_id), None)
        if approval is None or approval["status"] != "pending":
            raise RuntimeStoreError("approval request is not pending")
        if approval["session_id"] != runtime.session_id:
            raise RuntimeStoreError("approval request belongs to a different session")
        policy = runtime.policy
        workspace = runtime.workspace or policy.workspace
        if (approval["workspace"] != workspace or
                approval["policy_version"] != policy.version):
            raise RuntimeStoreError("approval context no longer matches the active policy")
        call = ToolCall(call_id, approval["tool_name"], approval["arguments"])
        grant = ApprovalGrant(
            call_id, approval["tool_name"], approval["arguments_sha256"],
            approval["workspace"], approval["policy_version"], approved_by.strip(),
        )
        spec = runtime.tool_specs.get(call.name)
        if spec is None:
            raise RuntimeStoreError("approval continuation tool is not registered")
        decision = policy.with_grant(grant).authorize(PolicyRequest(
            runtime.session_id, runtime.run_id, workspace, call, spec))
        if decision.action != PolicyAction.ALLOW:
            raise RuntimeStoreError(
                "approval no longer authorizes this call under the active policy")
        runtime.policy = policy.with_grant(grant)
        timer = (schedule_deadline_cancellation(runtime.cancel_event, runtime.deadline)
                 if runtime.deadline is not None else None)

        started = False
        status = RunStatus.RUNTIME_ERROR
        error = ""
        results = []
        try:
            continuation = runtime.journal.begin_approval_resume(
                runtime.session_id, source_run_id, call_id, runtime.run_id,
                approved_by.strip(), workspace, policy.version,
            )
            started = True
            runtime._append([continuation["message"]])
            runtime._turn_id = uuid4().hex
            runtime._emit("approval_resumed", source_run_id=source_run_id,
                          call_id=call_id, approved_by=approved_by.strip())
            call = ToolCall(continuation["call"]["id"], continuation["call"]["name"],
                            continuation["call"]["arguments"])
            response = ModelResponse(
                text="Approved tool continuation",
                tool_calls=(call,),
                history_items=({"role": "assistant",
                                "content": "Executing the previously approved tool call."},),
            )
            runtime.journal.commit_model_response(runtime.session_id, runtime.run_id,
                                                  runtime._turn_id, response)
            runtime._append(response.history_items)
            runtime.hooks.on_response(response)
            runtime._emit("tool_started", call_id=call.id, name=call.name, ordinal=0)
            runtime.journal.start_tool_calls(runtime.run_id, [call])
            results = runtime._execute_calls([call])
            for result in results:
                runtime.journal.finish_tool_call(runtime.run_id, result)
                runtime._emit("tool_completed", call_id=result.call_id, name=result.name,
                              status=result.status,
                              side_effect_unknown=result.side_effect_unknown)
            result_messages = runtime.model.format_tool_results(results)
            if any(not isinstance(item, Mapping) for item in result_messages):
                raise RuntimeStoreError("tool result adapter must return message objects")
            runtime.journal.commit_tool_results(runtime.session_id, runtime.run_id,
                                                results, result_messages)
            runtime._append(result_messages)
            runtime.hooks.after_results(runtime.messages)
            stopped = runtime._stop_status()
            if any(result.side_effect_unknown for result in results):
                status = RunStatus.NEEDS_RECONCILIATION
                error = "approved tool side effect has an unknown outcome"
                runtime._emit("needs_reconciliation", calls=[call.id])
            elif stopped is not None:
                status = stopped
                error = "approved tool continuation stopped by its deadline or cancellation"
            elif results and results[0].status == "completed":
                status = RunStatus.COMPLETED
            elif results and results[0].status == "cancelled":
                status = RunStatus.CANCELLED
                error = results[0].error
            elif results and results[0].status == "approval_required":
                status = RunStatus.WAITING_APPROVAL
                error = "tool still requires approval under the active policy"
            else:
                status = (RunStatus.PERSISTENCE_ERROR if runtime._journal_error else
                          RunStatus.RUNTIME_ERROR)
                error = results[0].error if results else "approved tool produced no result"
        except Exception as exc:
            status = (RunStatus.PERSISTENCE_ERROR if runtime._journal_error else
                      RunStatus.RUNTIME_ERROR)
            error = f"{type(exc).__name__}: {exc}"[:1000]
            if runtime._journal_error:
                error = runtime._journal_error
        finally:
            if started:
                try:
                    runtime.journal.finish_run(
                        runtime.session_id, runtime.run_id, status.value,
                        {"turns": 0, "tool_calls": len(results), "error": error,
                         "approved_from_run": source_run_id,
                         "approved_call_id": call_id,
                         "approved_by": approved_by.strip(),
                         "request_attempts": 0},
                    )
                except Exception as exc:
                    status = RunStatus.PERSISTENCE_ERROR
                    error = f"runtime journal failed while finishing: {type(exc).__name__}: {exc}"[:1000]
            runtime.policy = policy
            if timer is not None:
                timer.cancel()

        return RunResult(
            status, runtime.messages, 0, (call,), tuple(results), error,
            run_id=runtime.run_id, max_request_attempts=runtime.request_budget.max_attempts,
            max_model_tokens=runtime.request_budget.max_tokens,
            accounted_model_tokens=(runtime.request_budget.tokens_used
                                    if runtime.request_budget.max_tokens is not None else None),
        )
