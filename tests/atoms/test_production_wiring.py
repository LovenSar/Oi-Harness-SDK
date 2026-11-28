"""生产装配守护：三个压缩旋钮必须在 CTF 生产 runtime 上真正传下去。

为什么需要这条：长跑驱动配了 micro 窗口比、尾部保留 token、micro 工具白名单，
但生产入口曾经只传 context_window_tokens——等于验证的是另一个系统。本测试
同时锁住常量取值、传参点和内核侧落地，任一处被删都会红。
"""
from __future__ import annotations

import inspect

from agent_runtime.domains.ctf_run_adapter import (
    COMPACT_KEEP_RECENT_TOKENS,
    MICRO_COMPACT_TOOL_ALLOWLIST,
    MICRO_COMPACT_WINDOW_RATIO,
    CTFRunAdapter,
)

from fake_kit import FakeModel, FakeTool, assistant
from oi_core.engine.runtime import AgentRuntime

WINDOW = 1_048_576


def test_compaction_knobs_keep_the_validated_values():
    assert MICRO_COMPACT_WINDOW_RATIO == 0.72
    assert COMPACT_KEEP_RECENT_TOKENS == 40_000
    assert MICRO_COMPACT_TOOL_ALLOWLIST == ("read_file", "read_files", "bash",
                                            "bash_batch")


def test_build_runtime_passes_all_three_knobs():
    source = inspect.getsource(CTFRunAdapter.build_runtime)
    for name in ("micro_compact_window_ratio", "compact_keep_recent_tokens",
                 "micro_compact_tool_allowlist"):
        assert f"{name}=" in source, f"生产 runtime 未接 {name}"


def test_kernel_lands_all_three_knobs_as_non_null():
    runtime = AgentRuntime(
        FakeModel([assistant()]), FakeTool(), [],
        context_window_tokens=WINDOW,
        micro_compact_window_ratio=MICRO_COMPACT_WINDOW_RATIO,
        compact_keep_recent_tokens=COMPACT_KEEP_RECENT_TOKENS,
        micro_compact_tool_allowlist=MICRO_COMPACT_TOOL_ALLOWLIST,
    )
    # micro 阈值由窗口 × 比例算出，落在 auto 线 0.8 之下，避免 micro 抢跑。
    assert runtime._micro_compact_min_tokens == int(WINDOW * 0.72)
    assert runtime._micro_compact_min_tokens < int(WINDOW * 0.8)
    assert runtime._compact_keep_recent_tokens == 40_000
    assert tuple(runtime._micro_compact_tool_allowlist) == MICRO_COMPACT_TOOL_ALLOWLIST
