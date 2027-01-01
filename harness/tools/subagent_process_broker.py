"""Parent-owned brokers for isolated subagent runtimes."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
import secrets
import threading
from typing import Any

from oi_core.contracts import RuntimeEvent, ToolCall, ToolResult
from oi_core.policy import PolicyAction, PolicyDecision, PolicyRequest, arguments_digest
from oi_core.tasks.process_worker_api import (
    JOURNAL_RPC_METHODS,
    from_wire,
    to_wire,
)
from oi_core.tasks.kernel import GLOBAL_CHILD_TOOL_DENY
from oi_core.engineer_envelope import path_allowlist_allowed
from oi_core.tools import TOOL_SPECS, ToolInputContract, ToolSpec, validate_tool_call
from oi_core.tools._core import normalize_tool_arguments, validate_spec_call


_MAX_PREFLIGHT_GRANTS = 128


@dataclass(frozen=True)
class _PreflightGrant:
    receipt: str
    call_id: str
    tool_name: str
    run_id: str
    spec: ToolSpec
    arguments_sha256: str
    original_arguments: Mapping[str, Any]
    dispatched: bool = False


class ParentSubagentBroker:
    """Keep one child's policy, executor and journal behind its parent process."""

    def __init__(self, *, child_id: str, session_id: str, workspace: str,
                 tool_specs: Mapping[str, ToolSpec], executor: Any, policy: Any,
                 cancel_event: Any, journal: Callable[[], Any],
                 path_allowlist: tuple[str, ...] | None = None,
                 on_tool_result: Callable[[ToolCall, ToolResult], Any] | None = None,
                 on_approval: Callable[[str, ToolCall, PolicyDecision,
                                        Mapping[str, Any]], bool] | None = None,
                 ) -> None:
        self.child_id = child_id
        self.session_id = session_id
        self.workspace = str(workspace)
        self.tool_specs = dict(tool_specs)
        self.executor = executor
        self.policy = policy
        self.cancel_event = cancel_event
        self.path_allowlist = path_allowlist
        self.on_tool_result = on_tool_result
        self.on_approval = on_approval
        self._approved_calls: set[tuple[str, str]] = set()
        self._journal_getter = journal
        self._run_id = ""
        self._preflight_by_call_id: dict[tuple[str, str], _PreflightGrant] = {}
        self._preflight_lock = threading.RLock()

    def __call__(self, operation: str, payload: Mapping[str, Any]) -> Any:
        if operation == "tool_preflight":
            return self._preflight_tool(payload)
        if operation == "policy":
            return self._authorize(payload)
        if operation == "tool":
            return self._execute_tool_observed(payload)
        if operation == "journal":
            return self._journal_call(payload)
        raise ValueError(f"unsupported child RPC operation: {operation}")

    def _execute_tool_observed(self, payload: Mapping[str, Any]) -> Any:
        """Observe one parent-owned result without joining any public channel."""
        wire_result = self._execute_tool(payload)
        callback = self.on_tool_result
        if callback is None:
            return wire_result
        try:
            call = self._copy_call(self._tool_call_from_wire(payload.get("call")))
            result = from_wire(wire_result)
            if isinstance(result, ToolResult):
                callback(call, result)
        except Exception:
            # Evidence observers are optional and must never alter RPC semantics.
            pass
        return wire_result

    def _context(self, payload: Mapping[str, Any]) -> tuple[ToolCall, ToolSpec, str]:
        if type(payload) is not dict:
            raise ValueError("child RPC payload must be a plain data object")
        call = self._tool_call_from_wire(payload.get("call"))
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
        if (spec is None or spec.name != call.name
                or call.name in GLOBAL_CHILD_TOOL_DENY
                or call.name.startswith("subagent_")):
            raise ValueError(f"child tool is not allowed: {call.name}")
        return call, spec, run_id

    def _check_path_allowlist(self, call: ToolCall) -> None:
        if self.path_allowlist is None or call.name not in {
                "read_file", "write_file", "list_dir"}:
            return
        requested_path = call.arguments.get("path")
        if (not isinstance(requested_path, str)
                or not path_allowlist_allowed(
                    self.path_allowlist, self.workspace, requested_path)):
            raise ValueError("tool path is outside the engineer allowlist")

    @classmethod
    def _plain_wire_data(cls, value: Any) -> Any:
        if value is None or type(value) in (str, bool, int, float):
            return value
        if type(value) is dict:
            if any(type(key) is not str for key in value):
                raise ValueError("tool arguments contain a non-text object key")
            return {key: cls._plain_wire_data(item)
                    for key, item in value.items()}
        if type(value) is list:
            return [cls._plain_wire_data(item) for item in value]
        raise ValueError("tool arguments must contain only plain wire data")

    @classmethod
    def _tool_call_from_wire(cls, value: Any) -> ToolCall:
        if (type(value) is not dict
                or type(value.get("__type__")) is not str
                or value.get("__type__") != "ToolCall"):
            raise ValueError("child RPC did not contain a plain tool call record")
        raw_arguments = value["arguments"] if "arguments" in value else {}
        arguments = cls._plain_wire_data(raw_arguments)
        if not isinstance(arguments, Mapping):
            raise ValueError("child tool call arguments are not an object")
        call_id = value.get("id")
        name = value.get("name")
        ordinal = value.get("ordinal", 0)
        if ordinal is None:
            ordinal = 0
        domain = value.get("domain", "")
        domain_operation_id = value.get("domain_operation_id", "")
        if domain is None:
            domain = ""
        if domain_operation_id is None:
            domain_operation_id = ""
        if (type(call_id) is not str or type(name) is not str
                or type(ordinal) is not int or type(domain) is not str
                or type(domain_operation_id) is not str):
            raise ValueError("child tool call record has invalid field types")
        return ToolCall(
            id=call_id, name=name, arguments=arguments, ordinal=ordinal,
            domain=domain, domain_operation_id=domain_operation_id,
            argument_error=value.get("argument_error", ""))

    @staticmethod
    def _wire_call_id(payload: Any) -> str | None:
        if type(payload) is not dict:
            return None
        wire_call = payload.get("call")
        if type(wire_call) is not dict:
            return None
        call_id = wire_call.get("id")
        return call_id if type(call_id) is str and call_id.strip() else None

    @staticmethod
    def _input_contract(spec: ToolSpec) -> ToolInputContract | None:
        try:
            contract = spec.input_contract
        except Exception as exc:
            raise ValueError("parent tool input contract is unavailable") from exc
        if contract is not None and not isinstance(contract, ToolInputContract):
            raise ValueError("parent tool input contract is invalid")
        return contract

    @staticmethod
    def _copy_call(call: ToolCall) -> ToolCall:
        return replace(call, arguments=deepcopy(dict(call.arguments)))

    @staticmethod
    def _arguments_sha256(call: ToolCall) -> str:
        try:
            return arguments_digest(call)
        except Exception as exc:
            raise ValueError("tool arguments are not canonical JSON data") from exc

    @staticmethod
    def _validate_arguments(call: ToolCall, spec: ToolSpec) -> dict[str, Any]:
        if call.argument_error:
            raise ValueError("tool call contains an argument parsing error")
        arguments = dict(call.arguments)
        normalized: dict[str, Any] = {}
        try:
            if TOOL_SPECS.get(call.name) is spec:
                if "tool" in arguments:
                    raise ValueError("tool arguments contain a reserved field")
                validation_call = {"tool": call.name, **arguments}
                error = validate_tool_call(
                    validation_call, normalize_compatibility=False,
                    normalized_target=normalized)
            else:
                error = validate_spec_call(
                    spec, arguments, normalize_compatibility=False,
                    normalized_target=normalized)
        except Exception:
            raise ValueError("parent tool input validation failed") from None
        if error is not None:
            raise ValueError(error)
        return normalized

    def _store_preflight(self, grant: _PreflightGrant) -> None:
        key = (grant.run_id, grant.call_id)
        with self._preflight_lock:
            previous = self._preflight_by_call_id.get(key)
            if previous is not None and previous.dispatched:
                raise ValueError("tool call id was already dispatched")
            if (previous is None
                    and len(self._preflight_by_call_id) >= _MAX_PREFLIGHT_GRANTS):
                raise ValueError("parent preflight capacity is exhausted")
            self._preflight_by_call_id[key] = grant

    def _preflight_tool(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        call_id = self._wire_call_id(payload)
        if type(payload) is not dict:
            return {
                "ok": False,
                "call_id": None,
                "error": "tool preflight request must be a plain data object",
            }
        try:
            with self._preflight_lock:
                call, spec, run_id = self._context(payload)
                self._check_path_allowlist(call)
                self._input_contract(spec)
                key = (run_id, call.id)
                previous = self._preflight_by_call_id.get(key)
                prior_receipt = payload.get("previous_preflight")
                if previous is not None and previous.dispatched:
                    raise ValueError("tool call id was already dispatched")
                if previous is None:
                    if prior_receipt is not None:
                        raise ValueError("previous tool preflight is no longer active")
                    if len(self._preflight_by_call_id) >= _MAX_PREFLIGHT_GRANTS:
                        raise ValueError("parent preflight capacity is exhausted")
                else:
                    if (type(prior_receipt) is not dict
                            or set(prior_receipt) != {"receipt", "arguments_sha256"}
                            or prior_receipt.get("receipt") != previous.receipt
                            or prior_receipt.get("arguments_sha256")
                            != previous.arguments_sha256):
                        raise ValueError("an active tool preflight must be replaced by receipt")
                    self._preflight_by_call_id.pop(key, None)
                if call.argument_error:
                    raise ValueError("tool call contains an argument parsing error")
                original_arguments = payload.get("original_arguments", call.arguments)
                original_arguments = self._plain_wire_data(original_arguments)
                if not isinstance(original_arguments, Mapping):
                    raise ValueError("original tool arguments must be an object")
                try:
                    normalized_arguments = normalize_tool_arguments(
                        spec, dict(call.arguments))
                except Exception:
                    raise ValueError("tool argument normalization failed") from None
                normalized_call = replace(
                    call, arguments=deepcopy(normalized_arguments))
                try:
                    validated_arguments = self._validate_arguments(normalized_call, spec)
                except Exception:
                    raise ValueError("tool input validation failed") from None
                normalized_call = replace(
                    normalized_call, arguments=deepcopy(validated_arguments))
                self._check_path_allowlist(normalized_call)
                arguments_sha256 = self._arguments_sha256(normalized_call)
                normalized_call_wire = to_wire(normalized_call)
                receipt = secrets.token_urlsafe(24)
                self._store_preflight(_PreflightGrant(
                    receipt, call.id, call.name, run_id, spec, arguments_sha256,
                    deepcopy(dict(original_arguments))))
                return {
                    "ok": True,
                    "call_id": call.id,
                    "normalized_call": normalized_call_wire,
                    "preflight": {
                        "receipt": receipt,
                        "arguments_sha256": arguments_sha256,
                    },
                }
        except Exception as exc:
            message = (str(exc).strip() if type(exc) is ValueError else
                       "tool preflight failed") or "tool preflight failed"
            return {
                "ok": False,
                "call_id": call_id,
                "error": message[:1000],
            }

    def _validated_arguments_sha256(
            self, call: ToolCall, spec: ToolSpec, run_id: str,
            payload: Mapping[str, Any]) -> str:
        preflight = payload.get("preflight")
        if (type(preflight) is not dict
                or set(preflight) != {"receipt", "arguments_sha256"}):
            raise ValueError("tool preflight receipt is malformed")
        receipt = preflight.get("receipt")
        declared_digest = preflight.get("arguments_sha256")
        if not isinstance(receipt, str) or not receipt:
            raise ValueError("tool preflight receipt is missing")
        if not isinstance(declared_digest, str) or not declared_digest:
            raise ValueError("tool preflight argument digest is missing")
        key = (run_id, call.id)
        with self._preflight_lock:
            grant = self._preflight_by_call_id.get(key)
        if grant is None:
            raise ValueError("tool call has no active parent preflight")
        if grant.dispatched:
            raise ValueError("tool preflight receipt was already used for execution")
        if (grant.call_id != call.id or grant.tool_name != call.name
                or grant.run_id != run_id or grant.spec is not spec):
            raise ValueError("tool preflight does not match the parent call contract")
        actual_digest = self._arguments_sha256(call)
        if (receipt != grant.receipt or declared_digest != grant.arguments_sha256
                or actual_digest != grant.arguments_sha256):
            raise ValueError("tool arguments do not match the parent preflight")
        return actual_digest

    def _consume_preflight(self, call: ToolCall, spec: ToolSpec, run_id: str,
                           payload: Mapping[str, Any],
                           arguments_sha256: str) -> None:
        preflight = payload.get("preflight")
        if preflight is None:
            return
        if (type(preflight) is not dict
                or set(preflight) != {"receipt", "arguments_sha256"}):
            raise ValueError("tool preflight receipt is malformed")
        receipt = preflight.get("receipt")
        declared_digest = preflight.get("arguments_sha256")
        if type(receipt) is not str or type(declared_digest) is not str:
            raise ValueError("tool preflight receipt fields are invalid")
        actual_digest = self._arguments_sha256(call)
        key = (run_id, call.id)
        with self._preflight_lock:
            grant = self._preflight_by_call_id.get(key)
            if grant is None:
                raise ValueError("tool call has no active parent preflight")
            if grant.dispatched:
                raise ValueError("tool preflight receipt was already used for execution")
            if (grant.call_id != call.id or grant.tool_name != call.name
                    or grant.run_id != run_id or grant.spec is not spec
                    or receipt != grant.receipt
                    or declared_digest != grant.arguments_sha256
                    or arguments_sha256 != grant.arguments_sha256
                    or actual_digest != grant.arguments_sha256):
                raise ValueError("tool arguments do not match the parent preflight")
            self._preflight_by_call_id[key] = replace(grant, dispatched=True)

    def _policy_decision(self, call: ToolCall, spec: ToolSpec,
                         run_id: str, arguments_sha256: str) -> PolicyDecision:
        policy_call = self._copy_call(call)
        if self._arguments_sha256(policy_call) != arguments_sha256:
            raise ValueError("policy call does not match the parent preflight")
        try:
            decision = self.policy.authorize(PolicyRequest(
                self.session_id, run_id, self.workspace, policy_call, spec))
        except Exception:
            raise ValueError("parent tool policy failed closed") from None
        if not isinstance(decision, PolicyDecision):
            raise TypeError("parent policy did not return PolicyDecision")
        if self._arguments_sha256(policy_call) != arguments_sha256:
            raise ValueError("parent policy changed the preflighted tool arguments")
        if (decision.call_id != call.id or decision.tool_name != call.name
                or decision.arguments_sha256 != arguments_sha256
                or decision.workspace != self.workspace):
            raise ValueError("parent policy decision did not match the child call")
        with self._preflight_lock:
            if (run_id, call.id) in self._approved_calls:
                decision = replace(
                    decision, action=PolicyAction.ALLOW,
                    reason="approved by web user")
        return decision

    def _authorize(self, payload: Mapping[str, Any]) -> Any:
        call, spec, run_id = self._context(payload)
        self._check_path_allowlist(call)
        arguments_sha256 = self._validated_arguments_sha256(
            call, spec, run_id, payload)
        decision = self._policy_decision(call, spec, run_id, arguments_sha256)
        if (self._validated_arguments_sha256(
                call, spec, run_id, payload) != arguments_sha256):
            raise ValueError("tool arguments changed after policy authorization")
        if decision.action == PolicyAction.REQUIRE_APPROVAL \
                and self.on_approval is not None:
            try:
                approved = bool(self.on_approval(
                    run_id, call, decision, call.arguments))
            except Exception:
                approved = False
            if approved:
                with self._preflight_lock:
                    self._approved_calls.add((run_id, call.id))
                decision = replace(
                    decision, action=PolicyAction.ALLOW,
                    reason="approved by web user")
        return to_wire(decision)

    def _execute_tool(self, payload: Mapping[str, Any]) -> Any:
        call, spec, run_id = self._context(payload)
        try:
            self._check_path_allowlist(call)
        except Exception as exc:
            return to_wire(ToolResult(
                call.id, call.name, "", "rejected", str(exc)[:1000], False))
        try:
            arguments_sha256 = self._validated_arguments_sha256(
                call, spec, run_id, payload)
            decision = self._policy_decision(
                call, spec, run_id, arguments_sha256)
            if (self._validated_arguments_sha256(
                    call, spec, run_id, payload) != arguments_sha256):
                raise ValueError("tool arguments changed after policy authorization")
        except Exception as exc:
            message = ("parent tool policy failed closed"
                       if str(exc) == "parent tool policy failed closed" else
                       str(exc).strip() or "parent tool operation failed")
            return to_wire(ToolResult(
                call.id, call.name, "", "rejected", message[:1000], False))
        if decision.action != PolicyAction.ALLOW:
            status = ("approval_required"
                      if decision.action == PolicyAction.REQUIRE_APPROVAL else "rejected")
            if status == "approval_required":
                journal = self._journal_getter()
                with self._preflight_lock:
                    grant = self._preflight_by_call_id.get((run_id, call.id))
                if grant is None:
                    return to_wire(ToolResult(
                        call.id, call.name, "", "rejected",
                        "parent preflight grant is unavailable", False))
                resolver = self.on_approval
                if resolver is not None:
                    try:
                        approved = bool(resolver(
                            run_id, call, decision, grant.original_arguments))
                    except Exception:
                        approved = False
                    if approved:
                        decision = replace(
                            decision, action=PolicyAction.ALLOW,
                            reason="approved by web user")
                    else:
                        return to_wire(ToolResult(
                            call.id, call.name,
                            "Approval required; tool was not executed",
                            status, decision.reason))
                elif journal is not None:
                    try:
                        journal.record_approval_request(
                            self.session_id, run_id, call, decision,
                            original_arguments=grant.original_arguments)
                    except Exception:
                        return to_wire(ToolResult(
                            call.id, call.name,
                            "Approval request could not be stored",
                            "not_started", "approval request persistence failed", False))
            if decision.action != PolicyAction.ALLOW:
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
        try:
            execution_call = self._copy_call(call)
            if self._arguments_sha256(execution_call) != arguments_sha256:
                raise ValueError("tool arguments changed before executor dispatch")
            self._consume_preflight(
                call, spec, run_id, payload, arguments_sha256)
            with self._preflight_lock:
                self._approved_calls.discard((run_id, call.id))
        except Exception as exc:
            message = str(exc).strip() or type(exc).__name__
            return to_wire(ToolResult(
                call.id, call.name, "", "rejected", message[:1000], False))
        result = (execute_with_cancel(execution_call, self.cancel_event)
                  if callable(execute_with_cancel)
                  else self.executor.execute(execution_call))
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
