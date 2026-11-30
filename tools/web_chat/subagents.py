"""Subagent bridge for the web console.

One model-facing tool (``subagent``) maps to a child AgentRuntime with its own
conversation, budget and cancel event.  Child events are relayed to the parent
SSE stream with a ``child_id`` so the UI can show and stop each child.
"""
from __future__ import annotations

import threading
from typing import Any, Mapping
from uuid import uuid4

from oi_core.context import LlmAutoCompactor
from oi_core.contracts import ToolResult
from oi_core.engine import AgentRuntime, RuntimeHooks
from oi_core.tasks.subagent import (
    ChildRuntime,
    SubagentDispatcher,
    SubagentReceipt,
    SubagentRequest,
)
from oi_core.tools import ToolEffect, ToolSpec

SUBAGENT_INSTRUCTION = """
You are a sub-agent. You run in this process with your own conversation and
your own budget, and you cannot spawn another sub-agent. Do one scoped task
and report what you found; do not ask the user anything.
"""

SUBAGENT_TOOL_SPEC = ToolSpec(
    "subagent", ("task",),
    ("label", "max_turns", "max_request_attempts", "max_model_tokens"),
    effect=ToolEffect.WRITE, capabilities=("subagent.dispatch",),
    max_output_chars=8000,
    # Every call owns its own child session, so several children may run at
    # the same time inside one batch. This matches the local chat surface.
    concurrent_safe=True)


def subagent_receipt_text(receipt: SubagentReceipt) -> str:
    usage = dict(receipt.usage or {})
    return (
        f"subagent {receipt.child_id}: {receipt.status}\n"
        f"turns={receipt.turns} attempts={usage.get('attempts')} "
        f"tokens={usage.get('tokens')} tools={usage.get('tool_uses')}\n"
        f"summary: {receipt.summary or '(no answer)'}"
    )[:4000]


