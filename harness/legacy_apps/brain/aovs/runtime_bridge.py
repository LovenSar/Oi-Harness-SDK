"""Run AOVS model turns and research tools through the shared agent runtime."""
from __future__ import annotations

from copy import deepcopy
import json
import time
from typing import Any, Callable, Mapping
from uuid import uuid4

from agent_runtime.context import OverflowRecovery
from agent_runtime.contracts import ModelResponse, RunStatus, SessionSpec, ToolCall
from agent_runtime.engine import AgentRuntime, RuntimeHooks
from agent_runtime.policy import CapabilityPolicy
from agent_runtime.task_driver import TaskAdapter, TaskDriver, TurnDecision

from .runtime_adapter import AOVSModelAdapter, AOVSToolExecutor, aovs_tool_specs
from .runtime_outcomes import AOVSRuntimeOutcomeSync
from .runtime_receipts import AOVSRuntimeReceiptCommitter
from .context import ContextBuilder, profile_fingerprint
from .counting import count_request as model_count
from .tools import SPECS
from .util import dumps


_AOVS_FAILED_RUN_STATUSES = frozenset({
    RunStatus.BUDGET_EXCEEDED, RunStatus.DEADLINE_EXCEEDED, RunStatus.MODEL_ERROR,
    RunStatus.PROTOCOL_ERROR, RunStatus.RUNTIME_ERROR, RunStatus.INCOMPLETE,
    RunStatus.BLOCKED, RunStatus.EMPTY, RunStatus.PERSISTENCE_ERROR,
})


def _aovs_task_status(status: RunStatus) -> str:
    if status == RunStatus.COMPLETED:
        return "completed"
    if status == RunStatus.CANCELLED:
        return "cancelled"
    if status == RunStatus.WAITING_APPROVAL:
        return "waiting_approval"
    if status == RunStatus.NEEDS_RECONCILIATION:
        return "needs_reconciliation"
    if status in _AOVS_FAILED_RUN_STATUSES:
        return "failed"
    # max_turns is the normal one-turn boundary; the outer loop continues.
    return "running"


class AOVSTaskAdapter(TaskAdapter):
    """Drive one AOVS research work unit through the shared task driver."""

    def __init__(self, bridge: "AOVSCoreBridge", *, rid: str, step: int,
                 session_id: str, request_id: str, budget: dict,
                 model: Any, tool_executor: Any, messages: list,
                 context_window_tokens: int, policy: Any, hooks: RuntimeHooks,
                 remaining_seconds: float, workspace_path: str,
                 checkpoint: dict, last_text: dict, cancel_event: Any,
                 bind_task: bool = True):
        self.bridge = bridge
        self.rid = rid
        self.step = step
        self.session_id = session_id
        self.task_id = session_id
        self.request_id = request_id
        self.budget = budget
        self.bind_task = bind_task
        self.model = model
        self.tool_executor = tool_executor
        self.messages = messages
        self.context_window_tokens = context_window_tokens
        self.policy = policy
        self.hooks = hooks
        self.remaining_seconds = remaining_seconds
        self.workspace_path = workspace_path
        self.cancel_event = cancel_event
        self.checkpoint = checkpoint
        self.last_text = last_text
        self._runtime: AgentRuntime | None = None
        self.last_result: Any = None

    def task_budget(self):
        return self.budget

    def task_deadline(self):
        return None

    def build_runtime(self, *, cancel_event=None):
        runtime = AgentRuntime(
            self.model, self.tool_executor,
            self.messages,
            tool_specs=aovs_tool_specs(),
            hooks=self.hooks,
            session_id=self.session_id,
            max_turns=1,
            max_parallel_tools=1,
            # AOVS cancellation is handled inside the runtime so the saved
            # response checkpoint is preserved; the driver's pre-build cancel
            # check would skip that recovery path.
            cancel_event=self.cancel_event,
            deadline=time.monotonic() + self.remaining_seconds,
            journal=self.bridge.runtime_store,
            start_messages=self.messages,
            policy=self.policy,
            workspace=self.workspace_path,
            context_window_tokens=self.context_window_tokens,
            task_id=self.task_id if self.bind_task else "",
            overflow_recovery=self.bridge.overflow_recovery,
        )
        self._runtime = runtime
        return runtime

    def handle_result(self, result) -> TurnDecision:
        result, task_status = self._apply_receipts(result)
        self.last_result = result
        return TurnDecision(True, task_status, reason=result.status.value)

    def _apply_receipts(self, result) -> tuple[Any, str]:
        bridge = self.bridge
        checkpoint = self.checkpoint
        rid = self.rid
        pending = checkpoint.get("pending")
        pending_calls = pending.get("calls") if isinstance(pending, Mapping) else None
        # A pre-cancelled saved response has calls in the domain checkpoint, but
        # this run has no matching admitted batch to reconcile yet.
        cancelled_before_tool_batch = (
            result.status == RunStatus.CANCELLED
            and isinstance(pending_calls, list) and pending_calls
            and not result.tool_calls
        )
        if result.status.value != "persistence_error" and not cancelled_before_tool_batch:
            receipt_recovered = bridge.receipt_committer.commit(rid, checkpoint, result)
            pending = checkpoint.get("pending")
            if result.status == RunStatus.CANCELLED and isinstance(pending, Mapping):
                for item in pending.get("results", []):
                    domain_result = item.get("result") if isinstance(item, Mapping) else None
                    if (not isinstance(domain_result, Mapping) or
                            not (domain_result.get("side_effect_unknown") or
                                 domain_result.get("status") == "outcome_unknown")):
                        continue
                    operation_id = (domain_result.get("operation_id") or
                                    f"{rid}:{pending.get('step', self.step)}:{item.get('call_id', '')}")
                    bridge.domain_store.require_reconciliation(
                        rid, str(operation_id),
                        str(domain_result.get("error") or
                            "取消时工具副作用结果未知；需要核对后才能继续。"),
                    )
                    break
            if result.status == RunStatus.CANCELLED:
                bridge.receipt_committer.sync_pending_approvals(rid, checkpoint)
            if receipt_recovered and result.status == RunStatus.NEEDS_RECONCILIATION:
                from dataclasses import replace
                result = replace(result, status=RunStatus.COMPLETED, error="")
        if result.status != RunStatus.PERSISTENCE_ERROR:
            bridge.outcome_sync.sync_run(rid)
        return result, _aovs_task_status(result.status)


