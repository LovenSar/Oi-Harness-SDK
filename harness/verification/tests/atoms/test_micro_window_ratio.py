"""轻量压缩的窗口口径触发：按 token 预算而非固定字符数。

职责：锁住 micro 触发阈值在「给了窗口比例」与「没给」两种配置下的行为差异。
契约：token 口径只在 window 与 ratio 同时存在时生效；其余情况退回字符阈值。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from oi_core.budget import reset_token_ratio
from oi_core.engine.loop import _micro_over_threshold


class FixedEstimator:
    """替身：估算值由构造参数决定，不依赖真实字节。"""

    def __init__(self, tokens: int) -> None:
        self.tokens = tokens

    def estimate_request_tokens(self, messages, output_tokens):
        return self.tokens


def _runtime(tokens: int, min_tokens=None, min_chars=200_000):
    return SimpleNamespace(
        model=FixedEstimator(tokens),
        _micro_compact_min_tokens=min_tokens,
        _micro_compact_min_chars=min_chars,
    )


@pytest.fixture(autouse=True)
def _clean_ratio():
    reset_token_ratio()
    yield
    reset_token_ratio()


def test_token_threshold_triggers_below_char_threshold():
    """token 预算已满就触发，哪怕字符数远小于旧的 20 万阈值。"""
    runtime = _runtime(tokens=500_000, min_tokens=500_000)
    assert _micro_over_threshold(runtime, [{"role": "user", "content": "short"}]) is True


def test_token_threshold_does_not_trigger_early():
    """token 预算没到就不触发，哪怕字符数已经超过旧阈值。"""
    runtime = _runtime(tokens=100_000, min_tokens=500_000)
    long_messages = [{"role": "user", "content": "x" * 300_000}]
    assert _micro_over_threshold(runtime, long_messages) is False


def test_char_threshold_still_applies_without_window_ratio():
    """没配窗口比例时保持旧行为：按字符数判断。"""
    runtime = _runtime(tokens=0, min_tokens=None, min_chars=200_000)
    assert _micro_over_threshold(runtime, [{"role": "user", "content": "x" * 250_000}]) is True
    assert _micro_over_threshold(runtime, [{"role": "user", "content": "x" * 100_000}]) is False


def test_estimator_failure_falls_back_to_chars():
    """估算抛异常不得阻断主循环，退化为字符口径。"""
    class Broken:
        def estimate_request_tokens(self, messages, output_tokens):
            raise RuntimeError("boom")

    runtime = SimpleNamespace(
        model=Broken(),
        _micro_compact_min_tokens=500_000,
        _micro_compact_min_chars=200_000,
    )
    assert _micro_over_threshold(runtime, [{"role": "user", "content": "x" * 250_000}]) is True


def test_invalid_window_ratio_rejected():
    """契约：窗口比例必须落在 (0, 1]。"""
    from oi_core.engine.runtime import AgentRuntime

    for bad in (0, -1, 1.5):
        with pytest.raises(ValueError):
            AgentRuntime(
                model=FixedEstimator(1), tools=SimpleNamespace(),
                messages=[{"role": "user", "content": "x"}],
                tool_specs={}, context_window_tokens=1000,
                micro_compact_window_ratio=bad,
            )
