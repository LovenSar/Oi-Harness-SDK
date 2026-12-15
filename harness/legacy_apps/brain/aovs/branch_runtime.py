"""Shared-runtime turns for read-only AOVS candidate branches."""
from __future__ import annotations

import time
from typing import Any, Mapping, Sequence
from uuid import uuid4

from agent_runtime.contracts import RunStatus, SessionSpec, ToolResult
from agent_runtime.engine import AgentRuntime, RuntimeHooks
from agent_runtime.policy import CapabilityPolicy
from agent_runtime.task_driver import TaskAdapter, TaskDriver, TurnDecision
from agent_runtime.tools import ToolEffect, ToolSpec

from .context import profile_fingerprint
from .runtime_adapter import AOVSModelAdapter
from .util import AppError, dumps


def branch_tool_specs() -> dict[str, ToolSpec]:
    from .branches import BRANCH_SPECS

    result = {}
    for definition in BRANCH_SPECS:
        function = definition["function"]
        parameters = function["parameters"]
        required = tuple(parameters["required"])
        optional = tuple(sorted(set(parameters["properties"]) - set(required)))
        name = function["name"]
        result[name] = ToolSpec(
            name, required=required, optional=optional,
            read_only=True, parallel_safe=True, retry_safe=True,
            effect=ToolEffect.READ, capabilities=("research.read",),
            max_output_chars=200_000,
        )
    return result


class SnapshotToolExecutor:
    """Keep candidate tools inside the immutable in-memory research snapshot."""

    def __init__(self, snapshot: Any, observed: list[dict[str, Any]], redact):
        self.snapshot = snapshot
        self.observed = observed
        self.redact = redact
        self.allowed = frozenset(branch_tool_specs())

    def execute(self, call: Any) -> ToolResult:
        if self.snapshot is None or call.name not in self.allowed:
            return ToolResult(call.id, call.name, "Tool is not available to this stage",
                              "rejected", "tool is outside the read-only snapshot")
        try:
            value = self.snapshot.read(call.name, dict(call.arguments), self.observed)
            return ToolResult(call.id, call.name, dumps(value), "executed")
        except Exception as exc:
            message = self.redact(str(exc))[:1000]
            return ToolResult(call.id, call.name, dumps({"error": message}),
                              "rejected", message)


class BranchTaskAdapter(TaskAdapter):
    """Drive one read-only branch/selection work unit through the task driver."""

    def __init__(self, branch_runtime: "AOVSBranchRuntime", *,
                 session_id: str, request_id: str, budget: dict,
                 model: Any, executor: Any, messages: list,
                 specs: dict, hooks: RuntimeHooks, context_window: int,
                 remaining_seconds: float, workspace: str, policy: Any,
                 initial_messages: Any, cancel_event: Any):
        self.branch_runtime = branch_runtime
        self.session_id = session_id
        self.task_id = session_id
        self.request_id = request_id
        self.budget = budget
        self.model = model
        self.executor = executor
        self.messages = messages
        self.specs = specs
        self.hooks = hooks
        self.context_window = context_window
        self.remaining_seconds = remaining_seconds
        self.workspace = workspace
        self.policy = policy
        self.initial_messages = initial_messages
        self.cancel_event = cancel_event
        self.last_result: Any = None

    def task_budget(self):
        return self.budget

    def task_deadline(self):
        return None

    def build_runtime(self, *, cancel_event=None):
        # Branch tools are read-only; cancellation stays with the runtime so the
        # branch's saved-response recovery path is not bypassed.
        runtime = AgentRuntime(
            self.model, self.executor, self.messages, tool_specs=self.specs,
            hooks=self.hooks,
            session_id=self.session_id, max_turns=1, max_request_attempts=1,
            max_parallel_tools=4, deadline=time.monotonic() + self.remaining_seconds,
            journal=self.branch_runtime.runtime_store,
            start_messages=self.initial_messages,
            policy=self.policy, workspace=self.workspace,
            context_window_tokens=self.context_window,
            cancel_event=self.cancel_event,
            task_id=self.task_id,
        )
        self._runtime = runtime
        return runtime

    def handle_result(self, result) -> TurnDecision:
        from .runtime_bridge import _aovs_task_status
        self.last_result = result
        return TurnDecision(True, _aovs_task_status(result.status),
                            reason=result.status.value)


