"""C4：rapid refill 护栏——连续两轮窗口内 auto 压缩最多发生一次。

守护行为：上一轮刚 auto 压缩过，本轮抑制 auto 折叠，发
``auto_compact_suppressed`` 事件并带回抑制原因；overflow(to_fit) 不受限。
"""
from __future__ import annotations

from oi_core.contracts import ModelResponse
from oi_core.engine.runtime import AgentRuntime
from oi_core.policy import (PolicyAction, PolicyDecision, PolicyRequest,
                            arguments_digest)
from oi_core.tools import ToolEffect, ToolSpec

from fake_kit import FakeModel, FakeTool, MemoryJournal, assistant, tool_call

_PROBE = ToolSpec("probe", (), effect=ToolEffect.WRITE)


def _tool_first_response() -> ModelResponse:
    return ModelResponse(
        text="go",
        tool_calls=(tool_call("c1", "probe"),),
        history_items=({"role": "assistant", "content": "go"},),
    )


class _Allow:
    version = "v1"

    def authorize(self, request: PolicyRequest) -> PolicyDecision:
        call = request.call
        return PolicyDecision(
            PolicyAction.ALLOW, "v1", "test-rule",
            arguments_sha256=arguments_digest(call),
            workspace=request.workspace, call_id=call.id, tool_name=call.name,
        )


def _history(count: int = 30, chars: int = 4000):
    return [{"role": "user", "content": f"m{i} " + "x" * chars}
            for i in range(count)]


def _build(turns: int = 2, **kwargs) -> tuple[AgentRuntime, MemoryJournal]:
    journal = MemoryJournal()
    # 首轮必须带工具调用，才能驱动出第二轮，护栏才有机会在第二轮生效。
    script = [_tool_first_response()] + [assistant() for _ in range(turns - 1)]
    runtime = AgentRuntime(
        model=FakeModel(script),
        tools=FakeTool(),
        messages=_history(),
        journal=journal,
        policy=_Allow(),
        tool_specs={"probe": _PROBE},
        max_turns=turns,
        **kwargs,
    )
    return runtime, journal


def test_second_turn_auto_compact_is_suppressed():
    runtime, journal = _build(
        context_window_tokens=1_000_000,
        compact_budget_tokens=20_000,
        auto_compact_ratio=0.5,
    )
    runtime.run()

    compacted = [e for e in journal.events if e.kind == "context_compacted"]
    assert compacted, "first turn must fire auto compaction"

    suppressed = [e for e in journal.events if e.kind == "auto_compact_suppressed"]
    assert len(suppressed) == 1
    payload = suppressed[0].payload
    assert payload["reason"].startswith("rapid_refill_guard:")
    assert payload["previous_turn_auto_compacted"] is True
    # 抑制本轮不发 auto，护栏标志复位，下一轮窗口重新允许 auto。
    assert runtime._auto_compacted_last_turn is False


def test_first_turn_does_not_emit_suppressed_guard():
    runtime, journal = _build(
        turns=1,
        context_window_tokens=1_000_000,
        compact_budget_tokens=20_000,
        auto_compact_ratio=0.5,
    )
    # 首轮之前标志为初始 False，不应出现抑制事件。
    assert runtime._auto_compacted_last_turn is False
    runtime.run()
    assert not [e for e in journal.events if e.kind == "auto_compact_suppressed"]
