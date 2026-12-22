"""Plan 阶段开关。只读拦截复用 CapabilityPolicy.read_only，不另写判定。"""
from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping

from .contracts import ToolCall
from .policy import ApprovalGrant, CapabilityPolicy, PolicyAction, PolicyDecision
from .tools import read_only_tool_names

_TRUE = {"1", "on", "true", "yes"}
_MODES = {"default", "auto"}


def _flag(task, environ: Mapping[str, str], field: str, env_name: str) -> bool:
    """任务字段优先，环境变量兜底，缺省关闭。与初始计划开关同一口径。"""
    flag = task.get(field) if isinstance(task, Mapping) else None
    if flag is None:
        flag = environ.get(env_name)
    return str(flag or "").strip().lower() in _TRUE


def plan_phase_enabled(task, environ: Mapping[str, str] | None = None,
                       *, env_prefix: str = "OI_") -> bool:
    return _flag(task, os.environ if environ is None else environ,
                 "plan_mode", f"{env_prefix}PLAN_MODE")


def plan_phase_skipped(task, environ: Mapping[str, str] | None = None,
                       *, env_prefix: str = "OI_") -> bool:
    return _flag(task, os.environ if environ is None else environ,
                 "plan_skip", f"{env_prefix}PLAN_SKIP")


def plan_auto_approve(task, environ: Mapping[str, str] | None = None,
                      *, env_prefix: str = "OI_") -> bool:
    return _flag(task, os.environ if environ is None else environ,
                 "plan_auto_approve", f"{env_prefix}PLAN_AUTO_APPROVE")


def permission_mode(task, environ: Mapping[str, str] | None = None,
                    *, env_prefix: str = "OI_") -> str:
    source = os.environ if environ is None else environ
    raw = task.get("permission_mode") if isinstance(task, Mapping) else None
    if raw is None:
        raw = source.get(f"{env_prefix}PERMISSION_MODE")
    mode = str(raw or "default").strip().lower()
    return mode if mode in _MODES else "default"


def auto_gate_is_open(task, environ: Mapping[str, str] | None = None,
                      *, env_prefix: str = "OI_") -> bool:
    """未声明时闸门视为打开。显式 false/0 表示断路器已关闭 auto。"""
    source = os.environ if environ is None else environ
    flag = task.get("auto_gate_open") if isinstance(task, Mapping) else None
    if flag is None:
        key = f"{env_prefix}AUTO_GATE_OPEN"
        if key not in source:
            return True
        flag = source.get(key)
    return str(flag or "").strip().lower() in _TRUE


def policy_with_read_only(policy, read_only: bool):
    """复制 A2 的 read_only 标志。不在这里判断工具是否只读。"""
    if not isinstance(policy, CapabilityPolicy) or policy.read_only is read_only:
        return policy
    return CapabilityPolicy(
        policy.capabilities, approval_required=policy.approval_required,
        grants=policy.grants, tool_capabilities=policy.tool_capabilities,
        workspace=policy.workspace, version=policy.version,
        read_only=read_only, deny_rules=policy.deny_rules,
    )


def capture_pre_plan_mode(policy, *, mode: str = "default",
                          auto_gate_open: bool = True) -> dict:
    """进入 plan 前保存闸门与能力集。放行集合来自 read_only_tool_names。"""
    saved_mode = mode if mode in _MODES else "default"
    return {
        "mode": saved_mode,
        "capabilities": sorted(getattr(policy, "capabilities", ())),
        "approval_required": sorted(getattr(policy, "approval_required", ())),
        "read_only": bool(getattr(policy, "read_only", False)),
        "auto_gate_open": bool(auto_gate_open),
        "version": str(getattr(policy, "version", "")),
        "workspace": str(getattr(policy, "workspace", "")),
        "read_only_tools": sorted(read_only_tool_names()),
    }


def enter_plan(state, policy, *, mode: str = "default", auto_gate_open: bool = True):
    """切入 plan，并打开策略层只读标志。已在 plan 时不覆盖已保存的闸门。"""
    if state.phase not in {"plan", "execute"}:
        raise ValueError("phase must be plan or execute")
    if state.phase != "plan":
        state.pre_plan_mode = capture_pre_plan_mode(
            policy, mode=mode, auto_gate_open=auto_gate_open)
        state.phase = "plan"
    return policy_with_read_only(policy, True)


def apply_saved_plan_phase(state, policy, task, environ: Mapping[str, str] | None = None,
                           *, env_prefix: str = "OI_"):
    """主循环开始前的阶段入口。默认关闭，返回原来的 policy 对象。"""
    source = os.environ if environ is None else environ
    gate_open = auto_gate_is_open(task, source, env_prefix=env_prefix)
    if getattr(state, "phase", "execute") == "plan" or state.pre_plan_mode is not None:
        return restore_plan_phase(state, policy, auto_gate_open=gate_open)
    if (plan_phase_skipped(task, source, env_prefix=env_prefix)
            or not plan_phase_enabled(task, source, env_prefix=env_prefix)):
        return policy
    policy = enter_plan(
        state, policy, mode=permission_mode(task, source, env_prefix=env_prefix),
        auto_gate_open=gate_open)
    if plan_auto_approve(task, source, env_prefix=env_prefix) and state.plan:
        call, decision = request_plan_approval(state)
        return apply_plan_approval(
            state, policy, call, decision, approved_by="unattended",
            auto_gate_open=gate_open)
    return policy


