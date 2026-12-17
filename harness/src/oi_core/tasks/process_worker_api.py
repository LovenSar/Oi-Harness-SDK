"""Spawn-safe RPC facades for child runtimes.

The worker owns these small proxies. Budgets, tool execution, policy decisions,
and journal writes remain in the supervisor process and cross the boundary as
versioned JSON-compatible values only.
"""
from __future__ import annotations

from dataclasses import fields, is_dataclass, replace
from enum import Enum
import threading
from typing import Any, Mapping

from ..budget import RequestAttemptBudget
from ..contracts import ModelResponse, RuntimeEvent, ToolCall, ToolResult
from ..model_capabilities import CapabilitySource, ModelCapabilities
from ..policy import PolicyAction, PolicyDecision, PolicyRequest, arguments_digest
from ..tools import ToolEffect, ToolInputContract, ToolSpec
from ..tools._core import tool_input_json_schema


JOURNAL_RPC_METHODS = frozenset({
    "append_event",
    "append_events",
    "append_messages",
    "begin_run",
    "commit_model_response",
    "commit_tool_results",
    "finish_run",
    "finish_tool_call",
    "message_max_ordinal",
    "record_approval_request",
    "save_checkpoint",
    "start_tool_calls",
})


def to_wire(value: Any) -> Any:
    """Convert known runtime values to JSON-safe primitives, rejecting others."""
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, ToolCall):
        return {
            "__type__": "ToolCall",
            "id": value.id,
            "name": value.name,
            "arguments": to_wire(value.arguments),
            "ordinal": value.ordinal,
            "domain": value.domain,
            "domain_operation_id": value.domain_operation_id,
            "argument_error": value.argument_error,
        }
    if isinstance(value, ToolResult):
        return {"__type__": "ToolResult", **to_wire(value.to_payload())}
    if isinstance(value, ModelResponse):
        return {
            "__type__": "ModelResponse",
            "text": value.text,
            "tool_calls": [to_wire(call) for call in value.tool_calls],
            "history_items": to_wire(value.history_items),
            "finish_reason": value.finish_reason,
            "input_tokens": value.input_tokens,
            "output_tokens": value.output_tokens,
            "request_attempts": value.request_attempts,
            "incomplete": value.incomplete,
            "reasoning": value.reasoning,
            "blocked": value.blocked,
            "metrics": to_wire(value.metrics),
        }
    if isinstance(value, RuntimeEvent):
        return {
            "__type__": "RuntimeEvent",
            "event_id": value.event_id,
            "session_id": value.session_id,
            "run_id": value.run_id,
            "turn_id": value.turn_id,
            "sequence": value.sequence,
            "kind": value.kind,
            "payload": to_wire(value.payload),
            "timestamp": value.timestamp,
        }
    if isinstance(value, PolicyDecision):
        return {
            "__type__": "PolicyDecision",
            "action": value.action.value,
            "policy_version": value.policy_version,
            "rule_id": value.rule_id,
            "reason": value.reason,
            "arguments_sha256": value.arguments_sha256,
            "workspace": value.workspace,
            "required_capabilities": list(value.required_capabilities),
            "call_id": value.call_id,
            "tool_name": value.tool_name,
        }
    if isinstance(value, ModelCapabilities):
        return {
            "__type__": "ModelCapabilities",
            **{item.name: to_wire(getattr(value, item.name))
               for item in fields(value)},
        }
    if isinstance(value, ToolSpec):
        return tool_spec_to_wire(value)
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("worker RPC mapping keys must be strings")
            result[key] = to_wire(item)
        return result
    if isinstance(value, (list, tuple)):
        return [to_wire(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [to_wire(item) for item in sorted(value, key=str)]
    if is_dataclass(value):
        raise TypeError(f"unsupported worker RPC dataclass: {type(value).__name__}")
    raise TypeError(f"unsupported worker RPC value: {type(value).__name__}")


def from_wire(value: Any) -> Any:
    """Restore the small set of typed values sent through the worker channel."""
    if isinstance(value, list):
        return [from_wire(item) for item in value]
    if not isinstance(value, Mapping):
        return value
    kind = value.get("__type__")
    if kind == "ToolCall":
        raw_arguments = value["arguments"] if "arguments" in value else {}
        if not isinstance(raw_arguments, Mapping):
            raise TypeError("worker tool call arguments must be an object")
        arguments = from_wire(raw_arguments)
        if not isinstance(arguments, Mapping):
            raise TypeError("worker tool call arguments must be an object")
        return ToolCall(
            id=str(value["id"]), name=str(value["name"]),
            arguments=arguments,
            ordinal=int(value.get("ordinal") or 0),
            domain=str(value.get("domain") or ""),
            domain_operation_id=str(value.get("domain_operation_id") or ""),
            argument_error=value.get("argument_error", ""))
    if kind == "ToolResult":
        return ToolResult(
            call_id=str(value["call_id"]), name=str(value["name"]),
            output=str(value.get("output") or ""),
            status=str(value.get("status") or "completed"),
            error=str(value.get("error") or ""),
            side_effect_unknown=bool(value.get("side_effect_unknown", False)),
            artifact_uri=str(value.get("artifact_uri") or ""),
            exit_code=value.get("exit_code"))
    if kind == "ModelResponse":
        return ModelResponse(
            text=str(value.get("text") or ""),
            tool_calls=tuple(from_wire(value.get("tool_calls") or ())),
            history_items=tuple(from_wire(value.get("history_items") or ())),
            finish_reason=str(value.get("finish_reason") or "stop"),
            input_tokens=value.get("input_tokens"),
            output_tokens=value.get("output_tokens"),
            request_attempts=int(value.get("request_attempts") or 0),
            incomplete=bool(value.get("incomplete", False)),
            reasoning=str(value.get("reasoning") or ""),
            blocked=bool(value.get("blocked", False)),
            metrics=from_wire(value.get("metrics") or {}))
    if kind == "RuntimeEvent":
        return RuntimeEvent(
            event_id=str(value["event_id"]), session_id=str(value["session_id"]),
            run_id=str(value["run_id"]), turn_id=str(value.get("turn_id") or ""),
            sequence=int(value["sequence"]), kind=str(value["kind"]),
            payload=from_wire(value.get("payload") or {}),
            timestamp=float(value.get("timestamp") or 0.0))
    if kind == "PolicyDecision":
        return PolicyDecision(
            action=PolicyAction(str(value["action"])),
            policy_version=str(value["policy_version"]),
            rule_id=str(value["rule_id"]), reason=str(value.get("reason") or ""),
            arguments_sha256=str(value.get("arguments_sha256") or ""),
            workspace=str(value.get("workspace") or ""),
            required_capabilities=tuple(value.get("required_capabilities") or ()),
            call_id=str(value.get("call_id") or ""),
            tool_name=str(value.get("tool_name") or ""))
    if kind == "ModelCapabilities":
        data = {key: from_wire(item) for key, item in value.items()
                if key != "__type__"}
        data["reasoning_levels"] = tuple(data.get("reasoning_levels") or ())
        data["input_modalities"] = frozenset(data.get("input_modalities") or ())
        source = data.get("source")
        if source is not None:
            data["source"] = CapabilitySource(source)
        return ModelCapabilities(**data)
    if kind == "ToolSpec":
        return tool_spec_from_wire(value)
    return {str(key): from_wire(item) for key, item in value.items()}


def tool_call_to_wire(call: ToolCall) -> dict[str, Any]:
    return to_wire(call)


def tool_spec_to_wire(spec: ToolSpec) -> dict[str, Any]:
    result = {
        "__type__": "ToolSpec",
        "name": spec.name,
        "required": list(spec.required),
        "optional": list(spec.optional),
        "array_fields": list(spec.array_fields),
        "read_only": spec.read_only,
        "parallel_safe": spec.parallel_safe,
        "concurrent_safe": spec.concurrent_safe,
        "network": spec.network,
        "effect": spec.effect.value,
        "retry_safe": spec.retry_safe,
        "capabilities": list(spec.capabilities),
        "max_output_chars": spec.max_output_chars,
        "aliases": list(spec.aliases),
        "micro_compactable": spec.micro_compactable,
    }
    input_schema = tool_input_json_schema(spec)
    if input_schema is not None:
        result["input_schema"] = input_schema
    return result


def tool_spec_from_wire(value: Mapping[str, Any]) -> ToolSpec:
    input_contract = None
    if "input_schema" in value:
        input_schema = value["input_schema"]
        if not isinstance(input_schema, Mapping):
            raise TypeError("worker tool input schema must be an object")
        input_contract = ToolInputContract(json_schema=input_schema)
    return ToolSpec(
        name=str(value["name"]),
        required=tuple(value.get("required") or ()),
        optional=tuple(value.get("optional") or ()),
        array_fields=tuple(value.get("array_fields") or ()),
        read_only=bool(value.get("read_only", False)),
        parallel_safe=bool(value.get("parallel_safe", False)),
        concurrent_safe=bool(value.get("concurrent_safe", False)),
        network=bool(value.get("network", False)),
        effect=ToolEffect(str(value.get("effect") or "unknown")),
        retry_safe=bool(value.get("retry_safe", False)),
        capabilities=tuple(value.get("capabilities") or ()),
        max_output_chars=int(value.get("max_output_chars") or 8000),
        aliases=tuple(value.get("aliases") or ()),
        micro_compactable=bool(value.get("micro_compactable", False)),
        input_contract=input_contract)


def tool_specs_to_wire(specs: Mapping[str, ToolSpec]) -> list[dict[str, Any]]:
    return [tool_spec_to_wire(specs[name]) for name in sorted(specs)]


def tool_specs_from_wire(values: Any) -> dict[str, ToolSpec]:
    if not isinstance(values, list):
        raise TypeError("worker tool specs must be a list")
    specs = [tool_spec_from_wire(item) for item in values]
    if len({spec.name for spec in specs}) != len(specs):
        raise ValueError("worker tool specs contain duplicate names")
    return {spec.name: spec for spec in specs}


class WorkerRequestBudget(RequestAttemptBudget):
    """Child-local budget facade whose admissions and settlements go to parent."""

    tracks_requests = True

    def __init__(self, max_attempts: int | None, max_tokens: int | None,
                 channel: Any) -> None:
        self._channel = channel
        self._remote_lock = threading.Lock()
        self._remote_request_id: int | None = None
        super().__init__(max_attempts, max_tokens,
                         on_attempt_admit=self._admit_parent_attempt,
                         on_settle=self._settle_parent_request)

    def begin_request(self) -> None:
        request_id = self._begin_parent_request()
        if request_id is None:
            super().revoke("parent_budget")
            return
        super().begin_request()
        if self.max_tokens is not None and not self.request_active:
            self._settle_parent_request(0)

    def reserve_attempt(self, token_reservation: int = 0) -> bool:
        return super().reserve_attempt(token_reservation)

    def settle_request(self, input_tokens: int | None,
                       output_tokens: int | None) -> int:
        if self.max_tokens is not None:
            return super().settle_request(input_tokens, output_tokens)
        if (input_tokens is not None
                and (type(input_tokens) is not int or input_tokens < 0)):
            raise ValueError("input_tokens must be a non-negative integer or None")
        if (output_tokens is not None
                and (type(output_tokens) is not int or output_tokens < 0)):
            raise ValueError("output_tokens must be a non-negative integer or None")
        charged = (input_tokens + output_tokens
                   if input_tokens is not None and output_tokens is not None else 0)
        if self._remote_request_id is not None:
            self._settle_parent_request(charged)
        return 0

    def _begin_parent_request(self) -> int | None:
        with self._remote_lock:
            if self._remote_request_id is not None:
                raise RuntimeError("a parent budget request is already active")
            response = self._channel.request("budget_begin", {})
            if not isinstance(response, Mapping) or not response.get("accepted"):
                return None
            request_id = response.get("request_id")
            if type(request_id) is not int or request_id < 1:
                raise RuntimeError("parent returned an invalid budget request id")
            self._remote_request_id = request_id
            return request_id

    def _admit_parent_attempt(self, token_reservation: int) -> bool:
        request_id = self._remote_request_id
        if request_id is None:
            request_id = self._begin_parent_request()
            if request_id is None:
                return False
        response = self._channel.request(
            "budget_attempt", {"request_id": request_id,
                                "token_reservation": token_reservation})
        return isinstance(response, Mapping) and bool(response.get("accepted"))

    def _settle_parent_request(self, tokens: int) -> None:
        with self._remote_lock:
            request_id = self._remote_request_id
            if request_id is None:
                return
            self._channel.request(
                "budget_settle", {"request_id": request_id, "tokens": tokens})
            self._remote_request_id = None


class WorkerToolExecutor:
    """Child-side executor proxy; actual tool calls remain in the parent."""

    def __init__(self, channel: Any, *, session_id: str, workspace: str) -> None:
        self._channel = channel
        self._session_id = session_id
        self._workspace = workspace
        self._runtime: Any = None

    def bind_runtime(self, runtime: Any) -> None:
        self._runtime = runtime

    def preflight(self, call: ToolCall) -> ToolCall:
        """Ask the parent to normalize and validate before policy authorization."""
        native = dict(call.native)
        original_arguments = native.get(
            "_oi_original_arguments", dict(call.arguments))
        payload = {
            "call": tool_call_to_wire(call),
            "session_id": self._session_id,
            "run_id": str(getattr(self._runtime, "run_id", "") or ""),
            "workspace": self._workspace,
            "original_arguments": to_wire(original_arguments),
        }
        previous_preflight = native.get("_oi_parent_tool_preflight")
        if previous_preflight is not None:
            payload["previous_preflight"] = dict(previous_preflight)
        response = self._channel.request("tool_preflight", payload)
        if not isinstance(response, Mapping):
            raise RuntimeError("parent tool preflight returned an invalid response")
        if response.get("ok") is not True:
            error = response.get("error")
            raise ValueError(error if isinstance(error, str) and error
                             else "parent tool preflight failed")
        normalized_call = from_wire(response.get("normalized_call"))
        preflight = response.get("preflight")
        if (not isinstance(normalized_call, ToolCall)
                or normalized_call.id != call.id
                or normalized_call.name != call.name
                or not isinstance(preflight, Mapping)
                or set(preflight) != {"receipt", "arguments_sha256"}
                or not isinstance(preflight.get("receipt"), str)
                or not preflight["receipt"]
                or not isinstance(preflight.get("arguments_sha256"), str)
                or not preflight["arguments_sha256"]
                or arguments_digest(normalized_call) != preflight["arguments_sha256"]):
            raise RuntimeError("parent tool preflight did not match the child call")
        native["_oi_original_arguments"] = dict(original_arguments)
        native["_oi_parent_tool_preflight"] = dict(preflight)
        return replace(normalized_call, native=native)

    def execute(self, call: ToolCall) -> ToolResult:
        return self.execute_with_cancel(call, None)

    def execute_with_cancel(self, call: ToolCall, cancel: Any) -> ToolResult:
        preflight = call.native.get("_oi_parent_tool_preflight")
        if not isinstance(preflight, Mapping):
            raise RuntimeError("parent tool preflight is missing")
        response = self._channel.request("tool", {
            "call": tool_call_to_wire(call),
            "session_id": self._session_id,
            "run_id": str(getattr(self._runtime, "run_id", "") or ""),
            "workspace": self._workspace,
            "preflight": dict(preflight),
        })
        result = from_wire(response)
        if not isinstance(result, ToolResult):
            raise TypeError("parent tool broker returned an invalid result")
        return result


class WorkerPolicy:
    """Child-side policy facade; the parent owns the authoritative decision."""

    def __init__(self, channel: Any, *, session_id: str, run_id: str,
                 workspace: str, version: str) -> None:
        self._channel = channel
        self.session_id = session_id
        self.run_id = run_id
        self.workspace = workspace
        self.version = version

    def authorize(self, request: PolicyRequest) -> PolicyDecision:
        preflight = request.call.native.get("_oi_parent_tool_preflight")
        if not isinstance(preflight, Mapping):
            raise RuntimeError("parent tool preflight is missing")
        response = self._channel.request("policy", {
            "session_id": request.session_id,
            "run_id": request.run_id,
            "workspace": request.workspace,
            "call": tool_call_to_wire(request.call),
            "tool_name": request.spec.name,
            "preflight": dict(preflight),
        })
        decision = from_wire(response)
        if not isinstance(decision, PolicyDecision):
            raise TypeError("parent policy broker returned an invalid decision")
        return decision


class WorkerJournal:
    """Child-side journal proxy with an explicit method allowlist."""

    def __init__(self, channel: Any) -> None:
        self._channel = channel

    def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        if method not in JOURNAL_RPC_METHODS:
            raise AttributeError(method)
        response = self._channel.request("journal", {
            "method": method,
            "args": to_wire(args),
            "kwargs": to_wire(kwargs),
        })
        if not isinstance(response, Mapping) or response.get("ok") is not True:
            raise RuntimeError("parent journal broker returned an invalid response")
        return from_wire(response.get("value"))

    def append_event(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("append_event", *args, **kwargs)

    def append_events(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("append_events", *args, **kwargs)

    def append_messages(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("append_messages", *args, **kwargs)

    def begin_run(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("begin_run", *args, **kwargs)

    def commit_model_response(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("commit_model_response", *args, **kwargs)

    def commit_tool_results(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("commit_tool_results", *args, **kwargs)

    def create_session(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("create_session", *args, **kwargs)

    def finish_run(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("finish_run", *args, **kwargs)

    def finish_tool_call(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("finish_tool_call", *args, **kwargs)

    def message_max_ordinal(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("message_max_ordinal", *args, **kwargs)

    def record_approval_request(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("record_approval_request", *args, **kwargs)

    def save_checkpoint(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("save_checkpoint", *args, **kwargs)

    def start_tool_calls(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("start_tool_calls", *args, **kwargs)
