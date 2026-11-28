"""C3：micro 压缩净省不足阈值时整批回滚，并记录实际净省值。

守护行为：接入 token 估算器时，``micro_compact_messages`` 返回
``(messages, changed, meta)``；净省 token 低于 ``MICRO_COMPACT_MIN_SAVED_TOKENS``
时消息恢复原样、``changed=False``、``rolled_back=True``，meta 记录本次实际净省
（可为负）。未接估算器时只做字符代理观测，不触发回滚。
"""
from __future__ import annotations

import pytest

from oi_core.context import (
    MICRO_COMPACT_CLEARED, MICRO_COMPACT_MIN_SAVED_TOKENS, micro_compact_messages,
)


def _tool_messages(old: str, recent: str):
    return [
        {"role": "tool", "tool_call_id": "c1", "content": old},
        {"role": "tool", "tool_call_id": "c2", "content": recent},
    ]


def test_rolls_back_when_estimator_saved_below_threshold():
    messages = _tool_messages("a" * 2000, "b" * 400)

    def estimator(candidate):
        # 原消息 1000 token，清空后仍计 900 token，净省 100 < 256。
        return 1000 if len(candidate[0]["content"]) > 1000 else 900

    result, changed, meta = micro_compact_messages(
        messages, keep_recent=1, estimate_tokens=estimator)
    assert changed is False
    assert meta["rolled_back"] is True
    assert meta["estimate_source"] == "estimator"
    assert meta["threshold_tokens"] == MICRO_COMPACT_MIN_SAVED_TOKENS
    assert meta["net_saved_tokens"] == 100
    assert result == messages


def test_keeps_change_when_estimator_saved_enough():
    messages = _tool_messages("a" * 2000, "b" * 400)

    def estimator(candidate):
        return 1000 if len(candidate[0]["content"]) > 1000 else 500

    result, changed, meta = micro_compact_messages(
        messages, keep_recent=1, estimate_tokens=estimator)
    assert changed is True
    assert meta["rolled_back"] is False
    assert meta["estimate_source"] == "estimator"
    assert meta["net_saved_tokens"] == 500
    assert "a" * 2000 not in result[0]["content"]


def test_without_estimator_does_not_roll_back_on_chars_proxy():
    messages = _tool_messages("a" * 301, "b" * 400)
    result, changed, meta = micro_compact_messages(messages, keep_recent=1)
    # 无估算器：字符代理只用于观测，不做收益回滚判定。
    assert changed is True
    assert meta["rolled_back"] is False
    assert meta["estimate_source"] == "chars_proxy"
    assert "net_saved_tokens" in meta


def test_no_compactable_history_reports_zero_saving():
    messages = [{"role": "user", "content": "hi"},
                {"role": "assistant", "content": "hello"}]
    result, changed, meta = micro_compact_messages(messages)
    assert changed is False
    assert meta["rolled_back"] is False
    assert meta["net_saved_tokens"] == 0


@pytest.mark.parametrize("embedded", [False, True])
def test_repeated_micro_compaction_keeps_the_original_excerpt(embedded):
    old = "a" * 299 + " " + "z" * 900
    recent = " keep\r\nthis recent body\t "
    messages = _tool_messages(old, recent)
    if embedded:
        messages = [{"role": "user", "content": (
            f"[tool_result call_id=c1 name=read_file status=ok]\n{old}\n\n"
            f"[tool_result call_id=c2 name=read_file status=ok]\n{recent}")}]

    once, changed, _ = micro_compact_messages(messages, keep_recent=1)
    twice, changed_again, meta = micro_compact_messages(once, keep_recent=1)

    assert changed is True
    assert once[0]["content"].count(MICRO_COMPACT_CLEARED) == 1
    assert f"[excerpt] {old[:300]}" in once[0]["content"]
    assert any(recent in item["content"] for item in once)
    assert twice == once
    assert changed_again is False
    assert meta["net_saved_chars"] == 0


@pytest.mark.parametrize("embedded", [False, True])
def test_padded_clear_marker_is_still_compactable(embedded):
    padded = " " * 4096 + MICRO_COMPACT_CLEARED + " " * 4096
    messages = _tool_messages(padded, "recent")
    if embedded:
        messages = [{"role": "user", "content": (
            f"[tool_result call_id=c1 name=read_file status=ok]\n{padded}\n\n"
            "[tool_result call_id=c2 name=read_file status=ok]\nrecent")}]

    compacted, changed, meta = micro_compact_messages(messages, keep_recent=1)

    assert changed is True
    assert meta["net_saved_chars"] >= 8192
    assert MICRO_COMPACT_CLEARED in compacted[0]["content"]
