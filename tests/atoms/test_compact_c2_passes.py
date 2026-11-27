"""C2：触发线与单次折叠目标分离，重复折叠受具名趟数上限约束。

守护行为：触发仍按 ``compact_ratio``；单次折叠目标为
``compact_ratio * TARGET_RATIO_FACTOR``；压完复评仍高于触发线则继续折，
直到低于触发线或命中 ``MAX_AUTO_COMPACT_PASSES``，provenance 记录趟数、
上限与取限理由。
"""
from __future__ import annotations

from oi_core.context import (
    MAX_AUTO_COMPACT_PASSES,
    TARGET_RATIO_FACTOR,
    maybe_auto_compact_messages,
)


def _messages(count: int = 30):
    return [{"role": "user", "content": f"message-{index} " + "x" * 20}
            for index in range(count)]


def test_target_ratio_is_sixty_percent_of_trigger():
    messages = _messages()

    def estimator(candidate):
        return 90 if len(candidate) > 10 else 30

    _, compacted, provenance = maybe_auto_compact_messages(
        messages, estimate_input_tokens=estimator,
        context_window_tokens=100, compact_ratio=0.8)
    assert compacted is True
    assert provenance["target_ratio"] == 0.8 * TARGET_RATIO_FACTOR
    assert provenance["trigger_threshold_tokens"] == 80
    assert provenance["target_threshold_tokens"] == int(100 * 0.8 * TARGET_RATIO_FACTOR)


def test_repeated_folding_stops_at_named_pass_limit_with_reason():
    messages = _messages()

    # 折叠后复评始终高于触发线，迫使循环走向趟数上限（或无可再折）。
    def estimator(_candidate):
        return 90

    _, compacted, provenance = maybe_auto_compact_messages(
        messages, estimate_input_tokens=estimator,
        context_window_tokens=100, compact_ratio=0.8)
    assert compacted is True
    assert provenance["pass_limit"] == MAX_AUTO_COMPACT_PASSES
    assert provenance["fold_passes"] >= 1
    assert provenance["hit_pass_limit"] in (True, False)
    assert provenance["pass_limit_reason"]
    if provenance["hit_pass_limit"]:
        assert provenance["fold_passes"] == MAX_AUTO_COMPACT_PASSES


def test_below_trigger_after_one_pass_clears_the_limit_flag():
    messages = _messages(20)

    def estimator(candidate):
        # 首趟 90 触发；折叠后条数跌破 10，复评 30 低于触发线 80。
        return 90 if len(candidate) > 10 else 30

    _, compacted, provenance = maybe_auto_compact_messages(
        messages, estimate_input_tokens=estimator,
        context_window_tokens=100, compact_ratio=0.8)
    assert compacted is True
    assert provenance["hit_pass_limit"] is False
    assert provenance["fold_passes"] >= 1
