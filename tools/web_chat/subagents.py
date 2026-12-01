"""Subagent bridge for the web console.

Four model-facing tools map to child AgentRuntimes, each with its own
conversation, budget and cancel event: ``subagent`` waits for one receipt,
while ``subagent_start``/``subagent_result``/``subagent_cancel`` expose a
run-scoped handle. Child events are relayed to the parent SSE stream with a
``child_id`` so the UI can show and stop each child.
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
    SubagentFuture,
    SubagentReceipt,
    SubagentRequest,
)
from oi_core.tools import ToolEffect, ToolSpec
from ..subagent_tools import child_tool_specs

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
SUBAGENT_START_TOOL_SPEC = ToolSpec(
    "subagent_start", ("task",),
    ("label", "max_turns", "max_request_attempts", "max_model_tokens"),
    effect=ToolEffect.WRITE, capabilities=("subagent.dispatch",),
    max_output_chars=1000, concurrent_safe=True)
SUBAGENT_RESULT_TOOL_SPEC = ToolSpec(
    "subagent_result", ("child_id",), read_only=True, parallel_safe=True,
    effect=ToolEffect.READ, capabilities=("subagent.dispatch",),
    max_output_chars=8000)
SUBAGENT_CANCEL_TOOL_SPEC = ToolSpec(
    "subagent_cancel", ("child_id",), effect=ToolEffect.WRITE,
    capabilities=("subagent.dispatch",), max_output_chars=1000)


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
        self._lock = threading.RLock()
        self.records: dict[str, dict[str, Any]] = {}
        self._futures: dict[str, SubagentFuture] = {}
        self._child_adapters: dict[str, Any] = {}

    # -- lifecycle ----------------------------------------------------
    def bind(self, budget: Any, parent_run_id: str) -> None:
        """Attach the current run's budget; a new budget gets a new dispatcher."""
        with self._lock:
            if self._dispatcher is not None and self._budget is budget:
                return
            if self._futures:
                raise RuntimeError("previous subagent run was not finalized")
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
        key = str(child_id or "").strip()
        with self._lock:
            future = self._futures.get(key)
            adapter = self._child_adapters.get(key)
            dispatcher = self._dispatcher
        if future is None or future.done():
            return False
        cancelled = (dispatcher.cancel(key) if dispatcher is not None
                     else future.cancel())
        if not cancelled:
            return False
        # Non-OpenAI child adapters may alias the parent adapter. Its interrupt
        # method is global, so only interrupt a genuinely separate child object.
        if adapter is not getattr(self.session, "adapter", None):
            interrupt = getattr(adapter, "interrupt", None)
            if callable(interrupt):
                try:
                    interrupt()
                except Exception:
                    pass
        return True

    def cancel_all(self) -> int:
        with self._lock:
            pending = [future.child_id for future in self._futures.values()
                       if not future.done()]
        return sum(int(self.cancel(child_id)) for child_id in pending)

    def finish_run(self) -> None:
        """Cancel and join children before releasing the parent run budget."""
        self.cancel_all()
        with self._lock:
            futures = list(self._futures.items())
        for child_id, future in futures:
            try:
                receipt = future.result()
            except BaseException as exc:
                self._record_failure(child_id, exc)
            else:
                self._record_receipt(receipt)
        with self._lock:
            self._futures.clear()
            self._child_adapters.clear()

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(record) for record in self.records.values()]

    # -- dispatch -----------------------------------------------------
    def _record_receipt(self, receipt: SubagentReceipt) -> None:
        with self._lock:
            record = self.records.setdefault(
                receipt.child_id, {"child_id": receipt.child_id})
            publish = not record.get("receipt_published", False)
            record.update({
                "status": receipt.status, "turns": receipt.turns,
                "usage": dict(receipt.usage or {}),
                "summary": receipt.summary[:500],
                "receipt_published": True,
            })
        if publish:
            self.session.hub.publish(
                "subagent_receipt", child_id=receipt.child_id,
                status=receipt.status, turns=receipt.turns,
                usage=dict(receipt.usage or {}),
                summary=receipt.summary[:500], run_id=receipt.run_id)

    def _record_failure(self, child_id: str, error: BaseException) -> None:
        text = f"{type(error).__name__}: {error}"[:1000]
        with self._lock:
            record = self.records.setdefault(child_id, {"child_id": child_id})
            publish = not record.get("receipt_published", False)
            record.update({"status": "failed", "error": text,
                           "receipt_published": True})
        if publish:
            self.session.hub.publish("subagent_receipt", child_id=child_id,
                                     status="failed", error=text)

    def _start(self, request: SubagentRequest, *, unique_label: bool) -> SubagentFuture:
        dispatcher = self._dispatcher
        if dispatcher is None:
            raise RuntimeError("no active parent budget for a subagent")
        requested_label = str(request.label or "").strip()
        if unique_label:
            prefix = requested_label[:55] or "child"
            child_id = f"{prefix}-{uuid4().hex[:8]}"
        else:
            child_id = requested_label or f"child-{uuid4().hex[:8]}"
        effective = SubagentRequest(
            task=request.task, label=child_id, max_turns=request.max_turns,
            max_request_attempts=request.max_request_attempts,
            max_model_tokens=request.max_model_tokens)
        with self.session.lock:
            if self.session.cancel_event.is_set():
                raise RuntimeError("parent run is cancelling")
            with self._lock:
                self.records[child_id] = {
                    "child_id": child_id, "task": request.task,
                    "status": "running", "turns": 0, "usage": {},
                    "summary": "", "events": 0,
                }
                self.session.hub.publish("subagent_started", child_id=child_id,
                                         task=request.task[:500])
                try:
                    future = dispatcher.dispatch_async(effective)
                except Exception as exc:
                    self._record_failure(child_id, exc)
                    raise
                self._futures[child_id] = future
        return future

    def start(self, request: SubagentRequest) -> SubagentFuture:
        return self._start(request, unique_label=True)

    def result(self, child_id: str) -> tuple[str, SubagentReceipt | None, str]:
        key = str(child_id or "").strip()
        with self._lock:
            future = self._futures.get(key)
        if future is None:
            return "unknown", None, ""
        if not future.done():
            return "running", None, ""
        try:
            receipt = future.result(timeout=0)
        except BaseException as exc:
            self._record_failure(key, exc)
            return "failed", None, f"{type(exc).__name__}: {exc}"[:1000]
        self._record_receipt(receipt)
        return receipt.status, receipt, ""

    def dispatch(self, request: SubagentRequest) -> SubagentReceipt:
        future = self._start(request, unique_label=False)
        try:
            receipt = future.result()
        except BaseException as exc:
            self._record_failure(future.child_id, exc)
            raise
        self._record_receipt(receipt)
        with self._lock:
            self._futures.pop(future.child_id, None)
        return receipt

    def _emit(self, kind: str, payload: Mapping[str, Any]) -> None:
        data = dict(payload)
        child_id = str(data.get("child_id") or "")
        if child_id and child_id != "*":
            with self._lock:
                record = self.records.setdefault(child_id, {"child_id": child_id})
                if kind == "subagent_cancelled":
                    record["status"] = "cancelling"
                elif kind == "subagent_receipt":
                    record.update({
                        "status": str(data.get("status") or "completed"),
                        "turns": int(data.get("turns") or 0),
                        "usage": dict(data.get("usage") or {}),
                    })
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
        child_specs = child_tool_specs(self._tool_specs)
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
