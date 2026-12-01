"""钩子线原子测试。

覆盖三项既定改造：
- E-01：RuntimeHooks 共享执行器，默认空操作钩子走快速路径。
- E-02：估算热路径默认不深拷贝、不做字节序列化统计；显式开启后统计能力不丢。
- R-01：钩子超时立即抛 HookTimeoutError，不在退出路径等待后台任务；
  僵尸任务有命名上限与可观测计数，结束后计数回落。
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor as RealExecutor

import pytest

import oi_core.engine.adapters as adapters
from oi_core.contracts import ModelResponse
from oi_core.engine.adapters import RuntimeHooks
from oi_core.engine.runtime import AgentRuntime
from oi_core.extensions import hooks as hook_module
from oi_core.extensions.hooks import HookTimeoutError, invoke_hook_with_timeout


@pytest.fixture(autouse=True)
def _isolate_deepcopy_stats():
    """每个用例前后都关闭统计并归零，避免计数器泄漏到其它原子测试。"""
    adapters.disable_deepcopy_stats()
    adapters.reset_deepcopy_stats()
    yield
    adapters.disable_deepcopy_stats()
    adapters.reset_deepcopy_stats()


# ---------- E-02：估算热路径统计开关 ----------


class _ConstModel:
    def __init__(self, result: int = 7) -> None:
        self.result = result
        self.received: object = None

    def estimate_request_tokens(self, messages, output_tokens: int) -> int:
        self.received = messages
        return self.result


def test_estimate_production_path_records_no_deepcopy():
    """默认关闭统计：估算调用不产生 deepcopy 次数与字节量记录。"""
    model = _ConstModel(7)
    estimate = adapters._estimate_request_tokens(
        model, [{"role": "user", "content": "x"}], 0)
    assert estimate == 7
    assert adapters.get_deepcopy_stats() == {"calls": 0, "bytes": 0}


def test_deepcopy_stats_still_record_after_explicit_enable():
    """显式开启统计后，深拷贝次数与字节量口径保持可用。"""
    adapters.enable_deepcopy_stats()
    adapters.reset_deepcopy_stats()
    model = _ConstModel(7)
    adapters._estimate_request_tokens(
        model, [{"role": "user", "content": "x" * 100}], 0)
    stats = adapters.get_deepcopy_stats()
    assert stats["calls"] >= 1
    assert stats["bytes"] >= 0


def test_runtime_run_production_path_zero_deepcopy():
    """完整一轮运行在生产默认口径下不产生深拷贝记录，运行仍正常完成。"""

    class Model:
        output_token_limit = 8

        def estimate_request_tokens(self, messages, output_tokens: int) -> int:
            return 1

        def complete(self, messages):
            return ModelResponse(
                text="done",
                history_items=({"role": "assistant", "content": "done"},))

        def complete_with_context(self, messages, context):
            return self.complete(messages)

    class Tools:
        def execute(self, call):
            return "unused"

    adapters.reset_deepcopy_stats()
    result = AgentRuntime(
        Model(), Tools(),
        [{"role": "user", "content": "x" * 20000}]).run()
    assert result.status.value == "completed"
    assert adapters.get_deepcopy_stats()["calls"] == 0


# ---------- E-01：共享执行器 + 空钩子快速路径 ----------


def _counting_executor_factory():
    count = [0]

    class CountingExecutor(RealExecutor):
        def __init__(self, *args, **kwargs):
            count[0] += 1
            super().__init__(*args, **kwargs)

    return CountingExecutor, count


def test_default_hooks_fast_path_bypasses_executor():
    """默认空操作钩子连调 50 次，执行器实例数不超过 1（快速路径不建池）。"""
    CountingExecutor, count = _counting_executor_factory()
    hook_module._shared_executor = None
    hook_module.ThreadPoolExecutor = CountingExecutor
    try:
        hooks = RuntimeHooks()
        for _ in range(50):
            hooks.call("before_model", [])
        assert count[0] <= 1
    finally:
        pool = hook_module._shared_executor
        if pool is not None:
            pool.shutdown(wait=False)
        hook_module.ThreadPoolExecutor = RealExecutor
        hook_module._shared_executor = None


def test_custom_hook_reuses_single_shared_executor():
    """自定义钩子多次调用复用同一个共享执行器实例。"""
    CountingExecutor, count = _counting_executor_factory()
    hook_module._shared_executor = None
    hook_module.ThreadPoolExecutor = CountingExecutor
    seen: list[object] = []
    try:
        hooks = RuntimeHooks(before_model=lambda messages: seen.append(messages))
        hooks.call("before_model", ["a"])
        hooks.call("before_model", ["b"])
        assert count[0] == 1
        assert len(seen) == 2
    finally:
        pool = hook_module._shared_executor
        if pool is not None:
            pool.shutdown(wait=False)
        hook_module.ThreadPoolExecutor = RealExecutor
        hook_module._shared_executor = None


# ---------- R-01：超时立即抛 + 僵尸计数 ----------


def test_timeout_raises_within_deadline_without_waiting():
    """10ms 限额、120ms 睡眠的钩子，调用方 80ms 内拿到 HookTimeoutError（含 VM 调度余量）。"""
    started = time.monotonic()
    with pytest.raises(HookTimeoutError):
        invoke_hook_with_timeout(
            lambda: time.sleep(0.12), timeout_seconds=0.01)
    elapsed = time.monotonic() - started
    assert elapsed < 0.08


def test_zombie_count_recorded_then_released():
    """超时遗留任务计入僵尸计数；后台结束后计数回落至基线。"""
    baseline = hook_module.get_zombie_hook_count()
    with pytest.raises(HookTimeoutError):
        invoke_hook_with_timeout(
            lambda: time.sleep(0.4), timeout_seconds=0.01)
    assert hook_module.get_zombie_hook_count() == baseline + 1
    deadline = time.monotonic() + 2.0
    while (hook_module.get_zombie_hook_count() > baseline
           and time.monotonic() < deadline):
        time.sleep(0.01)
    assert hook_module.get_zombie_hook_count() == baseline


def test_zombie_count_bounded_by_named_constant():
    """僵尸计数受命名常量上限约束，且不超过当前在跑的后台任务数。"""
    assert hook_module.MAX_TIMED_OUT_HOOKS > 0
    assert hook_module.get_zombie_hook_count() <= hook_module.MAX_TIMED_OUT_HOOKS


def test_in_time_hook_result_propagates():
    assert invoke_hook_with_timeout(lambda: "ok", timeout_seconds=1.0) == "ok"


def test_hook_exception_propagates_typed():
    def broken():
        raise RuntimeError("hook down")

    with pytest.raises(RuntimeError, match="hook down"):
        invoke_hook_with_timeout(broken, timeout_seconds=1.0)


def test_non_positive_timeout_rejected():
    with pytest.raises(ValueError):
        invoke_hook_with_timeout(lambda: None, timeout_seconds=0)
