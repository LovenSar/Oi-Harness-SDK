"""Provider-neutral execution records shared by runtime entry points."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field, replace
from enum import Enum
import math
import re
import time
from types import MappingProxyType
from typing import Any, Callable, Final, Mapping, Protocol, Sequence
from uuid import uuid4

from .model_capabilities import ModelCapabilities


class ProtocolError(ValueError):
    """A model response cannot safely be represented as runtime messages."""


MAX_CALLS_PER_RESPONSE: Final[int] = 12
_OPAQUE_RUNTIME_CONFIG_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class ToolBatchLimitError(ProtocolError):
    """An entire reply was rejected before dispatch. Keep only scalar billing facts."""

    def __init__(self, count: int, attempts: int, input_tokens: int | None,
                 output_tokens: int | None) -> None:
        super().__init__(f"response exceeds the {MAX_CALLS_PER_RESPONSE}-call safety limit")
        self.count = count
        self.request_attempts = attempts
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens


# 运行期限是协作式取消：内核只在轮次边界与请求/工具协作点检查 deadline，
# 不会抢占进行中的模型调用。这两个声明只把既有语义类型化，不改变实现；
# ``deadline_hard`` 恒为 False，未来若引入可抢占期限再调整对应取值。
deadline_is_cooperative: Final[bool] = True
deadline_hard: Final[bool] = False


class RunStatus(str, Enum):
    COMPLETED = "completed"
    MAX_TURNS = "max_turns"
    BUDGET_EXCEEDED = "budget_exceeded"
    CANCELLED = "cancelled"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    MODEL_ERROR = "model_error"
    PROTOCOL_ERROR = "protocol_error"
    PERSISTENCE_ERROR = "persistence_error"
    NEEDS_RECONCILIATION = "needs_reconciliation"
    WAITING_APPROVAL = "waiting_approval"
    RUNTIME_ERROR = "runtime_error"
    INCOMPLETE = "incomplete"
    BLOCKED = "blocked"
    EMPTY = "empty"
    STOP_HOOK_PREVENTED = "stop_hook_prevented"
    # 流式细化终态：驱动层/分类器可区分“模型流中被中断”和“工具执行中被中断”。
    # 运行内核默认仍返回 CANCELLED，由 termination.classify_termination 结合阶段细化。
    ABORTED_STREAMING = "aborted_streaming"
    ABORTED_TOOLS = "aborted_tools"


def _require_outcome_token(name: str, value: Any) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ProtocolError(f"domain outcome {name} must be non-empty text")
    if any(char.isspace() for char in value) or len(value) > 256:
        raise ProtocolError(f"domain outcome {name} must be a short token")


def _require_outcome_evidence(refs: Any) -> None:
    if (not isinstance(refs, tuple) or len(refs) > 64 or
            any(not isinstance(item, str) or not item.strip() or len(item) > 1024
                for item in refs) or
            len(set(refs)) != len(refs)):
        raise ProtocolError("domain outcome evidence references are invalid")


@dataclass(frozen=True)
class DomainOutcome:
    """A domain's independently evidenced task result, separate from run status."""

    domain: str
    task_id: str
    status: str
    authority: str
    evidence_refs: tuple[str, ...] = ()
    reason: str = ""
    contract_version: int = 1

    _STATUSES = frozenset({
        "not_evaluated", "accepted", "rejected", "needs_review",
        "needs_reconciliation", "failed",
    })
    _ACCEPTANCE_AUTHORITIES = frozenset({"human", "host_receipt", "automated_check"})

    def __post_init__(self) -> None:
        for name in ("domain", "task_id", "authority"):
            _require_outcome_token(name, getattr(self, name))
        if not isinstance(self.status, str) or self.status not in self._STATUSES:
            raise ProtocolError("unsupported domain outcome status")
        _require_outcome_evidence(self.evidence_refs)
        if self.status == "accepted" and (
                self.authority not in self._ACCEPTANCE_AUTHORITIES or not self.evidence_refs):
            raise ProtocolError("accepted domain outcome requires trusted authority and evidence")
        if not isinstance(self.reason, str) or len(self.reason) > 2000:
            raise ProtocolError("domain outcome reason must be text up to 2000 characters")
        if type(self.contract_version) is not int or self.contract_version != 1:
            raise ProtocolError("unsupported domain outcome contract version")

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "domain": self.domain,
            "task_id": self.task_id,
            "status": self.status,
            "authority": self.authority,
            "evidence_refs": list(self.evidence_refs),
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "DomainOutcome":
        if not isinstance(value, Mapping):
            raise ProtocolError("domain outcome must be an object")
        expected = {"contract_version", "domain", "task_id", "status", "authority",
                    "evidence_refs", "reason"}
        if set(value) != expected:
            raise ProtocolError("domain outcome fields do not match its contract")
        evidence_refs = value.get("evidence_refs")
        if not isinstance(evidence_refs, (list, tuple)):
            raise ProtocolError("domain outcome evidence references must be an array")
        return cls(
            domain=value["domain"], task_id=value["task_id"], status=value["status"],
            authority=value["authority"], evidence_refs=tuple(evidence_refs),
            reason=value["reason"], contract_version=value["contract_version"],
        )