class WebSubagentBridge:
    """Dispatch children under the current run's budget and relay their events."""

    def __init__(self, session: Any, *, tool_specs: Mapping[str, Any],
                 executor: Any, max_children: int = 4) -> None:
        self.session = session
        self._tool_specs = dict(tool_specs)
        self._executor = executor
        self._max_children = max_children
        self._dispatcher: SubagentDispatcher | None = None
        self._budget: Any = None
        self._lock = threading.Lock()
        self.records: dict[str, dict[str, Any]] = {}
        self._child_adapters: dict[str, Any] = {}

    # -- lifecycle ----------------------------------------------------
    def bind(self, budget: Any, parent_run_id: str) -> None:
        """Attach the current run's budget; a new budget gets a new dispatcher."""
        with self._lock:
            if self._dispatcher is not None and self._budget is budget:
                return
            self._budget = budget
            self._dispatcher = SubagentDispatcher(
                budget, build_child=self._build_child,
                parent_session_id=self.session.session_id,
                parent_run_id=parent_run_id, max_children=self._max_children,
                emit=self._emit)

    @property
    def dispatcher(self) -> SubagentDispatcher | None:
        return self._dispatcher

    def cancel(self, child_id: str) -> bool:
        dispatcher = self._dispatcher
        if dispatcher is None:
            return False
        cancelled = dispatcher.cancel(child_id)
        with self._lock:
            adapter = self._child_adapters.get(child_id)
        interrupt = getattr(adapter, "interrupt", None)
        if callable(interrupt):
            try:
                interrupt()
            except Exception:
                pass
        return cancelled

    def cancel_all(self) -> int:
        dispatcher = self._dispatcher
        count = dispatcher.cancel_all() if dispatcher is not None else 0
        with self._lock:
            adapters = list(self._child_adapters.values())
        for adapter in adapters:
            interrupt = getattr(adapter, "interrupt", None)
            if callable(interrupt):
                try:
                    interrupt()
                except Exception:
                    pass
        return count

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(record) for record in self.records.values()]

    # -- dispatch -----------------------------------------------------
    def dispatch(self, request: SubagentRequest) -> SubagentReceipt:
        dispatcher = self._dispatcher
        if dispatcher is None:
            raise RuntimeError("no active parent budget for a subagent")
        child_id = request.label or f"child-{uuid4().hex[:8]}"
        effective = SubagentRequest(
            task=request.task, label=child_id, max_turns=request.max_turns,
            max_request_attempts=request.max_request_attempts,
            max_model_tokens=request.max_model_tokens)
        with self._lock:
            self.records[child_id] = {
                "child_id": child_id, "task": request.task,
                "status": "running", "turns": 0, "usage": {},
                "summary": "", "events": 0,
            }
        self.session.hub.publish("subagent_started", child_id=child_id,
                                 task=request.task[:500])
        receipt = dispatcher.dispatch(effective)
        with self._lock:
            record = self.records.setdefault(child_id, {"child_id": child_id})
            record.update({
                "status": receipt.status, "turns": receipt.turns,
                "usage": dict(receipt.usage or {}),
                "summary": receipt.summary[:500],
            })
        self.session.hub.publish(
            "subagent_receipt", child_id=child_id, status=receipt.status,
            turns=receipt.turns, usage=dict(receipt.usage or {}),
            summary=receipt.summary[:500], run_id=receipt.run_id)
        return receipt

    def _emit(self, kind: str, payload: Mapping[str, Any]) -> None:
        data = dict(payload)
        child_id = str(data.get("child_id") or "")
        if child_id and child_id != "*":
            with self._lock:
                record = self.records.setdefault(child_id, {"child_id": child_id})
                record["status"] = ("cancelling" if kind == "subagent_cancelled"
                                    else record.get("status", "running"))
        self.session.hub.publish("subagent_event", event_kind=kind,
                                 child_id=child_id, payload=data)

    # -- child build --------------------------------------------------
    def _build_child(self, budget: Any, child_id: str,
                     request: SubagentRequest) -> ChildRuntime:
        session = self.session
        child_session_id = f"{session.session_id}-sub-{child_id}"
        if session.store is not None:
            try:
                session.store.create_session(
                    child_session_id,
                    {"kind": "web-subagent", "parent": session.session_id,
                     "child_id": child_id}, [])
            except Exception:
                pass
        messages = [{"role": "system",
                     "content": session.child_system_prompt(SUBAGENT_INSTRUCTION)},
                    {"role": "user", "content": request.task}]
        child_specs = {name: spec for name, spec in self._tool_specs.items()
                       if name != "subagent"}
        child_adapter = session.new_child_adapter()
        with self._lock:
            self._child_adapters[child_id] = child_adapter
        runtime = AgentRuntime(
            child_adapter,
            self._executor,
            messages,
            tool_specs=child_specs,
            hooks=RuntimeHooks(
                on_event=lambda event: self._relay_child_event(child_id, event)),
            session_id=child_session_id,
            max_turns=request.max_turns or session.subagent_max_turns,
            request_budget=budget,
            context_window_tokens=session.context_window,
            compact_budget_tokens=session.compact_budget,
            policy=session.policy,
            workspace=str(session.workspace),
            journal=session.store,
            cancel_event=request.cancel_event,
            parent_run_id=session.active_run_id,
            reasoning_effort=(session.reasoning_effort
                              if session.reasoning_effort not in {"", "auto"} else None),
            model_capabilities=session.capabilities,
            auto_compact=LlmAutoCompactor(
                child_adapter.complete,
                complete_with_context=getattr(
                    child_adapter, "complete_with_context", None)),
        )
        return ChildRuntime(runtime=runtime, session_id=child_session_id)

    def _relay_child_event(self, child_id: str, event: Any) -> None:
        kind = str(getattr(event, "kind", "") or "")
        payload = dict(getattr(event, "payload", {}) or {})
        with self._lock:
            record = self.records.setdefault(child_id, {"child_id": child_id})
            record["events"] = int(record.get("events", 0)) + 1
            if kind == "answer":
                record["status"] = "answered"
                record["summary"] = str(payload.get("text") or "")[:500]
            elif kind in {"runtime_error", "budget_exceeded", "run_stopped"}:
                record["status"] = kind
        compact = {key: payload[key] for key in
                   ("turn", "status", "error", "budget", "tool_calls", "text")
                   if key in payload}
        if "text" in compact:
            compact["text"] = str(compact["text"])[:300]
        self.session.hub.publish("subagent_event", event_kind=kind,
                                 child_id=child_id, payload=compact)


def subagent_tool_result(call: Any, receipt: SubagentReceipt) -> ToolResult:
    return ToolResult(call_id=call.id, name=call.name,
                      output=subagent_receipt_text(receipt))
