"""AWD/KOH 领域适配器。

当前只落地 I5a 的契约层（``targets`` + ``primitives``）。五角色编排、
TaskPlan 保底链与 commander 动态分配等运行时部分，等真实 KOH/AWD 赛事
再接入，避免无靶机时过度设计。
"""
from .primitives import AwdPrimitives, UnsupportedOperation
from .targets import (
    AwdError, InvalidTarget, Target, TargetRegistry, UnknownTargetId, normalize_target_id,
)

__all__ = [
    "AwdError", "AwdPrimitives", "InvalidTarget", "Target", "TargetRegistry",
    "UnknownTargetId", "UnsupportedOperation", "normalize_target_id",
]
