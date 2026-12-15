"""Shared-runtime adapter for AOVS independent review turns."""
from __future__ import annotations

from copy import deepcopy
import time
from typing import Any, Mapping
from uuid import uuid4

from agent_runtime.contracts import RunStatus, SessionSpec, ToolResult
from agent_runtime.engine import AgentRuntime, RuntimeHooks
from agent_runtime.policy import CapabilityPolicy
from agent_runtime.task_driver import TaskAdapter, TaskDriver, TurnDecision
from agent_runtime.tools import ToolEffect, ToolSpec

from .context import profile_fingerprint
from .runtime_adapter import AOVSModelAdapter, aovs_tool_specs
from .util import AppError, dumps


def review_tool_specs() -> dict[str, ToolSpec]:
    from .reviewer import READ_NAMES, REVIEW_TOOLS

    all_specs = aovs_tool_specs()
    names = {item["function"]["name"] for item in REVIEW_TOOLS}
    result = {name: all_specs[name] for name in sorted(names & set(READ_NAMES))}
    result["review_action"] = ToolSpec(
        "review_action", required=("action", "payload_json"),
        capabilities=("research.review",), effect=ToolEffect.WRITE,
        max_output_chars=16000,
    )
    return result


class AOVSReviewToolExecutor:
    """Execute only the independent review's read and review-action surface."""

    def __init__(self, reviewer: Any, run_id: str, turn: int):
        self.reviewer = reviewer
        self.run_id = run_id
        self.turn = turn
        self.operation_prefix = f"{run_id}:review:{turn}"
        self.stopped = False

    def execute(self, call: Any) -> ToolResult:
        expected_id = f"{self.operation_prefix}:{call.id}"
        if call.domain != "research" or call.domain_operation_id != expected_id:
            return ToolResult(call.id, call.name, "Review operation binding is invalid",
                              "rejected", "domain operation id does not match the call")
        if self.stopped:
            return ToolResult(call.id, call.name, "Tool was not started", "not_started",
                              "the preceding review action ended or needs user approval")
        try:
            value = self.reviewer._tool(
                self.run_id, call.name, dict(call.arguments), expected_id,
            )
        except AppError as exc:
            message = self.reviewer.e.config.redact(str(exc))[:1000]
            if exc.code == "needs_reconciliation":
                self.stopped = True
                return ToolResult(call.id, call.name, dumps({"error": message}),
                                  "unknown", message, side_effect_unknown=True)
            return ToolResult(call.id, call.name, dumps({"error": message}),
                              "rejected", message)
        except Exception as exc:
            message = self.reviewer.e.config.redact(str(exc))[:1000]
            return ToolResult(call.id, call.name, dumps({"error": message}),
                              "rejected", message)
        if isinstance(value, Mapping) and (
                value.get("status") == "pending_user_approval" or
                value.get("review_finished")):
            self.stopped = True
        status = ("approval_required" if isinstance(value, Mapping) and
                  value.get("status") == "pending_user_approval" else "executed")
        return ToolResult(call.id, call.name, dumps(value), status)