class AOVSCoreBridge:
    """Adapt the AOVS turn and its checkpoint to the shared execution kernel.

    AOVS remains authoritative for research operations and domain approvals. Its
    pending response is committed before the shared runtime can dispatch a tool.
    """

    def __init__(self, domain_store: Any, runtime_store: Any, config: Any,
                 workspace: Any, adapter: Any, tools: Any):
        self.domain_store = domain_store
        self.runtime_store = runtime_store
        self.config = config
        self.workspace = workspace
        self.adapter = adapter
        self.tools = tools
        self.context = ContextBuilder(domain_store)
        self.receipt_committer = AOVSRuntimeReceiptCommitter(domain_store, runtime_store)
        self.outcome_sync = AOVSRuntimeOutcomeSync(domain_store, runtime_store)
        self.overflow_recovery = OverflowRecovery()

    def prepare_step(self, run: Mapping[str, Any], profile: Mapping[str, Any], checkpoint: dict,
            guidance: str, source: Mapping[str, Any] | None,
            cancel_event, invoke: Callable[..., Any], *, saved_response: bool = False,
            bind_task: bool = True):
        """Build the work-unit adapter for one model response without driving it."""
        from .util import dumps

        rid = run["id"]
        step = (checkpoint.get("pending") or {}).get("step", run["step"])
        project_id = run["project_id"]
        operation_prefix = f"{rid}:{step}"
        session_id = self._session_id(rid, step, profile,
                                      checkpoint.get("project_revision", 0))
        messages = ([{"role": "system", "content": checkpoint["instructions"] + guidance}]
                    + deepcopy(checkpoint["history"]))
        pending_response = checkpoint.get("pending") if saved_response else None
        last_text = {"value": ""}

        def save_response(response: ModelResponse) -> None:
            last_text["value"] = response.text
            response_count = len(response.history_items)
            prior_end = max(1, len(messages) - response_count)
            checkpoint["history"] = deepcopy(messages[1:prior_end])
            checkpoint["runtime_mode"] = "core-v1"
            checkpoint.pop("pending", None)
            if response.incomplete or response.blocked:
                self.domain_store.update_run(rid, checkpoint=checkpoint)
                return
            checkpoint["pending"] = {
                "items": [deepcopy(dict(item)) for item in response.history_items],
                "calls": [{"id": call.id, "name": call.name,
                           "arguments": dumps(dict(call.arguments))}
                          for call in response.tool_calls],
                "text": response.text,
                "results": [],
                "next": 0,
                "step": step,
                "finish": response.finish_reason,
                "runtime_core": True,
            }
            self.domain_store.update_run(rid, checkpoint=checkpoint)
            if response.text:
                self.domain_store.event(rid, "assistant", {
                    "text": response.text, "profile_id": profile["id"],
                })

        if pending_response is None:
            request_number = {"value": 0}

            def provider_call(adjusted_profile, body, *, cancel_event=None):
                index = request_number["value"]
                request_number["value"] += 1
                metadata = {"step": run["step"] + index, "source": source}
                return invoke(rid, adjusted_profile, body, metadata,
                              cancel_event=cancel_event)

            model = AOVSModelAdapter(
                profile, self.config.key(profile), "", tools=SPECS,
                adapter=self.adapter, redact=self.config.redact,
                operation_id_prefix=operation_prefix, provider_call=provider_call,
            )
            # One provider response is a durable research transaction boundary.
            # The AOVS outer scheduler starts the next model request only after
            # this response's tool receipts and checkpoint have been reconciled.
        else:
            model = self._saved_response_model(profile, pending_response, operation_prefix)

        run_record = self.domain_store.run(rid)
        remaining_seconds = max(0.0, float(run_record["max_seconds"] - run_record["elapsed"]))
        context_window_tokens = (
            profile["context_window"] - profile["context_safety_margin"]
        )
        policy_capabilities = {spec.capabilities[0] for spec in aovs_tool_specs().values()}
        policy = CapabilityPolicy(
            policy_capabilities,
            workspace=str(self.workspace.root(project_id)),
            version=f"aovs-core-v1:{checkpoint.get('project_revision', 0)}",
        )
        hooks = RuntimeHooks(on_response=save_response)
        runtime_ref = {}
        tool_executor = AOVSToolExecutor(
            self.tools, rid, checkpoint["project_revision"],
            operation_id_prefix=operation_prefix, redact=self.config.redact,
        )

        def rebuild_context(current_messages: list[dict[str, Any]]) -> None:
            if saved_response:
                return
            current_revision = self.domain_store.project(project_id)["revision"]
            revision_changed = current_revision != checkpoint.get("project_revision")
            _request_profile, request_body = model._request(current_messages)
            if (not revision_changed and
                    model_count(request_body, _request_profile) <= profile["input_budget"]):
                return
            current_run = self.domain_store.run(rid)
            instructions, history, info = self.context.build(current_run, profile, SPECS)
            replacement = [{"role": "system", "content": instructions + guidance}, *history]
            _request_profile, request_body = model._request(replacement)
            if model_count(request_body, _request_profile) > profile["input_budget"]:
                raise ValueError("重建后的研究上下文仍超过模型输入预算")
            current_messages[:] = replacement
            checkpoint["instructions"] = instructions
            checkpoint["history"] = deepcopy(history)
            checkpoint["project_revision"] = info["project_revision"]
            checkpoint["fingerprint"] = profile_fingerprint(profile)
            checkpoint["profile"] = deepcopy(dict(profile))
            checkpoint["profile_id"] = profile["id"]
            checkpoint["protocol"] = profile["protocol"]
            checkpoint["epoch_steps"] = 0
            checkpoint["epoch_id"] = f"core-{uuid4().hex[:12]}"
            self.domain_store.update_run(rid, checkpoint=checkpoint)
            self.domain_store.event(rid, "context_rebuilt", {
                **info, "runtime": "core-v1",
                "note": "模型输入超限后，基于AOVS已保存研究事实重建；原始资料与操作账本未删除。",
            })
            tool_executor.project_revision = info["project_revision"]
            if revision_changed:
                tool_executor.resume_after_context_rebuild()
            runtime = runtime_ref.get("value")
            if runtime is not None:
                runtime.policy = CapabilityPolicy(
                    policy_capabilities, workspace=str(self.workspace.root(project_id)),
                    version=f"aovs-core-v1:{info['project_revision']}",
                )
            if runtime is not None:
                self.runtime_store.append_messages(
                    session_id, replacement, run_id=runtime.run_id,
                    source="context_rebuild",
                )

        hooks.before_model = rebuild_context

        # Durable shared task identity. The driver owns task creation, the
        # generation lease and per-turn commit; AOVS only builds the runtime and
        # reconciles its receipts. The outer AOVS loop and recovery stay intact.
        task_budget = {
            "input_budget": profile["input_budget"],
            "context_window_tokens": context_window_tokens,
            "max_seconds": run_record["max_seconds"],
        }
        adapter = AOVSTaskAdapter(
            self, rid=rid, step=step,
            session_id=session_id, request_id=operation_prefix, budget=task_budget,
            model=model, tool_executor=tool_executor, messages=messages,
            context_window_tokens=context_window_tokens, policy=policy, hooks=hooks,
            remaining_seconds=remaining_seconds,
            workspace_path=str(self.workspace.root(project_id)),
            checkpoint=checkpoint, last_text=last_text, cancel_event=cancel_event,
            bind_task=bind_task,
        )
        runtime_ref["value"] = adapter._runtime
        return adapter, last_text

    def run(self, run: Mapping[str, Any], profile: Mapping[str, Any], checkpoint: dict,
            guidance: str, source: Mapping[str, Any] | None,
            cancel_event, invoke: Callable[..., Any], *, saved_response: bool = False):
        adapter, last_text = self.prepare_step(
            run, profile, checkpoint, guidance, source, cancel_event, invoke,
            saved_response=saved_response)
        # Every re-entry of an AOVS session (including a saved response) renews
        # the generation; resume=True makes the driver renew an existing task.
        # Cancellation stays with the runtime via the adapter, not the driver's
        # pre-build check, so AOVS saved-response recovery is preserved.
        TaskDriver(self.runtime_store, adapter).run(resume=True)
        return adapter.last_result, last_text["value"]

    def _session_id(self, rid: str, step: int, profile: Mapping[str, Any],
                    project_revision: int) -> str:
        base = f"aovs-{rid}-{step}-{profile['id']}"
        workspace = str(self.workspace.root(
            self.domain_store.run(rid)["project_id"]))
        tool_specs = aovs_tool_specs()
        capabilities = tuple(sorted({capability for spec in tool_specs.values()
                                     for capability in spec.capabilities}))
        policy_version = f"aovs-core-v1:{project_revision}"
        session_spec = SessionSpec(
            domain="research", workspace=workspace,
            model_config_id=str(profile["id"]),
            model_config_fingerprint=profile_fingerprint(profile),
            policy_version=policy_version, capabilities=capabilities,
            config_version="aovs-core-v1", execution_profile="local",
            context_window_tokens=(
                profile["context_window"] - profile["context_safety_margin"]
            ),
        )
        expected_metadata = {
            **session_spec.to_dict(),
            "runtime": "core-v1", "domain": "research", "aovs_run_id": rid,
            "step": step, "profile_id": profile["id"],
            "profile_fingerprint": profile_fingerprint(profile),
            "project_revision": project_revision,
            "tool_names": sorted(aovs_tool_specs()),
        }
        session = self.runtime_store.get_session(base)
        if session is None:
            session_id = base
        else:
            saved_metadata = session["metadata"]
            if (isinstance(saved_metadata, dict) and
                    "context_window_tokens" not in saved_metadata):
                saved_metadata = {**saved_metadata, "context_window_tokens": None}
            same_metadata = saved_metadata == expected_metadata
            if session["status"] == "idle" and same_metadata:
                session_id = base
            else:
                session_id = f"{base}-retry-{uuid4().hex}"
        if self.runtime_store.get_session(session_id) is None:
            self.runtime_store.create_session(session_id, expected_metadata)
        return session_id

    def _saved_response_model(self, profile: Mapping[str, Any], pending: Mapping[str, Any],
                              operation_prefix: str):
        from .runtime_adapter import AOVSModelAdapter

        calls = []
        for ordinal, raw in enumerate(pending.get("calls", [])):
            arguments = raw.get("arguments", {})
            if isinstance(arguments, str):
                arguments = json.loads(arguments)
            calls.append(ToolCall(
                raw["id"], raw["name"], arguments, ordinal=ordinal,
                domain="research", domain_operation_id=(
                    f"{operation_prefix}:{raw['id']}"
                ),
            ))
        response = ModelResponse(
            text=str(pending.get("text", "")), tool_calls=tuple(calls),
            history_items=tuple(deepcopy(pending.get("items", []))),
            finish_reason=str(pending.get("finish", "tool_calls")),
            input_tokens=0, output_tokens=0, request_attempts=0,
        )
        formatter = AOVSModelAdapter(profile, "", "")

        class SavedModel:
            output_token_limit = 1

            def complete_with_context(self, _messages, _request_context):
                return response

            def complete(self, _messages):
                return response

            def estimate_request_tokens(self, _messages, _max_output_tokens=None):
                return 0

            def format_tool_results(self, results):
                return formatter.format_tool_results(results)

        return SavedModel()

