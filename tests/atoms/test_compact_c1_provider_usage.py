"""C1：压缩触发尺子优先用 provider 真实输入用量，缺失才退回本地估算。

守护行为：``maybe_auto_compact_messages`` 接受上一轮 provider 上报的真实
输入 tokens；有值时按它与触发线比较并标 ``token_source=provider``，无值或
非法时退回估算器并标 ``token_source=estimate``。
"""
from __future__ import annotations

from types import SimpleNamespace

from oi_core.context import maybe_auto_compact_messages, provider_input_tokens


def _messages(count: int = 25):
    return [{"role": "user", "content": f"message-{index} " + "x" * 20}
            for index in range(count)]


def _estimator(candidate):
    return 90 if len(candidate) > 15 else 30


def test_provider_prefers_direct_input_tokens():
    response = SimpleNamespace(input_tokens=123, metrics={"baseTokenCount": 70,
                                                           "incrementalTokenCount": 30})
    assert provider_input_tokens(response) == 123


def test_provider_falls_back_to_metrics_sum():
    response = SimpleNamespace(input_tokens=None,
                               metrics={"baseTokenCount": 70,
                                        "incrementalTokenCount": 30})
    assert provider_input_tokens(response) == 100


def test_provider_none_when_usage_incomplete():
    assert provider_input_tokens(SimpleNamespace(input_tokens=None, metrics={})) is None
    bad = SimpleNamespace(input_tokens=None,
                          metrics={"baseTokenCount": -5, "incrementalTokenCount": 30})
    assert provider_input_tokens(bad) is None
    assert provider_input_tokens(SimpleNamespace(input_tokens=-1, metrics={})) is None


def test_auto_compact_uses_provider_usage_as_ruler():
    messages = _messages()
    result, compacted, provenance = maybe_auto_compact_messages(
        messages, estimate_input_tokens=_estimator,
        context_window_tokens=100, compact_ratio=0.8,
        provider_input_tokens=90)
    assert compacted is True
    assert provenance["token_source"] == "provider"
    assert provenance["trigger_tokens"] == 90
    assert provenance["trigger_threshold_tokens"] == 80


def test_auto_compact_falls_back_to_estimate_without_provider():
    messages = _messages()
    result, compacted, provenance = maybe_auto_compact_messages(
        messages, estimate_input_tokens=_estimator,
        context_window_tokens=100, compact_ratio=0.8)
    assert compacted is True
    assert provenance["token_source"] == "estimate"
    assert provenance["trigger_tokens"] == 90


def test_auto_compact_provider_below_threshold_skips_even_if_estimate_high():
    messages = _messages()
    result, compacted, provenance = maybe_auto_compact_messages(
        messages, estimate_input_tokens=_estimator,
        context_window_tokens=100, compact_ratio=0.8,
        provider_input_tokens=50)
    assert compacted is False
    assert provenance is None
    assert result == messages