class ReviewTaskAdapter(TaskAdapter):
    """Drive one independent review work unit through the task driver."""

    def __init__(self, review_runtime: "AOVSReviewRuntime", *,
                 run_id: str, state: dict, session_id: str,
                 request_id: str, budget: dict,
                 model: Any, tool_executor: Any, messages: list,
                 runtime_tools: dict, hooks: RuntimeHooks,
                 context_window_tokens: int, remaining_seconds: float,
                 workspace_path: str, policy: Any, cancel_event: Any):
        self.review_runtime = review_runtime
        self.run_id = run_id
        self.state = state
        self.session_id = session_id
        self.task_id = session_id
        self.request_id = request_id
        self.budget = budget
        self.model = model
        self.tool_executor = tool_executor
        self.messages = messages
        self.runtime_tools = runtime_tools
        self.hooks = hooks
        self.context_window_tokens = context_window_tokens
        self.remaining_seconds = remaining_seconds
        self.workspace_path = workspace_path
        self.policy = policy
        self.cancel_event = cancel_event
        self.last_result: Any = None

    def task_budget(self):
        return self.budget

    def task_deadline(self):
        return None

    def build_runtime(self, *, cancel_event=None):
        # Cancellation stays with the runtime so the review's saved-response
        # recovery path and pending approval state are not bypassed.
        runtime = AgentRuntime(
            self.model, self.tool_executor, self.messages,
            tool_specs=self.runtime_tools,
            hooks=self.hooks,
            session_id=self.session_id, max_turns=1, max_request_attempts=1,
            deadline=time.monotonic() + self.remaining_seconds,
            journal=self.review_runtime.runtime_store,
            start_messages=self.messages,
            policy=self.policy, workspace=self.workspace_path,
            context_window_tokens=self.context_window_tokens,
            cancel_event=self.cancel_event,
            task_id=self.task_id,
        )
        self._runtime = runtime
        return runtime

    def handle_result(self, result) -> TurnDecision:
        from .runtime_bridge import _aovs_task_status
        review_runtime = self.review_runtime
        state = self.state
        pending = state.get("pending")
        calls = pending.get("calls") if isinstance(pending, Mapping) else None
        cancelled_before_tools = (
            result.status == RunStatus.CANCELLED and isinstance(calls, list) and calls
            and not result.tool_calls
        )
        if (pending is not None and result.status != RunStatus.PERSISTENCE_ERROR and
                not cancelled_before_tools):
            store = review_runtime.store
            engine = review_runtime.engine
            current = store.run(self.run_id)["checkpoint"]
            review_runtime.receipts.commit_review(self.run_id, current, result)
            current = store.run(self.run_id)["checkpoint"]
            state.update(current["review_state"])
            engine.core_bridge.receipt_committer.sync_pending_approvals(
                self.run_id, current)
        self.last_result = result
        return TurnDecision(True, _aovs_task_status(result.status),
                            reason=result.status.value)


