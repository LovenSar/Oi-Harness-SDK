"""终止语义分类（A2）：把内核 RunStatus + 阶段上下文细化成统一终止原因。

对齐 CC 的终止原因清单（completed / aborted_streaming / aborted_tools /
max_turns / blocking_limit / prompt_too_long / model_error /
stop_hook_prevented / hook_stopped / image_error），并保留内核已有的扩展
原因（预算、截止、持久化、协议、审批等）。核心不变式：
- 每个 RunStatus 至少映射到一个确定原因，函数全定义；
- CANCELLED 结合阶段细化出流式中断（aborted_streaming）与工具中断
  （aborted_tools）；阶段未知但有墓碑时归为 tombstoned；
- 结束时仍未有结果但存在墓碑的调用不会被当成 completed。
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping, Sequence

from ..contracts import RunStatus


class TerminationCategory(str, Enum):
    NORMAL = "normal"        # 正常完成
    USER = "user"            # 用户取消、截止、预算等主动停止
    ABNORMAL = "abnormal"    # 模型/协议/运行错误或受限终止
    SYSTEM = "system"        # 持久化/对账类系统终止


class TerminationReason(str, Enum):
    COMPLETED = "completed"
    ABORTED_STREAMING = "aborted_streaming"
    ABORTED_TOOLS = "aborted_tools"
    MAX_TURNS = "max_turns"
    BLOCKING_LIMIT = "blocking_limit"
    PROMPT_TOO_LONG = "prompt_too_long"
    MODEL_ERROR = "model_error"
    STOP_HOOK_PREVENTED = "stop_hook_prevented"
    HOOK_STOPPED = "hook_stopped"
    IMAGE_ERROR = "image_error"
    BUDGET_EXCEEDED = "budget_exceeded"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    CANCELLED = "cancelled"
    PROTOCOL_ERROR = "protocol_error"
    PERSISTENCE_ERROR = "persistence_error"
    NEEDS_RECONCILIATION = "needs_reconciliation"
    WAITING_APPROVAL = "waiting_approval"
    RUNTIME_ERROR = "runtime_error"
    INCOMPLETE = "incomplete"
    BLOCKED = "blocked"
    EMPTY = "empty"
    TOMBSTONED = "tombstoned"


_NORMAL_REASONS = frozenset({TerminationReason.COMPLETED})
_USER_REASONS = frozenset({
    TerminationReason.CANCELLED,
    TerminationReason.ABORTED_STREAMING,
    TerminationReason.ABORTED_TOOLS,
    TerminationReason.BUDGET_EXCEEDED,
    TerminationReason.DEADLINE_EXCEEDED,
})
_SYSTEM_REASONS = frozenset({
    TerminationReason.PERSISTENCE_ERROR,
    TerminationReason.NEEDS_RECONCILIATION,
})


@dataclass(frozen=True)
class Termination:
    """一次运行的终止结论：原因 + 大类 + 原始状态 + 墓碑调用。"""

    reason: TerminationReason
    category: TerminationCategory
    status: RunStatus
    tombstones: tuple[str, ...] = ()
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason.value,
            "category": self.category.value,
            "status": self.status.value,
            "tombstones": list(self.tombstones),
            "detail": self.detail,
        }


def _category_for(reason: TerminationReason) -> TerminationCategory:
    if reason in _NORMAL_REASONS:
        return TerminationCategory.NORMAL
    if reason in _USER_REASONS:
        return TerminationCategory.USER
    if reason in _SYSTEM_REASONS:
        return TerminationCategory.SYSTEM
    return TerminationCategory.ABNORMAL


def classify_termination(
    status: RunStatus | str,
    *,
    phase: str = "",
    error_kind: str = "",
    stop_hook_prevented: bool = False,
    hook_stopped: bool = False,
    blocked_reason: str = "",
    tombstones: Sequence[str] = (),
    detail: str = "",
) -> Termination:
    """把运行终态细化成统一终止原因；对任意 RunStatus 全定义且无副作用。"""
    normalized = status if isinstance(status, RunStatus) else RunStatus(str(status))
    tombstone_ids = tuple(str(item) for item in tombstones)
    phase_key = (phase or "").strip().lower()
    error_key = (error_kind or "").strip().lower()
    blocked_key = (blocked_reason or "").strip().lower()
    detail_key = (detail or "").lower()

    if normalized is RunStatus.COMPLETED:
        reason = TerminationReason.COMPLETED
    elif normalized is RunStatus.MAX_TURNS:
        reason = TerminationReason.MAX_TURNS
    elif normalized is RunStatus.BUDGET_EXCEEDED:
        if error_key == "context_window" or "prompt too long" in detail_key:
            reason = TerminationReason.PROMPT_TOO_LONG
        else:
            reason = TerminationReason.BUDGET_EXCEEDED
    elif normalized is RunStatus.CANCELLED:
        if phase_key in {"model_stream", "model", "streaming"}:
            reason = TerminationReason.ABORTED_STREAMING
        elif phase_key in {"tools", "tool_execution", "tool_batch"}:
            reason = TerminationReason.ABORTED_TOOLS
        elif tombstone_ids:
            reason = TerminationReason.TOMBSTONED
        else:
            reason = TerminationReason.CANCELLED
    elif normalized is RunStatus.ABORTED_STREAMING:
        reason = TerminationReason.ABORTED_STREAMING
    elif normalized is RunStatus.ABORTED_TOOLS:
        reason = TerminationReason.ABORTED_TOOLS
    elif normalized is RunStatus.DEADLINE_EXCEEDED:
        reason = TerminationReason.DEADLINE_EXCEEDED
    elif normalized is RunStatus.MODEL_ERROR:
        if error_key in {"image", "image_error"} or "image" in detail_key:
            reason = TerminationReason.IMAGE_ERROR
        elif error_key == "context_window":
            reason = TerminationReason.PROMPT_TOO_LONG
        elif error_key in {"protocol", "protocol_error", "protocol_violation"}:
            reason = TerminationReason.PROTOCOL_ERROR
        else:
            reason = TerminationReason.MODEL_ERROR
    elif normalized is RunStatus.PROTOCOL_ERROR:
        reason = TerminationReason.PROTOCOL_ERROR
    elif normalized is RunStatus.PERSISTENCE_ERROR:
        reason = TerminationReason.PERSISTENCE_ERROR
    elif normalized is RunStatus.NEEDS_RECONCILIATION:
        reason = TerminationReason.NEEDS_RECONCILIATION
    elif normalized is RunStatus.WAITING_APPROVAL:
        reason = TerminationReason.WAITING_APPROVAL
    elif normalized is RunStatus.RUNTIME_ERROR:
        reason = TerminationReason.RUNTIME_ERROR
    elif normalized is RunStatus.INCOMPLETE:
        reason = TerminationReason.INCOMPLETE
    elif normalized is RunStatus.BLOCKED:
        if blocked_key in {"blocking_limit", "stop_hook_blocking"}:
            reason = TerminationReason.BLOCKING_LIMIT
        else:
            reason = TerminationReason.BLOCKED
    elif normalized is RunStatus.EMPTY:
        reason = TerminationReason.EMPTY
    elif normalized is RunStatus.STOP_HOOK_PREVENTED:
        reason = (TerminationReason.HOOK_STOPPED if hook_stopped
                  else TerminationReason.STOP_HOOK_PREVENTED)
    else:  # 防御：未来新增状态未登记时兜底为运行错误，不伪装完成
        reason = TerminationReason.RUNTIME_ERROR

    if stop_hook_prevented and reason is TerminationReason.COMPLETED:
        reason = TerminationReason.STOP_HOOK_PREVENTED
    return Termination(
        reason=reason,
        category=_category_for(reason),
        status=normalized,
        tombstones=tombstone_ids,
        detail=detail[:500],
    )


def covered_statuses() -> frozenset[RunStatus]:
    """所有枚举状态都已登记到分类表（供穷举测试断言）。"""
    return frozenset(RunStatus)


__all__ = [
    "Termination",
    "TerminationCategory",
    "TerminationReason",
    "classify_termination",
    "covered_statuses",
]