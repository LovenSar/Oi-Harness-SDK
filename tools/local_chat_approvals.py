"""Approval interactions for the durable local chat session."""
from __future__ import annotations

from copy import deepcopy
import time
from typing import Any

from agent_runtime.approval_resume import ApprovalResumer
from agent_runtime.contracts import RunResult, ToolCall, ToolResult
from agent_runtime.engine import AgentRuntime, RuntimeHooks
from agent_runtime.legacy import LegacyModelAdapter
from agent_runtime.storage import RuntimeStoreError

from local_chat_tools import ChatToolExecutor


MAX_TRACE = 8000


class ChatApprovalMixin:
    def pending_approvals(self) -> list[dict]:
        if self.store is None:
            return []
        pending = []
        for run in self.store.list_runs(self.session_id):
            pending.extend(item for item in self.store.list_approval_requests(run["run_id"])
                           if item["status"] == "pending")
        return pending

    def reject_tool_call(self, source_run_id: str, call_id: str,
                         rejected_by: str = "local-user") -> dict | None:
        if self.store is None:
            raise RuntimeStoreError("approval decision requires the runtime journal")
        with self._lock:
            if self._busy:
                raise RuntimeStoreError("cannot reject a tool while a run is active")
            if self._shutting_down:
                raise RuntimeStoreError("cannot reject a tool while the session is shutting down")
            self._busy = True
        outcome = None
        error = ""
        try:
            outcome = self.store.reject_approval_request(
                self.session_id, source_run_id, call_id, rejected_by)
            self.messages[:] = self.store.load_messages(self.session_id)
            self._approval_only = outcome["session_status"] == "waiting_approval"
        except RuntimeStoreError as exc:
            error = str(exc)
        finally:
            with self._lock:
                self._busy = False
                try:
                    self._push({"kind": "approval_state"})
                except RuntimeStoreError:
                    pass
        if error:
            self._record([], {"kind": "error", "text": error})
            return None
        self._record([], {"kind": "note", "text":
                          f"Approval denied for call {call_id}; the tool was not executed."})
        return outcome

    def approve_tool_call(self, source_run_id: str, call_id: str,
                          approved_by: str = "local-user") -> RunResult | None:
        """Approve and execute one persisted call, then refresh the conversation."""
        if self.store is None:
            raise RuntimeStoreError("approval continuation requires the runtime journal")
        with self._lock:
            if self._busy:
                raise RuntimeStoreError("cannot approve a tool while a run is active")
            if self._shutting_down:
                raise RuntimeStoreError("cannot approve a tool while the session is shutting down")
            self._busy = True
            self._cancel_event.clear()
        events: list[dict] = []
        calls_by_id: dict[str, ToolCall] = {}
        results_by_id: dict[str, ToolResult] = {}

        def on_response(response):
            calls_by_id.update((call.id, call) for call in response.tool_calls)
            reasoning = str(response.reasoning or "").strip()[:MAX_TRACE]
            if reasoning:
                self._record(events, {"kind": "think", "text": reasoning})

        def on_event(event):
            if event.kind == "tool_completed":
                completed_id = str(event.payload.get("call_id", ""))
                call, result = calls_by_id.get(completed_id), results_by_id.get(completed_id)
                if call and result:
                    detail = str(call.arguments.get("command") or call.arguments.get("path")
                                 or call.arguments.get("query") or call.arguments.get("name")
                                 or call.arguments.get("challenge_id")
                                 or call.arguments.get("action") or "")
                    self._record(events, {"kind": "tool", "name": call.name,
                                          "detail": detail[:500], "output": result.output})
            elif event.kind == "needs_reconciliation":
                self._record(events, {"kind": "error", "text":
                                      "Tool outcome is unknown; inspect external effects before continuing."})
            elif event.kind == "runtime_error":
                self._record(events, {"kind": "error",
                                      "text": str(event.payload.get("error", "runtime error"))})

        def after_history(messages):
            note = self.maybe_compact(messages)
            if note:
                self._record(events, {"kind": "note", "text": note})

        runtime = AgentRuntime(
            LegacyModelAdapter(self.agent), ChatToolExecutor(self, calls_by_id, results_by_id),
            deepcopy(self.messages),
            # The resumed call is authorized against the registered spec, so the
            # continuation runtime needs the same tool surface as the run that
            # asked for approval.
            tool_specs=self.tool_specs,
            hooks=RuntimeHooks(on_event=on_event, on_response=on_response,
                               after_results=after_history, history_lock=self._lock),
            session_id=self.session_id, deadline=(
                time.monotonic() + self.run_timeout_seconds
                if self.run_timeout_seconds is not None else None),
            journal=self.store, policy=self.policy, workspace=str(self.work.resolve()),
            cancel_event=self._cancel_event,
        )
        try:
            result = ApprovalResumer(runtime).resume(source_run_id, call_id, approved_by)
            self._record(events, {"kind": "note",
                                  "text": f"Approval continuation ended: {result.status.value}"})
            return result
        except (RuntimeStoreError, ValueError) as exc:
            self._record(events, {"kind": "error", "text": str(exc)})
            return None
        finally:
            try:
                self.messages[:] = self.store.load_messages(self.session_id)
                self._approval_only = (self.store.get_session(self.session_id)["status"] ==
                                       "waiting_approval")
            except RuntimeStoreError:
                self._approval_only = True
            with self._lock:
                self._busy = False
                try:
                    self._push({"kind": "approval_state"})
                except RuntimeStoreError:
                    pass