class AOVSReviewRuntime:
    def __init__(self, reviewer: Any):
        self.reviewer = reviewer
        self.engine = reviewer.e
        self.store = reviewer.s
        self.runtime_store = self.engine.runtime_store
        self.receipts = self.engine.core_bridge.receipt_committer

    def _session_id(self, run_id: str, turn: int, profile: Mapping[str, Any],
                    project_revision: int) -> str:
        workspace = str(self.engine.workspace.root(
            self.store.run(run_id)["project_id"],
        ))
        specs = review_tool_specs()
        capabilities = tuple(sorted({value for spec in specs.values()
                                      for value in spec.capabilities}))
        fingerprint = profile_fingerprint(profile)
        policy_version = f"aovs-review-core-v1:{project_revision}"
        session_spec = SessionSpec(
            domain="research", workspace=workspace,
            model_config_id=str(profile["id"]), model_config_fingerprint=fingerprint,
            policy_version=policy_version, capabilities=capabilities,
            config_version="aovs-review-core-v1", execution_profile="local",
            context_window_tokens=profile["context_window"] - profile["context_safety_margin"],
        )
        base = f"aovs-{run_id}-review-{turn}-{profile['id']}"
        expected = {
            **session_spec.to_dict(), "runtime": "aovs-review-core-v1",
            "domain": "research", "aovs_run_id": run_id, "stage": "review",
            "step": turn, "profile_id": profile["id"],
            "profile_fingerprint": fingerprint,
            "project_revision": project_revision,
            "tool_names": sorted(specs),
        }
        session = self.runtime_store.get_session(base)
        if session is not None:
            metadata = session["metadata"]
            if (isinstance(metadata, dict) and
                    "context_window_tokens" not in metadata):
                metadata = {**metadata, "context_window_tokens": None}
            if session["status"] != "idle" or metadata != expected:
                base = f"{base}-retry-{uuid4().hex}"
        if self.runtime_store.get_session(base) is None:
            self.runtime_store.create_session(base, expected)
        return base

    def run_turn(self, run: Mapping[str, Any], profile: Mapping[str, Any],
                 state: dict, instructions: str, cancel_event: Any,
                 invoke: Any, *, saved_response: bool = False):
        run_id = run["id"]
        turn = state["turn"]
        operation_prefix = f"{run_id}:review:{turn}"
        checkpoint = self.store.run(run_id)["checkpoint"]
        project_revision = checkpoint.get("project_revision", 0)
        session_id = self._session_id(run_id, turn, profile, project_revision)
        messages = ([{"role": "system", "content": instructions}]
                    + deepcopy(state["history"]))
        pending = state.get("pending") if saved_response else None
        runtime_tools = review_tool_specs()

        if pending is not None:
            saved = {**pending, "items": pending.get("native_items", [])}
            model = self.engine.core_bridge._saved_response_model(
                profile, saved, operation_prefix,
            )
        else:
            from .reviewer import REVIEW_TOOLS

            def provider_call(adjusted_profile, body, *, cancel_event=None):
                return invoke(
                    run_id, adjusted_profile, body,
                    {"review": True, "review_turn": turn},
                    cancel_event=cancel_event,
                )

            model = AOVSModelAdapter(
                profile, self.engine.config.key(profile), "",
                tools=REVIEW_TOOLS,
                adapter=self.engine.adapter, redact=self.engine.config.redact,
                operation_id_prefix=operation_prefix, provider_call=provider_call,
            )

        context_window_tokens = (
            profile["context_window"] - profile["context_safety_margin"]
        )
        if pending is None:
            input_estimate = model.estimate_request_tokens(messages, 0)
            request_estimate = model.estimate_request_tokens(
                messages, profile["max_output_tokens"],
            )
            if (input_estimate > profile["input_budget"] or
                    request_estimate > context_window_tokens):
                raise AppError(
                    "审查上下文超出输入或模型窗口预算；未裁剪上下文，也未发出请求。",
                    409, "context",
                )

        def save_response(response):
            if saved_response:
                return
            if response.text:
                state["summaries"].append(response.text)
            if response.tool_calls:
                state["pending"] = {
                    "native_items": [deepcopy(dict(item)) for item in response.history_items],
                    "calls": [{"id": call.id, "name": call.name,
                               "arguments": dumps(dict(call.arguments))}
                              for call in response.tool_calls],
                    "results": [], "next": 0, "step": f"review:{turn}",
                    "protocol": profile["protocol"], "text": response.text,
                    "finish": response.finish_reason, "runtime_core": True,
                }
            else:
                state["pending"] = None
                state["done"] = True
            current = self.store.run(run_id)["checkpoint"]
            current["review_state"] = state
            self.store.update_run(run_id, checkpoint=current)

        run_record = self.store.run(run_id)
        remaining_seconds = max(
            0.0, float(run_record["max_seconds"] - run_record["elapsed"]),
        )
        capabilities = {capability for spec in runtime_tools.values()
                         for capability in spec.capabilities}
        policy = CapabilityPolicy(
            capabilities,
            workspace=str(self.engine.workspace.root(run["project_id"])),
            version=f"aovs-review-core-v1:{project_revision}",
        )

        # The driver owns task creation, the generation lease and per-turn
        # commit; the review loop, receipt commit and pending approvals stay.
        task_budget = {
            "input_budget": profile["input_budget"],
            "context_window_tokens": context_window_tokens,
            "max_seconds": run_record["max_seconds"],
        }
        adapter = ReviewTaskAdapter(
            self, run_id=run_id, state=state,
            session_id=session_id, request_id=operation_prefix, budget=task_budget,
            model=model,
            tool_executor=AOVSReviewToolExecutor(self.reviewer, run_id, turn),
            messages=messages, runtime_tools=runtime_tools,
            hooks=RuntimeHooks(on_response=save_response),
            context_window_tokens=context_window_tokens,
            remaining_seconds=remaining_seconds,
            workspace_path=str(self.engine.workspace.root(run["project_id"])),
            policy=policy, cancel_event=cancel_event,
        )
        # Re-entry renews the generation; resume=True makes the driver renew an
        # existing task. Cancellation stays with the runtime via the adapter.
        TaskDriver(self.runtime_store, adapter).run(resume=True)
        return adapter.last_result