@dataclass(frozen=True)
class PromptProfile:
    """Versioned identity for the prompt used by a model task."""

    prompt_id: str
    prompt_version: str
    model_id: str
    task_types: tuple
    template_sha256: str
    # Optional applicability metadata keeps legacy profiles readable while
    # allowing advisor-issued engineer profiles to be traced to their sample
    # set and secret-free runtime configuration reference.
    applicable_samples: tuple[str, ...] = ()
    runtime_config_ref: str = ""

    def __post_init__(self) -> None:
        for name in ("prompt_id", "prompt_version", "model_id", "template_sha256"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ProtocolError(f"{name} must be non-empty text")
        if (not isinstance(self.task_types, tuple) or not self.task_types or
                any(not isinstance(item, str) or not item.strip()
                    for item in self.task_types)):
            raise ProtocolError("task_types must be a non-empty tuple of non-empty strings")
        if tuple(sorted(set(self.task_types))) != self.task_types:
            raise ProtocolError("task_types must be unique and sorted")
        if (not isinstance(self.applicable_samples, tuple) or
                any(not isinstance(item, str) or not item.strip()
                    for item in self.applicable_samples)):
            raise ProtocolError(
                "applicable_samples must be a tuple of non-empty strings"
            )
        if tuple(sorted(set(self.applicable_samples))) != self.applicable_samples:
            raise ProtocolError("applicable_samples must be unique and sorted")
        if not isinstance(self.runtime_config_ref, str):
            raise ProtocolError("runtime_config_ref must be text")
        if (self.runtime_config_ref and
                _OPAQUE_RUNTIME_CONFIG_REF.fullmatch(self.runtime_config_ref) is None):
            raise ProtocolError(
                "runtime_config_ref must be an opaque identifier without credentials, "
                "paths, or whitespace"
            )
        if (len(self.template_sha256) != 64 or
                any(char not in "0123456789abcdef" for char in self.template_sha256)):
            raise ProtocolError("template_sha256 must be a lowercase SHA-256 digest")

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "prompt_id": self.prompt_id,
            "prompt_version": self.prompt_version,
            "model_id": self.model_id,
            "task_types": list(self.task_types),
            "template_sha256": self.template_sha256,
        }
        if self.applicable_samples:
            payload["applicable_samples"] = list(self.applicable_samples)
        if self.runtime_config_ref:
            payload["runtime_config_ref"] = self.runtime_config_ref
        return payload

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "PromptProfile":
        if not isinstance(value, Mapping):
            raise ProtocolError("prompt profile must be an object")
        expected = {"prompt_id", "prompt_version", "model_id", "task_types",
                    "template_sha256"}
        extended = expected | {"applicable_samples", "runtime_config_ref"}
        if set(value) not in (expected, extended):
            raise ProtocolError("prompt profile fields do not match its contract")
        task_types = value["task_types"]
        if not isinstance(task_types, (list, tuple)):
            raise ProtocolError("prompt profile task_types must be an array")
        samples = value.get("applicable_samples", ())
        if not isinstance(samples, (list, tuple)):
            raise ProtocolError("prompt profile applicable_samples must be an array")
        return cls(
            prompt_id=value["prompt_id"],
            prompt_version=value["prompt_version"],
            model_id=value["model_id"],
            task_types=tuple(task_types),
            template_sha256=value["template_sha256"],
            applicable_samples=tuple(samples),
            runtime_config_ref=value.get("runtime_config_ref", ""),
        )