def recheck_pre_plan_mode(state, *, auto_gate_open: bool) -> str:
    """auto 闸门已关时，保存的 auto 模式回退为 default，不能恢复 auto。"""
    saved = state.pre_plan_mode
    if not isinstance(saved, dict):
        return "default"
    mode = str(saved.get("mode") or "default")
    if mode == "auto" and not auto_gate_open:
        updated = dict(saved)
        updated["mode"] = "default"
        updated["auto_gate_open"] = False
        updated["read_only"] = False
        state.pre_plan_mode = updated
        return "default"
    return mode


def restore_plan_phase(state, policy, *, auto_gate_open: bool):
    """按已保存的 phase 复原，并对 pre_plan_mode 复检一次。"""
    mode = recheck_pre_plan_mode(state, auto_gate_open=auto_gate_open)
    if state.phase == "plan":
        return policy_with_read_only(policy, True)
    read_only = False
    if mode != "default":
        read_only = bool((state.pre_plan_mode or {}).get("read_only"))
    return policy_with_read_only(policy, read_only)


def _plan_digest(state) -> str:
    body = [{"id": step.id, "goal": step.goal, "status": step.status,
             "evidence": list(step.evidence)} for step in state.plan]
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def request_plan_approval(state) -> tuple[ToolCall, PolicyDecision]:
    """计划成型后请求审批。未调用 apply 之前阶段保持 plan。"""
    if state.phase != "plan":
        raise ValueError("plan approval requires the plan phase")
    if not state.plan:
        raise ValueError("plan is empty")
    digest = _plan_digest(state)
    call = ToolCall("plan-approval", "plan_approval", {"plan_sha256": digest})
    decision = PolicyDecision(
        PolicyAction.REQUIRE_APPROVAL, "plan-mode-v1", "plan_approval_required",
        "plan requires approval before execute", digest, "",
        ("plan.approve",), call.id, call.name,
    )
    saved = dict(state.pre_plan_mode or {})
    saved["approval"] = "pending"
    saved["plan_sha256"] = digest
    state.pre_plan_mode = saved
    state.phase = "plan"
    return call, decision


def exit_plan(state, policy, *, auto_gate_open: bool = True):
    """离开 plan 前复检闸门。auto 已被关闭时回退 default。"""
    if state.phase != "plan":
        raise ValueError("exit_plan requires the plan phase")
    mode = recheck_pre_plan_mode(state, auto_gate_open=auto_gate_open)
    state.phase = "execute"
    read_only = False
    if mode != "default":
        read_only = bool((state.pre_plan_mode or {}).get("read_only"))
    return policy_with_read_only(policy, read_only)


def apply_plan_approval(state, policy, call: ToolCall, decision: PolicyDecision, *,
                        approved_by: str = "", auto_gate_open: bool = True):
    """没有非空批准人时不转 execute。批准走 ApprovalGrant，再离开 plan。"""
    if state.phase != "plan":
        raise ValueError("plan approval requires the plan phase")
    if not str(approved_by or "").strip():
        saved = dict(state.pre_plan_mode or {})
        saved["approval"] = "rejected"
        state.pre_plan_mode = saved
        state.phase = "plan"
        return policy_with_read_only(policy, True)
    grant = ApprovalGrant.from_decision(call, decision, approved_by.strip())
    saved = dict(state.pre_plan_mode or {})
    sealed = saved.get("plan_sha256")
    if isinstance(sealed, str) and sealed and sealed != grant.arguments_sha256:
        raise ValueError("plan approval does not match the sealed plan")
    saved["approval"] = "approved"
    saved["approved_by"] = approved_by.strip()
    state.pre_plan_mode = saved
    return exit_plan(state, policy, auto_gate_open=auto_gate_open)


def approval_handoff_evidence(state, call: ToolCall, decision: PolicyDecision) -> dict:
    """Structured handoff record: seal, approver and mode fallback proved in one place."""
    saved = dict(state.pre_plan_mode or {})
    return {
        "plan_sha256": str(saved.get("plan_sha256") or ""),
        "arguments_sha256": str(decision.arguments_sha256 or ""),
        "approval": str(saved.get("approval") or "unapproved"),
        "approved_by": str(saved.get("approved_by") or ""),
        "policy_version": str(decision.policy_version or ""),
        "mode_before": str(saved.get("mode") or "default"),
        "auto_gate_open": bool(saved.get("auto_gate_open", True)),
        "mode_after": str((state.pre_plan_mode or {}).get("mode") or "default"),
        "phase_after": state.phase,
        "call_id": call.id,
    }
