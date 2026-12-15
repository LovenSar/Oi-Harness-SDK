"""Parent-owned brokers for isolated subagent runtimes."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from oi_core.contracts import RuntimeEvent, ToolCall, ToolResult
from oi_core.policy import PolicyAction, PolicyDecision, PolicyRequest, arguments_digest
from oi_core.tasks.process_worker_api import (
    JOURNAL_RPC_METHODS,
    from_wire,
    to_wire,
)
from oi_core.tasks.kernel import GLOBAL_CHILD_TOOL_DENY
from oi_core.tools import ToolSpec


class ParentSubagentBroker:
    """Keep one child's policy, executor and journal behind its parent process."""

    def __init__(self, *, child_id: str, session_id: str, workspace: str,
                 tool_specs: Mapping[str, ToolSpec], executor: Any, policy: Any,
                 cancel_event: Any, journal: Callable[[], Any]) -> None:
        self.child_id = child_id
        self.session_id = session_id
        self.workspace = str(workspace)
        self.tool_specs = dict(tool_specs)
        self.executor = executor
        self.policy = policy
        self.cancel_event = cancel_event
        self._journal_getter = journal
        self._run_id = ""

    def __call__(self, operation: str, payload: Mapping[str, Any]) -> Any:
        if operation == "policy":
            return self._authorize(payload)
        if operation == "tool":
            return self._execute_tool(payload)
        if operation == "journal":
            return self._journal_call(payload)
        raise ValueError(f"unsupported child RPC operation: {operation}")

    def _context(self, payload: Mapping[str, Any]) -> tuple[ToolCall, ToolSpec, str]:
        call = from_wire(payload.get("call"))
        if not isinstance(call, ToolCall):
            raise ValueError("child RPC did not contain a valid tool call")
        session_id = payload.get("session_id")
        run_id = payload.get("run_id")
        workspace = payload.get("workspace")
        if session_id != self.session_id or workspace != self.workspace:
            raise ValueError("child RPC session or workspace does not match its owner")
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("child RPC run id is missing")
        if self._run_id and self._run_id != run_id:
            raise ValueError("child RPC run id does not match the active child run")
        self._run_id = run_id
        spec = self.tool_specs.get(call.name)
        if (spec is None or call.name in GLOBAL_CHILD_TOOL_DENY
                or call.name.startswith("subagent_")):
            raise ValueError(f"child tool is not allowed: {call.name}")
        return call, spec, run_id

    def _policy_decision(self, call: ToolCall, spec: ToolSpec,
                         run_id: str) -> PolicyDecision:
        decision = self.policy.authorize(PolicyRequest(
            self.session_id, run_id, self.workspace, call, spec))
        if not isinstance(decision, PolicyDecision):
            raise TypeError("parent policy did not return PolicyDecision")
        if (decision.call_id != call.id or decision.tool_name != call.name
                or decision.arguments_sha256 != arguments_digest(call)
                or decision.workspace != self.workspace):
            raise ValueError("parent policy decision did not match the child call")
        return decision

    def _authorize(self, payload: Mapping[str, Any]) -> Any:
        call, spec, run_id = self._context(payload)
        return to_wire(self._policy_decision(call, spec, run_id))

    def _execute_tool(self, payload: Mapping[str, Any]) -> Any:
        call, spec, run_id = self._context(payload)
        decision = self._policy_decision(call, spec, run_id)
        if decision.action != PolicyAction.ALLOW:
            status = ("approval_required"
                      if decision.action == PolicyAction.REQUIRE_APPROVAL else "rejected")
            if status == "approval_required":
                journal = self._journal_getter()
                if journal is not None:
                    journal.record_approval_request(
                        self.session_id, run_id, call, decision)
            return to_wire(ToolResult(
                call.id, call.name,
                "Approval required; tool was not executed"
                if status == "approval_required" else "Tool not authorized",
                status, decision.reason))

        effect = getattr(spec.effect, "value", spec.effect)
        side_effecting = effect in {"write", "irreversible", "unknown"}
        if self.cancel_event.is_set():
            return to_wire(ToolResult(
                call.id, call.name, "", "cancelled",
                "[not started] parent cancelled before tool execution", False))

        execute_with_cancel = getattr(self.executor, "execute_with_cancel", None)
        if side_effecting and not callable(execute_with_cancel):
            return to_wire(ToolResult(
                call.id, call.name, "", "rejected",
                "[not started] executor lacks cancellable side-effect support", False))
        result = (execute_with_cancel(call, self.cancel_event)
                  if callable(execute_with_cancel) else self.executor.execute(call))
        if isinstance(result, str):
            result = ToolResult(call.id, call.name, result)
        if not isinstance(result, ToolResult):
            raise TypeError("parent tool executor must return ToolResult or text")
        if result.call_id != call.id or result.name != call.name:
            raise ValueError("parent tool executor returned a mismatched result")
        if self.cancel_event.is_set() and result.status not in {"not_started", "rejected"}:
            result = ToolResult(
                result.call_id, result.name, result.output, "cancelled",
                "parent cancelled while the tool RPC was active",
                result.side_effect_unknown or side_effecting,
                result.artifact_uri, result.exit_code)
        elif (result.status in {"failed", "cancelled"}
              and side_effecting and not result.side_effect_unknown
              and "not_started" not in result.error.lower()):
            result = ToolResult(
                result.call_id, result.name, result.output, result.status,
                result.error, True, result.artifact_uri, result.exit_code)
        return to_wire(result)

    def _journal_call(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        method = payload.get("method")
        if not isinstance(method, str) or method not in JOURNAL_RPC_METHODS:
            raise ValueError("child journal method is not allowed")
        args = from_wire(payload.get("args") or [])
        kwargs = from_wire(payload.get("kwargs") or {})
        if not isinstance(args, list) or not isinstance(kwargs, Mapping):
            raise ValueError("child journal arguments are malformed")
        self._check_journal_scope(method, args, kwargs)
        journal = self._journal_getter()
        if journal is None:
            raise RuntimeError("child journal is not available")
        value = getattr(journal, method)(*args, **dict(kwargs))
        return {"ok": True, "value": to_wire(value)}

    def _check_journal_scope(self, method: str, args: list[Any],
                             kwargs: Mapping[str, Any]) -> None:
        def session_id(value: Any) -> None:
            if value != self.session_id:
                raise ValueError("child journal session id does not match its owner")

        def run_id(value: Any) -> None:
            if not isinstance(value, str) or not value:
                raise ValueError("child journal run id is missing")
            if self._run_id and value != self._run_id:
                raise ValueError("child journal run id does not match its owner")
            if not self._run_id:
                self._run_id = value

        if method in {"begin_run", "commit_model_response", "commit_tool_results",
                      "finish_run"}:
            if len(args) < 2:
                raise ValueError(f"journal {method} is missing its run identity")
            session_id(args[0])
            run_id(args[1])
            return
        if method == "append_messages":
            if not args:
                raise ValueError("journal append_messages is missing its session id")
            session_id(args[0])
            candidate = kwargs.get("run_id")
            if candidate is None and len(args) > 2:
                candidate = args[2]
            if candidate is not None:
                run_id(candidate)
            return
        if method in {"start_tool_calls", "finish_tool_call"}:
            if not args:
                raise ValueError(f"journal {method} is missing its run id")
            run_id(args[0])
            return
        if method == "record_approval_request":
            if len(args) < 2:
                raise ValueError("journal approval record is missing its identity")
            session_id(args[0])
            run_id(args[1])
            return
        if method == "message_max_ordinal":
            if not args:
                raise ValueError("journal ordinal read is missing its session id")
            session_id(args[0])
            return
        if method == "save_checkpoint":
            if not args:
                raise ValueError("journal checkpoint is missing its session id")
            session_id(args[0])
            candidate = kwargs.get("run_id")
            if len(args) > 1 and isinstance(args[1], str):
                candidate = args[1]
            if candidate is not None:
                run_id(candidate)
            return
        if method == "append_event":
            if not args or not isinstance(args[0], RuntimeEvent):
                raise ValueError("journal event has an invalid type")
            session_id(args[0].session_id)
            run_id(args[0].run_id)
            return
        if method == "append_events":
            if not args or not isinstance(args[0], list):
                raise ValueError("journal event batch has an invalid type")
            for event in args[0]:
                if not isinstance(event, RuntimeEvent):
                    raise ValueError("journal event batch contains an invalid event")
                session_id(event.session_id)
                run_id(event.run_id)