@dataclass(frozen=True)
class SessionSpec:
    """Versioned, secret-free snapshot of the capabilities and configuration of a session."""

    domain: str
    workspace: str
    model_config_id: str
    model_config_fingerprint: str
    policy_version: str
    capabilities: tuple[str, ...]
    config_version: str
    execution_profile: str = "local"
    context_window_tokens: int | None = None
    contract_version: int = 1
    prompt_profile: PromptProfile | None = None

    def __post_init__(self) -> None:
        for name in ("domain", "workspace", "model_config_id",
                     "model_config_fingerprint", "policy_version", "config_version"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ProtocolError(f"{name} must be non-empty text")
        if (len(self.model_config_fingerprint) != 64 or
                any(char not in "0123456789abcdef" for char in self.model_config_fingerprint)):
            raise ProtocolError("model_config_fingerprint must be a lowercase SHA-256 digest")
        if (not isinstance(self.capabilities, tuple) or
                not all(isinstance(item, str) and item.strip() for item in self.capabilities)):
            raise ProtocolError("capabilities must be a tuple of non-empty strings")
        if tuple(sorted(set(self.capabilities))) != self.capabilities:
            raise ProtocolError("capabilities must be unique and sorted")
        if (not isinstance(self.execution_profile, str) or
                self.execution_profile not in {"local", "isolated"}):
            raise ProtocolError("execution_profile must be local or isolated")
        if (self.context_window_tokens is not None and
                (type(self.context_window_tokens) is not int or
                 self.context_window_tokens < 1)):
            raise ProtocolError("context_window_tokens must be a positive integer or None")
        if type(self.contract_version) is not int or self.contract_version != 1:
            raise ProtocolError("unsupported SessionSpec contract version")
        if (self.prompt_profile is not None and
                not isinstance(self.prompt_profile, PromptProfile)):
            raise ProtocolError("prompt_profile must be a PromptProfile or None")

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "domain": self.domain,
            "workspace": self.workspace,
            "model_config_id": self.model_config_id,
            "model_config_fingerprint": self.model_config_fingerprint,
            "policy_version": self.policy_version,
            "capabilities": list(self.capabilities),
            "config_version": self.config_version,
            "execution_profile": self.execution_profile,
            "context_window_tokens": self.context_window_tokens,
            "prompt_profile": (None if self.prompt_profile is None
                                else self.prompt_profile.to_dict()),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "SessionSpec":
        if not isinstance(value, Mapping):
            raise ProtocolError("session specification must be an object")
        capabilities = value.get("capabilities")
        if not isinstance(capabilities, (list, tuple)):
            raise ProtocolError("session capabilities must be an array")
        try:
            return cls(
                domain=value["domain"], workspace=value["workspace"],
                model_config_id=value["model_config_id"],
                model_config_fingerprint=value["model_config_fingerprint"],
                policy_version=value["policy_version"],
                capabilities=tuple(capabilities), config_version=value["config_version"],
                execution_profile=value.get("execution_profile", "local"),
                context_window_tokens=value.get("context_window_tokens"),
                contract_version=value.get("contract_version", 1),
                prompt_profile=(None if value.get("prompt_profile") is None else
                                PromptProfile.from_dict(value["prompt_profile"])),
            )
        except KeyError as exc:
            raise ProtocolError(f"session specification is missing {exc.args[0]}") from exc


@dataclass(frozen=True)
class RunRequest:
    """Idempotent user request plus the resource limits reserved for its run."""

    request_id: str
    session_id: str
    operation: str
    input_text: str
    max_turns: int = 0
    max_request_attempts: int | None = None
    max_model_tokens: int | None = None
    timeout_seconds: float | None = None
    contract_version: int = 1

    def __post_init__(self) -> None:
        for name in ("request_id", "session_id", "operation", "input_text"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ProtocolError(f"{name} must be non-empty text")
        if len(self.request_id) > 128 or any(char.isspace() for char in self.request_id):
            raise ProtocolError("request_id must be at most 128 characters without whitespace")
        if self.operation not in {"send", "steer"}:
            raise ProtocolError("operation must be send or steer")
        if type(self.max_turns) is not int or self.max_turns < 0:
            raise ProtocolError("max_turns must be a non-negative integer")
        for name in ("max_request_attempts", "max_model_tokens"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value < 0):
                raise ProtocolError(f"{name} must be a non-negative integer or None")
        if (self.timeout_seconds is not None and
                (type(self.timeout_seconds) not in (int, float) or
                 not _finite_timestamp(self.timeout_seconds) or self.timeout_seconds <= 0)):
            raise ProtocolError("timeout_seconds must be a positive finite number or None")
        if type(self.contract_version) is not int or self.contract_version != 1:
            raise ProtocolError("unsupported RunRequest contract version")

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "request_id": self.request_id,
            "session_id": self.session_id,
            "operation": self.operation,
            "input_text": self.input_text,
            "max_turns": self.max_turns,
            "max_request_attempts": self.max_request_attempts,
            "max_model_tokens": self.max_model_tokens,
            "timeout_seconds": self.timeout_seconds,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "RunRequest":
        if not isinstance(value, Mapping):
            raise ProtocolError("run request must be an object")
        try:
            return cls(
                request_id=value["request_id"], session_id=value["session_id"],
                operation=value["operation"], input_text=value["input_text"],
                max_turns=value.get("max_turns", 0),
                max_request_attempts=value.get("max_request_attempts"),
                max_model_tokens=value.get("max_model_tokens"),
                timeout_seconds=value.get("timeout_seconds"),
                contract_version=value.get("contract_version", 1),
            )
        except KeyError as exc:
            raise ProtocolError(f"run request is missing {exc.args[0]}") from exc


@dataclass(frozen=True)
class RequestStatus:
    """Read-only projection of one accepted request. It is not a second ledger."""

    request_id: str
    authority: str
    owner_id: str
    phase: str
    run_id: str = ""
    domain_outcome: DomainOutcome | None = None
    contract_version: int = 1

    _AUTHORITIES = frozenset({"runtime", "gateway", "research"})
    _FIELDS = frozenset({
        "contract_version", "request_id", "authority", "owner_id", "phase",
        "run_id", "domain_outcome",
    })

    def __post_init__(self) -> None:
        _require_token("request_id", self.request_id, 128)
        if self.authority not in self._AUTHORITIES:
            raise ProtocolError("request status authority must be runtime, gateway, or research")
        _require_token("owner_id", self.owner_id, 256)
        _require_token("phase", self.phase, 64)
        if self.run_id != "":
            _require_token("run_id", self.run_id, 256)
        if self.domain_outcome is not None and not isinstance(self.domain_outcome, DomainOutcome):
            raise ProtocolError("request status domain outcome must be a domain outcome or empty")
        if type(self.contract_version) is not int or self.contract_version != 1:
            raise ProtocolError("unsupported request status contract version")

    def to_dict(self) -> dict[str, Any]:
        outcome = None if self.domain_outcome is None else self.domain_outcome.to_dict()
        return {
            "contract_version": self.contract_version,
            "request_id": self.request_id,
            "authority": self.authority,
            "owner_id": self.owner_id,
            "phase": self.phase,
            "run_id": self.run_id,
            "domain_outcome": outcome,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "RequestStatus":
        if not isinstance(value, Mapping):
            raise ProtocolError("request status must be an object")
        if set(value) != cls._FIELDS:
            raise ProtocolError("request status fields do not match its contract")
        outcome = value.get("domain_outcome")
        if outcome is not None:
            outcome = DomainOutcome.from_dict(outcome)
        return cls(
            request_id=value["request_id"], authority=value["authority"],
            owner_id=value["owner_id"], phase=value["phase"], run_id=value["run_id"],
            domain_outcome=outcome, contract_version=value["contract_version"],
        )


def _require_token(name: str, value: Any, limit: int) -> None:
    if (not isinstance(value, str) or not value.strip() or len(value) > limit or
            any(char.isspace() for char in value)):
        raise ProtocolError(f"{name} must be non-empty text up to {limit} characters without whitespace")


def _decode_tool_arguments(
        value: Any, *, decoder: Callable[[str], Any] | None = None,
        missing: bool = False) -> tuple[dict[str, Any], str]:
    """Decode provider arguments without using a user-visible sentinel key."""
    if missing:
        return {}, ""
    if decoder is not None and isinstance(value, str):
        try:
            value = decoder(value)
        except (TypeError, ValueError):
            return {}, ("Error: tool arguments contain incomplete or invalid JSON. "
                        "Return a complete JSON object.")
    if isinstance(value, Mapping):
        return dict(value), ""
    if value is None:
        kind = "null"
    elif isinstance(value, list):
        kind = "array"
    elif isinstance(value, bool):
        kind = "boolean"
    elif isinstance(value, (int, float)):
        kind = "number"
    elif isinstance(value, str):
        kind = "string"
    else:
        kind = type(value).__name__
    return {}, (f"Error: tool arguments must be a JSON object; received {kind}. "
                "Return an object such as {}.")


@dataclass(frozen=True)
class ToolCall:
    """One normalized tool call with optional stable domain-operation identity."""

    id: str
    name: str
    arguments: Mapping[str, Any]
    ordinal: int = 0
    native: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)
    domain: str = ""
    domain_operation_id: str = ""
    argument_error: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise ProtocolError("tool call id must be a non-empty string")
        if not isinstance(self.name, str) or not self.name.strip():
            raise ProtocolError("tool call name must be a non-empty string")
        if not isinstance(self.arguments, Mapping):
            raise ProtocolError("tool call arguments must be an object")
        if not isinstance(self.argument_error, str) or len(self.argument_error) > 1000:
            raise ProtocolError("tool call argument_error must be text of at most 1000 characters")
        if type(self.ordinal) is not int or self.ordinal < 0:
            raise ProtocolError("tool call ordinal must be a non-negative integer")
        if (not isinstance(self.domain, str) or not isinstance(self.domain_operation_id, str) or
                bool(self.domain) != bool(self.domain_operation_id)):
            raise ProtocolError("domain and domain operation id must be set together")
        if self.domain and (len(self.domain) > 64 or any(char.isspace() for char in self.domain)):
            raise ProtocolError("domain must be at most 64 characters without whitespace")
        if (self.domain_operation_id and
                (len(self.domain_operation_id) > 512 or
                 any(char.isspace() for char in self.domain_operation_id))):
            raise ProtocolError("domain operation id must be at most 512 characters without whitespace")


def _freeze_hook_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({deepcopy(key): _freeze_hook_value(item)
                                 for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_hook_value(item) for item in value)
    if isinstance(value, set):
        return frozenset(_freeze_hook_value(item) for item in value)
    return deepcopy(value)


@dataclass(frozen=True)
class ToolHookContext:
    """Read-only snapshot for trusted runtime hooks; it carries no authorization."""

    session_id: str
    run_id: str
    workspace: str
    call_id: str
    tool_name: str
    arguments: Mapping[str, Any]
    ordinal: int

    def __post_init__(self) -> None:
        for name in ("session_id", "run_id", "call_id", "tool_name"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ProtocolError(f"tool hook {name} must be non-empty text")
        if not isinstance(self.workspace, str):
            raise ProtocolError("tool hook workspace must be text")
        if not isinstance(self.arguments, Mapping):
            raise ProtocolError("tool hook arguments must be an object")
        if type(self.ordinal) is not int or self.ordinal < 0:
            raise ProtocolError("tool hook ordinal must be a non-negative integer")
        object.__setattr__(self, "arguments", _freeze_hook_value(self.arguments))


@dataclass(frozen=True)
class ToolHookDecision:
    """A hook can continue, block, replace arguments, or attach context.

    It cannot grant a capability. force_continue and stop_reason are the stop-hook
    decision fields; context is additional context for the next request.
    """

    allow: bool
    reason: str = ""
    arguments: Mapping[str, Any] | None = None
    context: Mapping[str, Any] | None = None
    force_continue: bool = False
    stop_reason: str = ""

    def __post_init__(self) -> None:
        if type(self.allow) is not bool:
            raise ProtocolError("tool hook allow must be a boolean")
        if not isinstance(self.reason, str):
            raise ProtocolError("tool hook reason must be text")
        if self.arguments is not None and not isinstance(self.arguments, Mapping):
            raise ProtocolError("tool hook replacement arguments must be an object")
        if self.context is not None and not isinstance(self.context, Mapping):
            raise ProtocolError("tool hook context must be an object")
        if type(self.force_continue) is not bool:
            raise ProtocolError("tool hook force_continue must be a boolean")
        if not isinstance(self.stop_reason, str):
            raise ProtocolError("tool hook stop_reason must be text")
        if not self.allow and not self.reason.strip() and not self.stop_reason.strip():
            raise ProtocolError("a blocking tool hook must provide a reason")
        if len(self.reason) > 1000:
            object.__setattr__(self, "reason", self.reason[:1000])
        if len(self.stop_reason) > 1000:
            object.__setattr__(self, "stop_reason", self.stop_reason[:1000])
        if self.context is not None:
            object.__setattr__(self, "context", _freeze_hook_value(self.context))


@dataclass(frozen=True)
class ModelResponse:
    """Normalized response plus the exact messages required for continuation."""

    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    history_items: tuple[Mapping[str, Any], ...] = ()
    finish_reason: str = "stop"
    input_tokens: int | None = None
    output_tokens: int | None = None
    request_attempts: int = 1
    incomplete: bool = False
    reasoning: str = ""
    blocked: bool = False
    metrics: Mapping[str, Any] = field(default_factory=dict)
    error_kind: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.text, str) or not isinstance(self.finish_reason, str):
            raise ProtocolError("model text and finish reason must be strings")
        if not isinstance(self.error_kind, str):
            raise ProtocolError("model response error_kind must be a string")
        if not isinstance(self.metrics, Mapping):
            raise ProtocolError("model metrics must be an object")
        if type(self.blocked) is not bool:
            raise ProtocolError("blocked must be a boolean")
        if self.blocked and self.tool_calls:
            raise ProtocolError("blocked response cannot contain executable tool calls")
        if type(self.request_attempts) is not int or self.request_attempts < 0:
            raise ProtocolError("request_attempts must be a non-negative integer")
        for name in ("input_tokens", "output_tokens"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value < 0):
                raise ProtocolError(f"{name} must be a non-negative integer")
        if len(self.tool_calls) > MAX_CALLS_PER_RESPONSE:
            raise ToolBatchLimitError(len(self.tool_calls), self.request_attempts,
                                      self.input_tokens, self.output_tokens)
        ids = [call.id for call in self.tool_calls]
        if len(set(ids)) != len(ids):
            raise ProtocolError("duplicate tool call id in one model response")
        if any(not isinstance(item, Mapping) for item in self.history_items):
            raise ProtocolError("provider continuation items must be objects")


@dataclass(frozen=True)
class ModelRequestContext:
    """Per-run model controls; adapters must enforce supplied output limits before requests."""

    cancel_event: Any
    reserve_attempt: Callable[[], bool] | None
    deadline: float | None = None
    max_output_tokens: int | None = None
    # Structured upstream capabilities; None keeps the legacy request path
    # unchanged. Appended at the end so existing positional construction
    # (cancel_event, reserve_attempt, deadline, max_output_tokens) is stable.
    capabilities: ModelCapabilities | None = None
    # Opaque provider-neutral hint. The kernel validates shape only and never
    # interprets the value; each adapter maps it to its own request field
    # (OpenAI ``reasoning_effort``, Anthropic thinking budget, and so on).
    reasoning_effort: str | None = None
    # False for requests that want prose only, such as a compaction summary.
    # Adapters that speak a native tool protocol must then omit the tool
    # schema; a summary request that returns tool calls yields no text and
    # silently degrades to the deterministic summary.
    allow_tool_calls: bool = True
    # Optional provider-neutral observation callback. Adapters may report
    # bounded facts such as actual request attempts and retry delays; they must
    # not include request text, endpoints, paths, or credentials. Appended to
    # preserve existing positional construction.
    on_observation: Callable[[str, Mapping[str, Any]], None] | None = None
    # 流式增量回调（A11）：适配器边收上游 token 边投递 ModelEvent
    # （text_delta/reasoning_delta/tool_delta/tool_ready）。内核用它在主循环
    # 内装配增量响应并提前起跑输入已完整的只读工具；不提供时行为不变。
    on_model_event: Callable[[ModelEvent], None] | None = None
    # Optional provider-native response contract. ``json_object`` is mapped
    # only by adapters that explicitly advertise support. Appended after the
    # existing fields to preserve positional construction compatibility.
    response_format: str | None = None
    # Optional opaque provider cache handle. The kernel only transports this
    # value when a trusted adapter explicitly opts into cache handoff. It is
    # intentionally absent from serialized runtime events and Goal snapshots.
    provider_cache_handle: str | None = None

    def __post_init__(self) -> None:
        if self.reserve_attempt is not None and not callable(self.reserve_attempt):
            raise ProtocolError("reserve_attempt must be callable or None")
        if (self.deadline is not None
                and (type(self.deadline) not in (int, float)
                     or not _finite_timestamp(self.deadline))):
            raise ProtocolError("deadline must be a finite monotonic timestamp or None")
        if (self.max_output_tokens is not None
                and (type(self.max_output_tokens) is not int or self.max_output_tokens < 1)):
            raise ProtocolError("max_output_tokens must be a positive integer or None")
        if self.capabilities is not None and not isinstance(self.capabilities, ModelCapabilities):
            raise ProtocolError("capabilities must be a ModelCapabilities or None")
        if self.reasoning_effort is not None and (
                not isinstance(self.reasoning_effort, str)
                or not self.reasoning_effort.strip()):
            raise ProtocolError("reasoning_effort must be a non-empty string or None")
        if self.response_format not in (None, "json_object"):
            raise ProtocolError("response_format must be json_object or None")
        if (self.provider_cache_handle is not None
                and (not isinstance(self.provider_cache_handle, str)
                     or not self.provider_cache_handle.strip())):
            raise ProtocolError(
                "provider_cache_handle must be non-empty text or None")
        if type(self.allow_tool_calls) is not bool:
            raise ProtocolError("allow_tool_calls must be a boolean")
        if self.on_observation is not None and not callable(self.on_observation):
            raise ProtocolError("on_observation must be callable or None")
        if self.on_model_event is not None and not callable(self.on_model_event):
            raise ProtocolError("on_model_event must be callable or None")


def _finite_timestamp(value: int | float) -> bool:
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError):
        return False


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    name: str
    output: str
    status: str = "completed"
    error: str = ""
    side_effect_unknown: bool = False
    artifact_uri: str = ""
    exit_code: int | None = None
    model_hint: str = ""

    def __post_init__(self) -> None:
        if self.exit_code is not None and type(self.exit_code) is not int:
            raise ProtocolError("exit_code must be an integer or None")
        if not isinstance(self.model_hint, str) or len(self.model_hint) > 500:
            raise ProtocolError("model_hint must be text of at most 500 characters")

    @property
    def model_content(self) -> str:
        """Keep raw output intact. Only tool-supplied public guidance may augment it."""
        if (not self.model_hint or self.side_effect_unknown is not False
                or self.status not in ("failed", "rejected")):
            return self.output or self.error or ""
        if not self.output or self.output == self.model_hint:
            return self.model_hint
        return self.model_hint + "\n" + self.output

    def to_payload(self) -> dict[str, Any]:
        """The durable payload of one tool result.

        Every writer of the shared call ledger uses this shape, so a result
        that is checked against the ledger compares field for field.
        """
        return {
            "call_id": self.call_id,
            "name": self.name,
            "output": self.output,
            "status": self.status,
            "error": self.error,
            "side_effect_unknown": self.side_effect_unknown,
            "artifact_uri": self.artifact_uri,
            "exit_code": self.exit_code,
            **({"model_hint": self.model_hint} if self.model_hint else {}),
        }


@dataclass(frozen=True)
class RuntimeEvent:
    event_id: str
    session_id: str
    run_id: str
    turn_id: str
    sequence: int
    kind: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    # Wall-clock creation time.  Appended last with a default so existing
    # positional construction keeps working; the journal keeps its own
    # created_at column and does not depend on this field.
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class RunResult:
    status: RunStatus
    messages: list[dict[str, Any]]
    turns: int
    tool_calls: tuple[ToolCall, ...]
    tool_results: tuple[ToolResult, ...]
    error: str = ""
    run_id: str = field(default_factory=lambda: uuid4().hex)
    error_kind: str = ""
    retryable: bool | None = None
    request_attempts: int = 0
    max_request_attempts: int | None = None
    max_model_tokens: int | None = None
    accounted_model_tokens: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    usage_complete: bool = True

    def __post_init__(self) -> None:
        # COMPLETED 表示正常走完；携带错误文本说明终态归集漏了分支。
        # 让这类状态在构造时就失败，而不是等调用方读到一个自相矛盾的结果。
        if self.status is RunStatus.COMPLETED and self.error:
            raise ProtocolError("a completed run must not carry an error")
        if type(self.request_attempts) is not int or self.request_attempts < 0:
            raise ProtocolError("request_attempts must be a non-negative integer")
        if (self.max_request_attempts is not None
                and (type(self.max_request_attempts) is not int or self.max_request_attempts < 0)):
            raise ProtocolError("max_request_attempts must be a non-negative integer or None")
        if (self.max_model_tokens is not None
                and (type(self.max_model_tokens) is not int or self.max_model_tokens < 0)):
            raise ProtocolError("max_model_tokens must be a non-negative integer or None")
        if (self.accounted_model_tokens is not None
                and (type(self.accounted_model_tokens) is not int
                     or self.accounted_model_tokens < 0)):
            raise ProtocolError("accounted_model_tokens must be a non-negative integer or None")
        for name in ("input_tokens", "output_tokens"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value < 0):
                raise ProtocolError(f"{name} must be a non-negative integer")
        if type(self.usage_complete) is not bool:
            raise ProtocolError("usage_complete must be a boolean")


@dataclass(frozen=True)
class Message:
    """Normalized conversation item with a stable source and provider link."""

    role: str
    content: str = ""
    source: str = ""
    provider_id: str = ""

    def __post_init__(self) -> None:
        if self.role not in {"system", "user", "assistant", "tool"}:
            raise ProtocolError("message role is not supported")
        for name in ("content", "source", "provider_id"):
            if not isinstance(getattr(self, name), str):
                raise ProtocolError(f"message {name} must be text")


_MODEL_EVENT_KINDS = frozenset({
    "text_delta", "reasoning_delta", "tool_delta", "tool_ready",
    "block_done", "response", "usage", "incomplete", "stream_reset",
})


@dataclass(frozen=True)
class ModelEvent:
    """One incremental model event, distinct from a finished ModelResponse.

    ``text`` 携带文本增量；``usage`` 携带用量或结构化载荷；``payload`` 携带
    工具块增量等事件特有字段（index/id/name/phase/arguments_delta/error）。
    最后追加 ``payload`` 以保持既有位置构造兼容。
    """

    kind: str
    text: str = ""
    usage: Mapping[str, Any] = field(default_factory=dict)
    payload: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.kind not in _MODEL_EVENT_KINDS:
            raise ProtocolError("unsupported model event kind")
        if not isinstance(self.text, str) or not isinstance(self.usage, Mapping):
            raise ProtocolError("model event text and usage have the wrong type")
        if not isinstance(self.payload, Mapping):
            raise ProtocolError("model event payload must be an object")
        if self.payload:
            object.__setattr__(self, "payload", MappingProxyType(dict(self.payload)))


@dataclass(frozen=True)
class RunOutcome:
    """Run completion separated from a domain acceptance decision."""

    status: RunStatus
    error: str = ""
    retryable: bool | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.status, RunStatus):
            raise ProtocolError("run outcome status must be a RunStatus")
        if not isinstance(self.error, str):
            raise ProtocolError("run outcome error must be text")
        if self.retryable is not None and type(self.retryable) is not bool:
            raise ProtocolError("run outcome retryable must be a boolean or None")


@dataclass(frozen=True)
class Checkpoint:
    """Recoverable snapshot fields shared by the runtime journal."""

    schema_version: int
    message_position: int
    unfinished_calls: tuple[str, ...] = ()
    pending_approvals: tuple[str, ...] = ()
    budget: Mapping[str, Any] = field(default_factory=dict)
    subtask_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.schema_version != 1 or type(self.message_position) is not int or self.message_position < 0:
            raise ProtocolError("checkpoint schema or message position is invalid")
        for name in ("unfinished_calls", "pending_approvals", "subtask_refs"):
            value = getattr(self, name)
            if not isinstance(value, tuple) or any(not isinstance(item, str) for item in value):
                raise ProtocolError(f"checkpoint {name} must be a tuple of strings")
        if not isinstance(self.budget, Mapping):
            raise ProtocolError("checkpoint budget must be an object")


def render_values_within_budget(
    prefix: str, values: Sequence[str], max_chars: int,
) -> str:
    """Render comma-separated whole values inside one hard character budget.

    Shared by built-in domain policies so tiny summaries keep as many complete
    values as fit and never depend on a final hard slice that cuts a value in
    half. When even one value cannot fit, keep its visible prefix with an
    ellipsis instead of silently dropping every retained value.
    """
    if max_chars <= 0 or not values:
        return ""
    prefix = str(prefix)
    if len(prefix) >= max_chars:
        return prefix[:max_chars]
    remaining = max_chars - len(prefix)
    chosen: list[str] = []
    for raw in values:
        value = str(raw)
        candidate = ", ".join([*chosen, value])
        if len(candidate) <= remaining:
            chosen.append(value)
            continue
        if not chosen:
            room = remaining - 1
            if room >= 1:
                return prefix + value[:room] + "…"
            return prefix[:max_chars]
        break
    if not chosen:
        return prefix[:max_chars]
    line = prefix + ", ".join(chosen)
    omitted = len(values) - len(chosen)
    if omitted:
        suffix = f" (+{omitted} more)"
        if len(line) + len(suffix) <= max_chars:
            line += suffix
    return line


class RetainedValuePolicy(Protocol):
    """How a domain keeps one specific value alive across context compaction.

    Compaction folds old turns into a single budgeted summary.  A domain that
    has one value worth keeping — a CTF flag, a build id — implements this
    protocol so the kernel can reserve room for it and render it.  The kernel
    itself never learns what the value looks like.
    """

    def extract(self, messages: Sequence[Mapping]) -> list[str]:
        """Return the values that must survive the fold, in discovery order."""
        ...

    def render(self, values: Sequence[str]) -> str:
        """Render the retained values as summary lines, or "" when there are none."""
        ...

    def render_budgeted(self, values: Sequence[str], max_chars: int) -> str:
        """Render retained values inside ``max_chars`` without slicing a value.

        Policies should keep complete values in priority order and disclose
        omissions. ``max_chars <= 0`` means no room and returns "".
        """
        ...

    def reminder(self) -> str:
        """Return the trailing reminder line describing where to record findings."""
        ...


class NullRetainedValuePolicy:
    """The default policy: the kernel keeps no domain value and adds no reminder."""

    def extract(self, messages: Sequence[Mapping]) -> list[str]:
        return []

    def render(self, values: Sequence[str]) -> str:
        return ""

    def render_budgeted(self, values: Sequence[str], max_chars: int) -> str:
        return ""

    def reminder(self) -> str:
        return ""


class LifecycleState(str, Enum):
    QUEUED = "Queued"
    PREPARING = "Preparing"
    MODEL_PENDING = "ModelPending"
    MODEL_STREAMING = "ModelStreaming"
    RESPONSE_COMMITTED = "ResponseCommitted"
    TOOLS_PENDING = "ToolsPending"
    WAITING_APPROVAL = "WaitingApproval"
    TOOLS_RUNNING = "ToolsRunning"
    RESULTS_COMMITTED = "ResultsCommitted"
    PAUSED = "Paused"
    CANCELLING = "Cancelling"
    CANCELLED = "Cancelled"
    FAILED = "Failed"
    NEEDS_RECONCILIATION = "NeedsReconciliation"
    COMPLETED = "Completed"


_LIFECYCLE_EDGES: dict[LifecycleState, frozenset[LifecycleState]] = {
    LifecycleState.QUEUED: frozenset({LifecycleState.PREPARING}),
    LifecycleState.PREPARING: frozenset({
        LifecycleState.MODEL_PENDING, LifecycleState.CANCELLING, LifecycleState.FAILED}),
    LifecycleState.MODEL_PENDING: frozenset({
        LifecycleState.MODEL_STREAMING, LifecycleState.CANCELLING, LifecycleState.FAILED}),
    LifecycleState.MODEL_STREAMING: frozenset({
        LifecycleState.RESPONSE_COMMITTED, LifecycleState.CANCELLING, LifecycleState.FAILED}),
    LifecycleState.RESPONSE_COMMITTED: frozenset({
        LifecycleState.TOOLS_PENDING, LifecycleState.COMPLETED, LifecycleState.CANCELLING,
        LifecycleState.FAILED, LifecycleState.PAUSED}),
    LifecycleState.TOOLS_PENDING: frozenset({
        LifecycleState.WAITING_APPROVAL, LifecycleState.TOOLS_RUNNING,
        LifecycleState.CANCELLING, LifecycleState.FAILED}),
    LifecycleState.WAITING_APPROVAL: frozenset({
        LifecycleState.TOOLS_RUNNING, LifecycleState.CANCELLING, LifecycleState.FAILED,
        LifecycleState.COMPLETED}),
    LifecycleState.TOOLS_RUNNING: frozenset({
        LifecycleState.RESULTS_COMMITTED, LifecycleState.CANCELLING,
        LifecycleState.NEEDS_RECONCILIATION, LifecycleState.FAILED}),
    LifecycleState.RESULTS_COMMITTED: frozenset({
        LifecycleState.MODEL_PENDING, LifecycleState.COMPLETED, LifecycleState.WAITING_APPROVAL,
        LifecycleState.NEEDS_RECONCILIATION, LifecycleState.PAUSED, LifecycleState.FAILED,
        LifecycleState.CANCELLING}),
    LifecycleState.PAUSED: frozenset({LifecycleState.PREPARING, LifecycleState.CANCELLING}),
    LifecycleState.CANCELLING: frozenset({LifecycleState.CANCELLED}),
    LifecycleState.NEEDS_RECONCILIATION: frozenset({LifecycleState.PREPARING}),
    LifecycleState.CANCELLED: frozenset(),
    LifecycleState.FAILED: frozenset(),
    LifecycleState.COMPLETED: frozenset(),
}


class Lifecycle:
    """Explicit run lifecycle. Illegal transitions raise ProtocolError.

    ``observer`` receives ``(previous, target)`` after every legal transition;
    it is a tracing hook only, never a decision point.  Observer failures are
    swallowed so observation cannot break the state machine.
    """

    def __init__(self, observer: Callable[[LifecycleState, LifecycleState], None]
                 | None = None) -> None:
        self.state = LifecycleState.QUEUED
        self._observer = observer

    def transition(self, target: LifecycleState) -> None:
        if not isinstance(target, LifecycleState):
            raise ProtocolError("lifecycle target must be a LifecycleState")
        if target not in _LIFECYCLE_EDGES[self.state]:
            raise ProtocolError(
                f"illegal lifecycle transition {self.state.value} -> {target.value}")
        previous = self.state
        self.state = target
        if self._observer is not None:
            try:
                self._observer(previous, target)
            except Exception:
                pass

    def arrive(self, target: LifecycleState) -> None:
        """Follow the shortest legal path to a state the run has actually reached."""
        if self.state == target:
            return
        parent: dict[LifecycleState, LifecycleState | None] = {self.state: None}
        queue = [self.state]
        while queue:
            current = queue.pop(0)
            for nxt in _LIFECYCLE_EDGES[current]:
                if nxt in parent:
                    continue
                parent[nxt] = current
                if nxt == target:
                    queue.clear()
                    break
                queue.append(nxt)
        if target not in parent:
            raise ProtocolError(
                f"illegal lifecycle transition {self.state.value} -> {target.value}")
        path: list[LifecycleState] = []
        cursor: LifecycleState | None = target
        while cursor is not None and cursor != self.state:
            path.append(cursor)
            cursor = parent[cursor]
        for step in reversed(path):
            self.transition(step)

    def snapshot(self, **fields: Any) -> "RunStateSnapshot":
        """A3：把当前生命周期状态固化为不可变快照，供日志/恢复/断言使用。"""
        return RunStateSnapshot(lifecycle=self.state, **fields)


TERMINAL_LIFECYCLE_STATES: frozenset[LifecycleState] = frozenset({
    LifecycleState.COMPLETED, LifecycleState.FAILED, LifecycleState.CANCELLED,
})


def legal_lifecycle_targets(state: LifecycleState) -> frozenset[LifecycleState]:
    """返回某生命周期状态的全部合法后继；非枚举值抛 ProtocolError。"""
    if not isinstance(state, LifecycleState):
        raise ProtocolError("state must be a LifecycleState")
    return _LIFECYCLE_EDGES[state]


@dataclass(frozen=True)
class RunStateSnapshot:
    """A3：主循环/会话状态快照——显式枚举 + 不可变值对象。

    所有可变散状态（轮次、生命周期、挂起工具、错误）集中到这一张 frozen
    快照；状态推进只返回新快照，旧快照保持不变，便于事件回放与并发比对。
    """

    run_id: str = ""
    session_id: str = ""
    turn: int = 0
    lifecycle: LifecycleState = LifecycleState.QUEUED
    status: RunStatus | None = None
    pending_tool_ids: tuple[str, ...] = ()
    active_tool_ids: tuple[str, ...] = ()
    last_error: str = ""
    version: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.lifecycle, LifecycleState):
            raise ProtocolError("snapshot lifecycle must be a LifecycleState")
        if self.status is not None and not isinstance(self.status, RunStatus):
            raise ProtocolError("snapshot status must be a RunStatus or None")
        if type(self.turn) is not int or self.turn < 0:
            raise ValueError("snapshot turn must be a non-negative integer")
        if type(self.version) is not int or self.version < 0:
            raise ValueError("snapshot version must be a non-negative integer")
        for field_name in ("pending_tool_ids", "active_tool_ids"):
            raw = getattr(self, field_name)
            if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple, set, frozenset)):
                raise TypeError(f"{field_name} must be a sequence of tool ids")
            values = tuple(str(item) for item in raw)
            object.__setattr__(self, field_name, values)

    @property
    def terminal(self) -> bool:
        return self.lifecycle in TERMINAL_LIFECYCLE_STATES

    def transition(self, target: LifecycleState, **changes: Any) -> "RunStateSnapshot":
        """按生命周期表校验并推进，返回 version+1 的新快照。"""
        if not isinstance(target, LifecycleState):
            raise ProtocolError("lifecycle target must be a LifecycleState")
        if target not in _LIFECYCLE_EDGES[self.lifecycle]:
            raise ProtocolError(
                f"illegal lifecycle transition {self.lifecycle.value} -> {target.value}")
        if "lifecycle" in changes or "version" in changes:
            raise TypeError("transition() owns lifecycle and version changes")
        return replace(self, lifecycle=target, version=self.version + 1, **changes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "session_id": self.session_id,
            "turn": self.turn,
            "lifecycle": self.lifecycle.value,
            "status": self.status.value if self.status is not None else None,
            "pending_tool_ids": list(self.pending_tool_ids),
            "active_tool_ids": list(self.active_tool_ids),
            "last_error": self.last_error,
            "version": self.version,
        }


def __getattr__(name: str) -> Any:
    if name == "ToolSpec":
        from .tools import ToolSpec
        return ToolSpec
    if name == "PolicyDecision":
        from .policy import PolicyDecision
        return PolicyDecision
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
