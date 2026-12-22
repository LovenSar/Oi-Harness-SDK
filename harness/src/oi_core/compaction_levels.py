"""C7：四级压缩的触发分工矩阵与手动压缩入口。

四级：
- micro：清理旧的、可重算的工具结果（不调用模型）。
- auto：按阈值触发折叠，允许调用 LLM 摘要（失败有断路器）。
- manual：调用方显式请求立即压缩，绕过阈值但不绕过取消检查。
- overflow：请求本身放不下/达到阻塞阈值时的兜底折叠，不走 auto 断路器。
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Mapping, Sequence

from .context._core import (
    CONTEXT_WINDOW_BLOCKING_RATIO,
    compact_messages,
)


class CompactionLevel(str, Enum):
    NONE = "none"
    MICRO = "micro"
    AUTO = "auto"
    MANUAL = "manual"
    OVERFLOW = "overflow"


@dataclass(frozen=True)
class CompactionFacts:
    """Inputs that decide which tier runs; every threshold is explicit."""

    estimated_tokens: int
    context_window_tokens: int
    auto_ratio: float = 0.8
    warning_ratio: float = 0.85
    blocking_ratio: float = CONTEXT_WINDOW_BLOCKING_RATIO
    micro_savings_tokens: int = 0
    micro_min_saved_tokens: int = 256
    manual_requested: bool = False
    request_fits: bool = True
    auto_circuit_open: bool = False
    rapid_refill: bool = False

    def __post_init__(self) -> None:
        if type(self.estimated_tokens) is not int or self.estimated_tokens < 0:
            raise ValueError("estimated_tokens must be a non-negative integer")
        if type(self.context_window_tokens) is not int or self.context_window_tokens < 1:
            raise ValueError("context_window_tokens must be a positive integer")
        for name in ("auto_ratio", "warning_ratio", "blocking_ratio"):
            value = getattr(self, name)
            if type(value) not in {int, float} or not 0 < float(value) <= 1:
                raise ValueError(f"{name} must be in (0, 1]")
        if not float(self.auto_ratio) <= float(self.warning_ratio) <= float(self.blocking_ratio):
            raise ValueError("ratios must satisfy auto <= warning <= blocking")


def choose_compaction_level(facts: CompactionFacts) -> CompactionLevel:
    """Deterministic trigger matrix shared by runtime and tests."""
    if facts.manual_requested:
        return CompactionLevel.MANUAL
    ratio = facts.estimated_tokens / facts.context_window_tokens
    if not facts.request_fits or ratio >= facts.blocking_ratio:
        return CompactionLevel.OVERFLOW
    if (facts.micro_savings_tokens >= facts.micro_min_saved_tokens
            and ratio >= facts.warning_ratio):
        return CompactionLevel.MICRO
    if ratio >= facts.auto_ratio and not facts.auto_circuit_open and not facts.rapid_refill:
        return CompactionLevel.AUTO
    return CompactionLevel.NONE


def manual_compact(messages: Sequence[Mapping[str, Any]], *,
                   keep_recent: int = 12,
                   summary_chars: int | None = None,
                   weights: Mapping[str, int] | None = None,
                   retained: Any = None,
                   extract_values: Callable[[str], Sequence[str]] | None = None,
                   should_cancel: Callable[[], bool] | None = None,
                   ) -> tuple[list[dict[str, Any]], str, CompactionLevel]:
    """Caller-requested immediate fold; reuses the single compact_messages path."""
    if callable(should_cancel) and should_cancel():
        raise RuntimeError("manual compaction cancelled")
    rows = [dict(message) for message in messages]
    compacted, summary = compact_messages(
        rows, keep_recent=keep_recent, summary_chars=summary_chars,
        weights=weights, retained=retained, extract_values=extract_values)
    return compacted, summary, CompactionLevel.MANUAL


__all__ = [
    "CompactionFacts", "CompactionLevel", "choose_compaction_level",
    "manual_compact",
]