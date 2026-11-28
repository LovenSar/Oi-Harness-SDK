"""主循环单轮基准：假模型 + 假工具，锁住 loop.py 的调度下限。

口径：plain 组一轮一次模型调用、零工具；tool 组一轮两次模型调用、一次工具。
不覆盖网络、真实文件 IO 与真实 SQLite。断言用宽松上限，只拦「有人在主循环
里塞同步 IO」这类回退，不做微秒级精确比较（避免 CI 抖动误报）。
"""
from __future__ import annotations

import statistics
import time

from oi_core.contracts import ModelResponse
from oi_core.engine.runtime import AgentRuntime
from oi_core.policy import AllowAllPolicy
from oi_core.tools import ToolSpec

from fake_kit import FakeModel, FakeTool, MemoryJournal, assistant, tool_call

PROBE_SPECS = {"probe": ToolSpec(name="probe", optional=("q",), read_only=True,
                                 parallel_safe=True)}
RUNS = 50
PLAIN_P50_LIMIT_MS = 5.0
TOOL_P50_LIMIT_MS = 15.0
GROUP_TOTAL_LIMIT_MS = 500.0


def _plain_once() -> tuple[float, int, int]:
    model = FakeModel([assistant()])
    tool = FakeTool()
    runtime = AgentRuntime(model, tool, [], journal=MemoryJournal(),
                           policy=AllowAllPolicy(), tool_specs=PROBE_SPECS)
    start = time.perf_counter()
    runtime.run()
    elapsed = (time.perf_counter() - start) * 1000.0
    return elapsed, model.complete_calls + model.context_calls, len(tool.calls)


def _tool_once() -> tuple[float, int, int]:
    call = tool_call("c1", "probe")
    first = ModelResponse(
        text="",
        tool_calls=(call,),
        history_items=({"role": "assistant", "content": "", "tool_calls": [
            {"id": call.id, "type": "function",
             "function": {"name": call.name, "arguments": "{\"q\":\"x\"}"}}]},),
        finish_reason="tool_calls",
    )
    model = FakeModel([first, assistant()])
    tool = FakeTool({"probe": "ok"})
    runtime = AgentRuntime(model, tool, [], journal=MemoryJournal(),
                           policy=AllowAllPolicy(), tool_specs=PROBE_SPECS)
    start = time.perf_counter()
    runtime.run()
    elapsed = (time.perf_counter() - start) * 1000.0
    return elapsed, model.complete_calls + model.context_calls, len(tool.calls)


def _measure(runner) -> list[float]:
    # 自检：调用次数必须符合组定义，否则后面的耗时没有意义。
    elapsed, model_calls, tool_calls = runner()
    if runner is _plain_once:
        assert model_calls == 1 and tool_calls == 0, "plain 组调用次数异常"
    else:
        assert model_calls == 2 and tool_calls == 1, "tool 组调用次数异常"
    samples = [elapsed]
    samples.extend(runner()[0] for _ in range(RUNS - 1))
    return samples


def test_plain_turn_stays_under_scheduler_budget():
    samples = _measure(_plain_once)
    p50 = statistics.median(samples)
    assert p50 < PLAIN_P50_LIMIT_MS, f"plain p50={p50:.3f}ms 超出上限"
    assert sum(samples) < GROUP_TOTAL_LIMIT_MS, "plain 组总耗时超出上限"


def test_tool_turn_stays_under_scheduler_budget():
    samples = _measure(_tool_once)
    p50 = statistics.median(samples)
    assert p50 < TOOL_P50_LIMIT_MS, f"tool p50={p50:.3f}ms 超出上限"
    assert sum(samples) < GROUP_TOTAL_LIMIT_MS * 2, "tool 组总耗时超出上限"
