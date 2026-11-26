"""Execution authorization contracts for tool calls."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import hashlib
import json
from typing import Mapping, Protocol

from ..contracts import ToolCall
from ..tools import ToolSpec, read_only_tool_names
from .deny_rules import DenyRule, freeze_deny_rules, matching_deny


class PolicyAction(str, Enum):
    ALLOW = "allow"
    DENY = "deny"
    REQUIRE_APPROVAL = "require_approval"


@dataclass(frozen=True)
class PolicyDecision:
    action: PolicyAction
    policy_version: str
    rule_id: str
    reason: str = ""
    arguments_sha256: str = ""
    workspace: str = ""
    required_capabilities: tuple[str, ...] = ()
    call_id: str = ""
    tool_name: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.action, PolicyAction):
            raise ValueError("policy action must be a PolicyAction")
        for field_name in ("policy_version", "rule_id", "reason", "arguments_sha256",
                           "workspace", "call_id", "tool_name"):
            if not isinstance(getattr(self, field_name), str):
                raise ValueError(f"{field_name} must be text")
        if not isinstance(self.required_capabilities, tuple) or not all(
                isinstance(item, str) and item for item in self.required_capabilities):
            raise ValueError("required_capabilities must be a tuple of non-empty strings")


@dataclass(frozen=True)
class ApprovalGrant:
    """A one-call grant bound to the exact call, arguments, workspace and policy."""

    call_id: str
    tool_name: str
    arguments_sha256: str
    workspace: str
    policy_version: str
    approved_by: str

    @classmethod
    def from_decision(cls, call: ToolCall, decision: PolicyDecision,
                      approved_by: str) -> "ApprovalGrant":
        if decision.action != PolicyAction.REQUIRE_APPROVAL:
            raise ValueError("approval grants can only be created for approval requests")
        if decision.call_id != call.id or decision.tool_name != call.name:
            raise ValueError("approval decision does not match this tool call")
        if not approved_by.strip():
            raise ValueError("approved_by must not be empty")
        return cls(call.id, call.name, decision.arguments_sha256,
                   decision.workspace, decision.policy_version, approved_by)


@dataclass(frozen=True)
class PolicyRequest:
    session_id: str
    run_id: str
    workspace: str
    call: ToolCall
    spec: ToolSpec


class ToolPolicy(Protocol):
    version: str

    def authorize(self, request: PolicyRequest) -> PolicyDecision: ...


def arguments_digest(call: ToolCall) -> str:
    body = json.dumps(dict(call.arguments), ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def spec_is_scheduling_read_only(spec: ToolSpec) -> bool:
    """单条规格是否属于只读集合。

    口径来源：``tools._core.read_only_tool_names``。
    只读 = ``read_only and parallel_safe and effect==READ``。
    单条规格交给该函数判断，策略层不另写一套字段组合。
    """
    name = spec.name if spec.name else "tool"
    return name in read_only_tool_names({name: spec})


class CapabilityPolicy:
    """Allow declared capabilities, request approval for selected ones, deny the rest."""

    def __init__(self, capabilities: set[str] | frozenset[str], *,
                 approval_required: set[str] | frozenset[str] = frozenset(),
                 grants: tuple[ApprovalGrant, ...] = (),
                 tool_capabilities: Mapping[str, tuple[str, ...]] | None = None,
                 workspace: str = "", version: str = "1",
                 read_only: bool = False,
                 deny_rules: tuple[DenyRule, ...] = ()) -> None:
        if not version.strip():
            raise ValueError("policy version must not be empty")
        if type(read_only) is not bool:
            raise TypeError("read_only must be a bool")
        self.capabilities = frozenset(capabilities)
        self.approval_required = frozenset(approval_required)
        self.grants = tuple(grants)
        self.tool_capabilities = dict(tool_capabilities or {})
        self.workspace = workspace
        self.version = version
        self.read_only = read_only
        self.deny_rules = freeze_deny_rules(deny_rules)

    def with_grant(self, grant: ApprovalGrant) -> "CapabilityPolicy":
        """Return an immutable policy snapshot with one exact-call approval added."""
        if not isinstance(grant, ApprovalGrant):
            raise TypeError("grant must be an ApprovalGrant")
        return CapabilityPolicy(
            self.capabilities, approval_required=self.approval_required,
            grants=(*self.grants, grant), tool_capabilities=self.tool_capabilities,
            workspace=self.workspace, version=self.version,
            read_only=self.read_only, deny_rules=self.deny_rules,
        )

    def authorize(self, request: PolicyRequest) -> PolicyDecision:
        digest = arguments_digest(request.call)
        workspace = request.workspace or self.workspace
        required = tuple(sorted(self.tool_capabilities.get(
            request.call.name, request.spec.capabilities)))
        denied = matched_deny(self.version, request, self.deny_rules, digest,
                              workspace, required)
        if denied is not None:
            return denied
        if self.read_only and not spec_is_scheduling_read_only(request.spec):
            return PolicyDecision(
                PolicyAction.DENY, self.version, "read_only_mode",
                "只读模式拒绝写入或不可逆操作", digest, workspace, required,
                request.call.id, request.call.name,
            )
        if not required:
            return PolicyDecision(
                PolicyAction.DENY, self.version, "capability_metadata_missing",
                "tool has no declared capability requirements", digest, workspace,
                (), request.call.id, request.call.name,
            )
        missing = tuple(capability for capability in required
                        if capability not in self.capabilities)
        base = {"policy_version": self.version, "arguments_sha256": digest,
                "workspace": workspace, "required_capabilities": required,
                "call_id": request.call.id, "tool_name": request.call.name}
        if not missing:
            return PolicyDecision(PolicyAction.ALLOW, rule_id="capability_granted", **base)

        still_approvable = set(missing).issubset(self.approval_required)
        if still_approvable:
            for grant in self.grants:
                if (grant.call_id == request.call.id and
                        grant.tool_name == request.call.name and
                        grant.arguments_sha256 == digest and
                        grant.workspace == workspace and
                        grant.policy_version == self.version):
                    return PolicyDecision(
                        PolicyAction.ALLOW, rule_id="explicit_approval",
                        reason=f"approved by {grant.approved_by}", **base)

        if still_approvable:
            action = PolicyAction.REQUIRE_APPROVAL
            rule_id = "approval_required"
            reason = "approval required for: " + ", ".join(missing)
        else:
            action = PolicyAction.DENY
            rule_id = "capability_missing"
            reason = "capability not granted: " + ", ".join(missing)
        return PolicyDecision(action, rule_id=rule_id, reason=reason, **base)


def matched_deny(version: str, request: PolicyRequest, rules: tuple[DenyRule, ...],
                 digest: str, workspace: str, required: tuple[str, ...]) -> PolicyDecision | None:
    """deny 表命中即短路。CapabilityPolicy 与 AllowAllPolicy 共用这一入口。"""
    rule = matching_deny(request, rules)
    if rule is None:
        return None
    return PolicyDecision(
        PolicyAction.DENY, version, rule.rule_id,
        "deny rule matched: " + rule.rule_id, digest, workspace, required,
        request.call.id, request.call.name,
    )


class AllowAllPolicy:
    """Explicit compatibility policy for isolated tests and legacy adapters."""

    version = "compatibility-allow-all"

    def __init__(self, deny_rules: tuple[DenyRule, ...] = ()) -> None:
        self.deny_rules = freeze_deny_rules(deny_rules)

    def authorize(self, request: PolicyRequest) -> PolicyDecision:
        required = tuple(request.spec.capabilities)
        digest = arguments_digest(request.call)
        denied = matched_deny(self.version, request, self.deny_rules, digest,
                              request.workspace, required)
        if denied is not None:
            return denied
        return PolicyDecision(PolicyAction.ALLOW, self.version, "compatibility_allow_all",
                              arguments_sha256=digest, workspace=request.workspace,
                              required_capabilities=required,
                              call_id=request.call.id, tool_name=request.call.name)
