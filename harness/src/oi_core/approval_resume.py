"""Resume one persisted tool call after an exact, one-time approval."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import uuid4

from .contracts import ModelResponse, RunResult, RunStatus, ToolCall
from .deadlines import schedule_deadline_cancellation
from .policy import ApprovalGrant, CapabilityPolicy, PolicyAction, PolicyRequest
from .storage_common import RuntimeStoreError


def _require_resume_preconditions(runtime: Any, approved_by: str) -> None:
    if runtime.journal is None:
        raise RuntimeStoreError("approval continuation requires a durable runtime journal")
    if not isinstance(runtime.policy, CapabilityPolicy):
        raise RuntimeStoreError("approval continuation requires CapabilityPolicy")
    if not isinstance(approved_by, str) or not approved_by.strip():
        raise RuntimeStoreError("approved_by must be non-empty text")


def _find_pending_approval(runtime: Any, source_run_id: str,
                           call_id: str) -> dict[str, Any]:
    records = runtime.journal.list_approval_requests(source_run_id)
    approval = next((row for row in records if row["call_id"] == call_id), None)
    if approval is None or approval["status"] != "pending":
        raise RuntimeStoreError("approval request is not pending")
    if approval["session_id"] != runtime.session_id:
        raise RuntimeStoreError("approval request belongs to a different session")
    return approval


def _require_resume_context(approval: dict[str, Any], workspace: str,
                            policy: CapabilityPolicy) -> None:
    if (approval["workspace"] != workspace or
            approval["policy_version"] != policy.version):
        raise RuntimeStoreError("approval context no longer matches the active policy")


def _resume_grant(approval: dict[str, Any], call_id: str,
                  approved_by: str) -> ApprovalGrant:
    return ApprovalGrant(
        call_id, approval["tool_name"], approval["arguments_sha256"],
        approval["workspace"], approval["policy_version"], approved_by.strip(),
    )


def _require_authorized_call(runtime: Any, policy: CapabilityPolicy, call: ToolCall,
                             grant: ApprovalGrant, workspace: str) -> None:
    spec = runtime.tool_specs.get(call.name)
    if spec is None:
        raise RuntimeStoreError("approval continuation tool is not registered")
    decision = policy.with_grant(grant).authorize(PolicyRequest(
        runtime.session_id, runtime.run_id, workspace, call, spec))
    if decision.action != PolicyAction.ALLOW:
        raise RuntimeStoreError(
            "approval no longer authorizes this call under the active policy")


def _approval_response(call: ToolCall) -> ModelResponse:
    return ModelResponse(
        text="Approved tool continuation",
        tool_calls=(call,),
        history_items=({"role": "assistant",
                        "content": "Executing the previously approved tool call."},),
    )


def _dispatch_approved_call(runtime: Any, continuation: dict[str, Any],
                            source_run_id: str, call_id: str,
                            approved_by: str) -> tuple[ToolCall, list[Any]]:
    runtime._append([continuation["message"]])
    runtime._turn_id = uuid4().hex
    runtime._emit("approval_resumed", source_run_id=source_run_id,
                  call_id=call_id, approved_by=approved_by.strip())
    call = ToolCall(continuation["call"]["id"], continuation["call"]["name"],
                    continuation["call"]["arguments"])
    response = _approval_response(call)
    runtime.journal.commit_model_response(runtime.session_id, runtime.run_id,
                                          runtime._turn_id, response)
    runtime._append(response.history_items)
    runtime.hooks.on_response(response)
    runtime._emit("tool_started", call_id=call.id, name=call.name, ordinal=0)
    runtime.journal.start_tool_calls(runtime.run_id, [call])
    results = runtime._execute_calls([call])
    return call, results


def _record_approved_results(runtime: Any, results: list[Any]) -> None:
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


def _runtime_failure(runtime: Any) -> RunStatus:
    return (RunStatus.PERSISTENCE_ERROR if runtime._journal_error else
            RunStatus.RUNTIME_ERROR)


def _single_result_outcome(runtime: Any, results: list[Any]) -> tuple[RunStatus, str]:
    if not results:
        return _runtime_failure(runtime), "approved tool produced no result"
    result = results[0]
    if result.status == "completed":
        return RunStatus.COMPLETED, ""
    if result.status == "cancelled":
        return RunStatus.CANCELLED, result.error
    if result.status == "approval_required":
        return RunStatus.WAITING_APPROVAL, "tool still requires approval under the active policy"
    return _runtime_failure(runtime), result.error


def _resume_outcome(runtime: Any, call: ToolCall, results: list[Any],
                    stopped: Any) -> tuple[RunStatus, str]:
    if any(result.side_effect_unknown for result in results):
        runtime._emit("needs_reconciliation", calls=[call.id])
        return (RunStatus.NEEDS_RECONCILIATION,
                "approved tool side effect has an unknown outcome")
    if stopped is not None:
        return (stopped,
                "approved tool continuation stopped by its deadline or cancellation")
    return _single_result_outcome(runtime, results)


def _resume_exception_outcome(runtime: Any, exc: Exception) -> tuple[RunStatus, str]:
    status = _runtime_failure(runtime)
    error = f"{type(exc).__name__}: {exc}"[:1000]
    if runtime._journal_error:
        error = runtime._journal_error
    return status, error


def _finish_resume_run(runtime: Any, started: bool, status: RunStatus, error: str,
                       source_run_id: str, call_id: str, approved_by: str,
                       results: list[Any]) -> tuple[RunStatus, str]:
    if not started:
        return status, error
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
        return (RunStatus.PERSISTENCE_ERROR,
                f"runtime journal failed while finishing: "
                f"{type(exc).__name__}: {exc}"[:1000])
    return status, error


class ApprovalResumer:
    """Execute a persisted approved call through an AgentRuntime tool pipeline."""

    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime

    def resume(self, source_run_id: str, call_id: str, approved_by: str) -> RunResult:
        runtime = self.runtime
        _require_resume_preconditions(runtime, approved_by)
        approval = _find_pending_approval(runtime, source_run_id, call_id)
        policy = runtime.policy
        workspace = runtime.workspace or policy.workspace
        _require_resume_context(approval, workspace, policy)
        call = ToolCall(call_id, approval["tool_name"], approval["arguments"])
        grant = _resume_grant(approval, call_id, approved_by)
        _require_authorized_call(runtime, policy, call, grant, workspace)
        runtime.policy = policy.with_grant(grant)
        timer = (schedule_deadline_cancellation(runtime.cancel_event, runtime.deadline)
                 if runtime.deadline is not None else None)

        started = False
        status = RunStatus.RUNTIME_ERROR
        error = ""
        results: list[Any] = []
        try:
            continuation = runtime.journal.begin_approval_resume(
                runtime.session_id, source_run_id, call_id, runtime.run_id,
                approved_by.strip(), workspace, policy.version,
            )
            started = True
            call, results = _dispatch_approved_call(
                runtime, continuation, source_run_id, call_id, approved_by)
            _record_approved_results(runtime, results)
            stopped = runtime._stop_status()
            status, error = _resume_outcome(runtime, call, results, stopped)
        except Exception as exc:
            status, error = _resume_exception_outcome(runtime, exc)
        finally:
            status, error = _finish_resume_run(
                runtime, started, status, error, source_run_id, call_id,
                approved_by, results)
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
