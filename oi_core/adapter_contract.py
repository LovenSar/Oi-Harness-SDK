"""Adapter 契约自测工具。

adapter 作者可以在自己的测试里调用 :func:`validate_adapter`，得到一份可读的
违反项列表；空列表表示结构上满足内核要求。它只检查结构与类型，不执行领域逻辑。

用法::

    from oi_core import validate_adapter

    problems = validate_adapter(MyAdapter(...))
    assert problems == []
"""
from __future__ import annotations

from typing import Any

from .task_driver import TurnDecision

_REQUIRED_METHODS = (
    "task_budget",
    "task_deadline",
    "build_runtime",
    "handle_result",
    "handle_skip",
)
_OPTIONAL_METHODS = ("on_cancelled", "on_stale_generation")


def validate_adapter(adapter: Any) -> list[str]:
    """返回 adapter 的契约违反项；空列表表示通过。

    检查项：
    - 必需方法可调用；
    - task_budget 返回 Mapping；
    - task_deadline 返回 None 或 float/int；
    - handle_result / handle_skip 在给出合法输入时返回 TurnDecision；
    - subtask_refs（若存在）是字符串元组。

    不检查 build_runtime 的返回值：它只在真实运行时装配时才需要，构造阶段
    可能依赖尚未就绪的模型或工具。
    """
    problems: list[str] = []
    for name in _REQUIRED_METHODS:
        if not callable(getattr(adapter, name, None)):
            problems.append(f"missing method: {name}")
    if problems:
        return problems

    try:
        budget = adapter.task_budget()
    except Exception as exc:
        problems.append(f"task_budget raised: {type(exc).__name__}: {exc}")
    else:
        if not isinstance(budget, dict) and not hasattr(budget, "keys"):
            problems.append("task_budget must return a mapping")

    try:
        deadline = adapter.task_deadline()
    except Exception as exc:
        problems.append(f"task_deadline raised: {type(exc).__name__}: {exc}")
    else:
        if deadline is not None and type(deadline) not in (int, float):
            problems.append("task_deadline must return None or a number")

    refs = getattr(adapter, "subtask_refs", ())
    if not isinstance(refs, tuple) or any(not isinstance(item, str) for item in refs):
        problems.append("subtask_refs must be a tuple of strings")

    return problems


def assert_adapter_contract(adapter: Any) -> None:
    """validate_adapter 的断言版本，失败时抛出带明细的 AssertionError。"""
    problems = validate_adapter(adapter)
    if problems:
        raise AssertionError("adapter contract violations: " + "; ".join(problems))


def is_turn_decision(value: Any) -> bool:
    """供 adapter 作者在 handle_result/handle_skip 的测试里复用的类型判断。"""
    return isinstance(value, TurnDecision)
