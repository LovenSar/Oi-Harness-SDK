"""domains 功能包：编程、研究、CTF 的输入转换和验收规则公开入口。"""
from __future__ import annotations

from .ctf_run_adapter import CTFRunAdapter
from .programming import (
    programming_outcome_event,
    programming_policy,
    programming_prompt,
    programming_tool_specs,
)

__all__ = [
    "CTFRunAdapter",
    "programming_outcome_event",
    "programming_policy",
    "programming_prompt",
    "programming_tool_specs",
]