class AOVSBranchRuntime:
    """Persist each branch response and bounded snapshot tool batch in AgentRuntime."""

    def __init__(self, engine: Any):
        self.engine = engine
        self.domain_store = engine.store
        self.runtime_store = engine.runtime_store

    def _session_id(self, run_id: str, search_session_id: str, branch_id: str,
                    stage: str, profile: Mapping[str, Any], project_revision: int,
                    snapshot_hash: str, tool_specs: Mapping[str, ToolSpec]) -> str:
        run = self.domain_store.run(run_id)
        workspace = str(self.engine.workspace.root(run["project_id"]))
        fingerprint = profile_fingerprint(profile)
        capabilities = tuple(sorted({capability for spec in tool_specs.values()
                                     for capability in spec.capabilities}))
        policy_version = f"aovs-branch-core-v1:{project_revision}:{snapshot_hash}"
        session_spec = SessionSpec(
            domain="research", workspace=workspace,
            model_config_id=str(profile["id"]), model_config_fingerprint=fingerprint,
            policy_version=policy_version, capabilities=capabilities,
            config_version="aovs-branch-core-v1", execution_profile="local",
            context_window_tokens=(
                profile["context_window"] - profile["context_safety_margin"]
            ),
        )
        base = f"aovs-{run_id}-search-{search_session_id}-{branch_id}-{profile['id']}"
        expected = {
            **session_spec.to_dict(), "runtime": "aovs-branch-core-v1",
            "domain": "research", "aovs_run_id": run_id,
            "search_session_id": search_session_id, "branch_id": branch_id,
            "stage": stage, "profile_id": profile["id"],
            "profile_fingerprint": fingerprint,
            "project_revision": project_revision, "snapshot_hash": snapshot_hash,
            "tool_names": sorted(tool_specs),
        }
        session = self.runtime_store.get_session(base)
        if session is not None:
            metadata = session["metadata"]
            if session["status"] != "idle" or metadata != expected:
                base = f"{base}-retry-{uuid4().hex}"
        if self.runtime_store.get_session(base) is None:
            self.runtime_store.create_session(base, expected)
        return base

    def run_turn(self, run_id: str, search_session_id: str, branch_id: str,
                 stage: str, profile: Mapping[str, Any], messages: list[dict[str, Any]],
                 initial_messages: Sequence[Mapping[str, Any]], *,
                 tools_enabled: bool, snapshot: Any = None,
                 observed: list[dict[str, Any]] | None = None,
                 provider_meta: Mapping[str, Any] | None = None):
        session_specs = branch_tool_specs()
        specs = session_specs if tools_enabled else {}
        snapshot_version = getattr(snapshot, "version", {})
        project_revision = (snapshot_version.get("project_revision")
                            if isinstance(snapshot_version, Mapping) else None)
        if type(project_revision) is not int:
            project_revision = self.domain_store.project(
                self.domain_store.run(run_id)["project_id"],
            )["revision"]
        session_id = self._session_id(
            run_id, search_session_id, branch_id, stage, profile,
            project_revision,
            getattr(snapshot, "hash", ""), session_specs,
        )
        tools = None
        if tools_enabled:
            from .branches import BRANCH_SPECS
            tools = BRANCH_SPECS

        def provider_call(adjusted_profile, body, *, cancel_event=None):
            return self.engine._invoke(
                run_id, adjusted_profile, body, dict(provider_meta or {}),
                cancel_event=cancel_event,
            )

        model = AOVSModelAdapter(
            profile, self.engine.config.key(profile), "", tools=tools,
            adapter=self.engine.adapter, redact=self.engine.config.redact,
            provider_call=provider_call,
        )
        context_window = profile["context_window"] - profile["context_safety_margin"]
        input_estimate = model.estimate_request_tokens(messages, 0)
        request_estimate = model.estimate_request_tokens(messages, 1)
        if input_estimate > profile["input_budget"] or request_estimate > context_window:
            raise AppError(
                "候选上下文超出输入或模型窗口预算；未裁剪上下文，也未发出请求。",
                409, "context",
            )

        last_text = {"value": ""}

        def save_response(response):
            last_text["value"] = response.text

        run = self.domain_store.run(run_id)
        elapsed = float(run["elapsed"])
        clock = self.engine.running_clocks.get(run_id)
        if clock is not None:
            elapsed = float(clock[0]) + max(0.0, time.monotonic() - clock[1])
        remaining_seconds = max(0.0, float(run["max_seconds"] - elapsed))
        workspace = str(self.engine.workspace.root(run["project_id"]))
        policy = CapabilityPolicy(
            {capability for spec in specs.values() for capability in spec.capabilities},
            workspace=workspace,
            version=f"aovs-branch-core-v1:{session_id}",
        )
        executor = SnapshotToolExecutor(
            snapshot, observed if observed is not None else [], self.engine.config.redact,
        )
        # The driver owns task creation, the generation lease and per-turn
        # commit; the branch loop and read-only snapshot tools stay intact.
        request_id = f"{run_id}:branch:{stage}:{branch_id}"
        task_budget = {
            "input_budget": profile["input_budget"],
            "context_window_tokens": context_window,
            "max_seconds": run["max_seconds"],
        }
        adapter = BranchTaskAdapter(
            self,
            session_id=session_id, request_id=request_id, budget=task_budget,
            model=model, executor=executor, messages=messages,
            specs=specs, hooks=RuntimeHooks(on_response=save_response),
            context_window=context_window, remaining_seconds=remaining_seconds,
            workspace=workspace, policy=policy,
            initial_messages=initial_messages,
            cancel_event=self.engine.cancel_events.get(run_id),
        )
        # Re-entry renews the generation; resume=True makes the driver renew an
        # existing task. A branch keeps one task identity across its tool
        # turns, so a finished task may start another generation here.
        # Cancellation stays with the runtime via the adapter.
        TaskDriver(self.runtime_store, adapter).run(
            resume=True, allow_finished=True)
        return adapter.last_result, last_text["value"], session_id


def raise_for_branch_status(result: Any) -> None:
    if result.status == RunStatus.CANCELLED:
        raise AppError("分支搜索已暂停", 409, "stopped")
    if result.status in {RunStatus.BUDGET_EXCEEDED, RunStatus.DEADLINE_EXCEEDED}:
        raise AppError(result.error or "分支运行预算已耗尽", 409, "budget")
    if result.status == RunStatus.PERSISTENCE_ERROR:
        raise AppError(result.error or "分支运行账本保存失败", 409,
                       "runtime_persistence")
    if result.status == RunStatus.NEEDS_RECONCILIATION:
        raise AppError(result.error or "分支结果需要核对", 409,
                       "needs_reconciliation")
    if result.status in {RunStatus.MODEL_ERROR, RunStatus.PROTOCOL_ERROR,
                         RunStatus.RUNTIME_ERROR}:
        raise AppError(result.error or "分支共享运行失败", 502,
                       result.error_kind or result.status.value)
