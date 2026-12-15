"""Shared child AgentRuntime construction for spawn-safe surface factories."""
from __future__ import annotations

from typing import Any, Mapping

from oi_core.context import LlmAutoCompactor
from oi_core.engine import AgentRuntime, RuntimeHooks
from oi_core.tasks.process_worker import WorkerProduct
from oi_core.tasks.process_worker_api import (
    WorkerJournal,
    WorkerPolicy,
    WorkerRequestBudget,
    WorkerToolExecutor,
    from_wire,
    to_wire,
    tool_specs_from_wire,
)


def build_agent_runtime(payload: Mapping[str, Any], channel: Any,
                        cancel_event: Any, model: Any) -> WorkerProduct:
    """Build the common child runtime with parent-owned RPC facades."""
    session_id = str(payload.get("session_id") or "")
    parent_run_id = str(payload.get("parent_run_id") or "")
    workspace = str(payload.get("workspace") or "")
    task = str(payload.get("task") or "")
    if not all((session_id, parent_run_id, workspace, task)):
        raise ValueError("child runtime payload is missing required identity fields")
    tool_specs = tool_specs_from_wire(payload.get("tool_specs"))
    budget = WorkerRequestBudget(
        payload.get("max_request_attempts"),
        payload.get("max_model_tokens"), channel)
    executor = WorkerToolExecutor(
        channel, session_id=session_id, workspace=workspace)
    policy = WorkerPolicy(
        channel, session_id=session_id, run_id=parent_run_id,
        workspace=workspace, version=str(payload.get("policy_version") or ""))
    journal = WorkerJournal(channel) if payload.get("journal_enabled") else None
    messages = [
        {"role": "system", "content": str(payload.get("system_prompt") or "")},
        {"role": "user", "content": task},
    ]

    def on_event(event: Any) -> None:
        channel.emit(to_wire(event))

    def on_response(response: Any) -> None:
        channel.emit({"kind": "child_response", "response": to_wire(response)})

    hooks = (RuntimeHooks(on_event=on_event, on_response=on_response)
             if payload.get("relay_response") else RuntimeHooks(on_event=on_event))
    capabilities = from_wire(payload.get("model_capabilities"))
    auto_compact = None
    if payload.get("auto_compact"):
        auto_compact = LlmAutoCompactor(
            model.complete,
            complete_with_context=getattr(model, "complete_with_context", None))
    runtime = AgentRuntime(
        model,
        executor,
        messages,
        tool_specs=tool_specs,
        hooks=hooks,
        session_id=session_id,
        max_turns=int(payload.get("max_turns") or 0),
        request_budget=budget,
        context_window_tokens=payload.get("context_window_tokens"),
        compact_budget_tokens=payload.get("compact_budget_tokens"),
        policy=policy,
        workspace=workspace,
        journal=journal,
        cancel_event=cancel_event,
        parent_run_id=parent_run_id,
        reasoning_effort=(str(payload["reasoning_effort"])
                          if payload.get("reasoning_effort") else None),
        model_capabilities=capabilities,
        auto_compact=auto_compact,
    )
    executor.bind_runtime(runtime)
    return WorkerProduct(runtime)
