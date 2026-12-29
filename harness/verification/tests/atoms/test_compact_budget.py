"""压缩预算原子：物理窗口与压缩预算必须解耦。

守护的行为：``context_window_tokens`` 只用于输出上限与硬阻塞，
``compact_budget_tokens`` 才是 auto/to_fit 的触发依据。历史上 driver 不传窗口，
``loop.py`` 直接跳过整条压缩链路，只剩微压缩，导致长程 prompt 单调涨到 6 万。
"""
from __future__ import annotations

from oi_core.engine.runtime import AgentRuntime
from oi_core.policy import (PolicyAction, PolicyDecision, PolicyRequest,
                            arguments_digest)
from oi_core.tools import ToolEffect, ToolSpec

from fake_kit import FakeModel, FakeTool, MemoryJournal, assistant

_PROBE = ToolSpec("probe", (), effect=ToolEffect.WRITE)


class _Allow:
    version = "v1"

    def authorize(self, request: PolicyRequest) -> PolicyDecision:
        call = request.call
        return PolicyDecision(
            PolicyAction.ALLOW, "v1", "test-rule",
            arguments_sha256=arguments_digest(call),
            workspace=request.workspace, call_id=call.id, tool_name=call.name,
        )


def _history(count: int = 30, chars: int = 4000) -> list[dict]:
    return [{"role": "user", "content": f"m{i} " + "x" * chars}
            for i in range(count)]


def _build(*, messages=None, **kwargs) -> tuple[AgentRuntime, MemoryJournal]:
    journal = MemoryJournal()
    runtime = AgentRuntime(
        model=FakeModel([assistant()]),
        tools=FakeTool(),
        messages=list(messages or [{"role": "user", "content": "hi"}]),
        journal=journal,
        policy=_Allow(),
        tool_specs={"probe": _PROBE},
        max_turns=1,
        **kwargs,
    )
    return runtime, journal


def test_budget_defaults_to_physical_window():
    """不显式给预算时，预算回落到物理窗口，旧行为不变。"""
    runtime, _ = _build(context_window_tokens=1000)
    assert runtime.compact_budget_tokens == 1000


def test_small_budget_folds_history_even_with_large_window():
    """物理窗口很大但预算很小：auto 压缩必须真折叠，条数要降。"""
    runtime, journal = _build(
        messages=_history(),
        context_window_tokens=1_000_000,
        compact_budget_tokens=20_000,
        auto_compact_ratio=0.5,
    )
    result = runtime.run()
    compacted = [event for event in journal.events
                 if event.kind == "context_compacted"]
    assert compacted, "budget throttling must fire auto compaction"
    payload = compacted[-1].payload
    assert payload["compacted_message_count"] < payload["original_message_count"]
    assert result.turns >= 1


def test_unequal_window_event_keeps_physical_and_compact_budget():
    """压缩事件同时记录物理上限与实际触发预算。"""
    messages = [
        {"role": "user", "content": f"m{i} " + "x" * 80}
        for i in range(20)
    ]
    runtime, journal = _build(
        messages=messages,
        context_window_tokens=1000,
        compact_budget_tokens=500,
        auto_compact_ratio=0.8,
    )

    runtime.run()

    compacted = [event for event in journal.events
                 if event.kind == "context_compacted"]
    assert compacted, "unequal context and compact budgets must emit compaction"
    payload = compacted[-1].payload
    assert payload["trigger"] == "auto"
    assert payload["context_window_tokens"] == 1000
    assert payload["compact_budget_tokens"] == 500
    assert payload["trigger_threshold_tokens"] == 400
    assert payload["trigger_tokens"] >= payload["trigger_threshold_tokens"]


def test_without_window_tokens_the_compaction_path_stays_off():
    """回归守护：不传窗口时压缩链路整体跳过，只有微压缩。

    driver 传窗口以后这条不再触发；保留用例是为了让"漏传窗口"再次发生时
    有人能立刻看见后果，而不是等到长程 prompt 涨到 6 万才查。
    """
    runtime, journal = _build(messages=_history())
    runtime.run()
    assert runtime.context_window_tokens is None
    assert runtime.compact_budget_tokens is None
    assert not [event for event in journal.events if event.kind == "context_compacted"]
