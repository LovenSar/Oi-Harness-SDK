"""上下文压缩拆分回归：空历史、全员可压缩、预算不足、净省回滚、保留最近消息。

守护行为：拆分只改代码结构，不改消息数量与顺序、保留/清除规则、token 预算、
净省门槛、回滚条件与摘要生成位置。每个用例都从公开入口断言可见结果。
"""
from __future__ import annotations

from oi_core.context import (
    MICRO_COMPACT_CLEARED,
    SUMMARY_PREFIX,
    compact_messages,
    compact_messages_to_fit,
    maybe_auto_compact_messages,
    micro_compact_messages,
)

SUMMARY_CHARS = 300


def _assistant_history(count: int) -> list[dict]:
    return [{"role": "assistant", "content": f"step-{index} " + "x" * 40}
            for index in range(count)]


def _tail_after_summary(compacted: list[dict]) -> list[dict]:
    index = next(
        (position for position, item in enumerate(compacted)
         if isinstance(item, dict)
         and str(item.get("content") or "").startswith(SUMMARY_PREFIX)),
        -1,
    )
    return compacted[index + 1:]


# ---------- 空历史 ----------


def test_empty_history_is_unchanged_at_every_entry_point():
    assert compact_messages([], max_messages=0) == ([], "")
    assert compact_messages_to_fit([], lambda _messages, _output: True) == (
        [], False, None)
    assert maybe_auto_compact_messages(
        [], estimate_input_tokens=lambda _messages: 10,
        context_window_tokens=100,
    ) == ([], False, None)

    result, changed, meta = micro_compact_messages([])
    assert result == []
    assert changed is False
    assert meta["rolled_back"] is False
    assert meta["net_saved_tokens"] == 0


# ---------- 全部可压缩 ----------


def test_all_messages_compressible_fold_into_one_summary():
    messages = _assistant_history(6)

    compacted, summary = compact_messages(
        messages, max_messages=2, keep_recent=2, summary_chars=SUMMARY_CHARS)

    # 没有 system 前缀、首条不是 user：全部历史进入折叠，只留摘要与最近 2 条。
    assert len(compacted) == 3
    assert compacted[0] == {"role": "user", "content": summary}
    assert summary.startswith(SUMMARY_PREFIX)
    assert compacted[1:] == messages[-2:]
    assert all(message not in compacted for message in messages[:4])


def test_all_tool_results_compressible_clear_every_old_result():
    messages = [
        {"role": "tool", "tool_call_id": f"c{index}", "name": "read_file",
         "content": "r" * 400}
        for index in range(4)
    ]

    compacted, changed, meta = micro_compact_messages(messages, keep_recent=1)

    assert changed is True
    assert len(compacted) == len(messages)
    assert meta["rolled_back"] is False
    for index in range(3):
        assert MICRO_COMPACT_CLEARED in compacted[index]["content"]
        assert compacted[index]["tool_call_id"] == messages[index]["tool_call_id"]
    assert compacted[3]["content"] == messages[3]["content"]


# ---------- 预算不足 ----------


def test_compact_to_fit_exhausts_keep_ladder_when_budget_never_met():
    messages = _assistant_history(8)
    attempts: list[int] = []

    def never_fits(candidate, _output_tokens):
        attempts.append(len(candidate))
        return False

    compacted, changed, provenance = compact_messages_to_fit(
        messages, never_fits, summary_chars=SUMMARY_CHARS)

    assert changed is True
    assert provenance is not None
    # 预算始终不够：压缩走到最后一级 keep_recent=1，只保留最新一条原文。
    assert len(compacted) < len(messages)
    assert compacted[-1] == messages[-1]
    assert compacted[-2]["content"].startswith(SUMMARY_PREFIX)
    assert max(attempts) == len(messages)


def test_auto_compact_stops_at_pass_limit_when_target_never_reached():
    messages = [{"role": "user", "content": f"m{index} " + "x" * 20}
                for index in range(25)]

    def always_hot(_candidate):
        return 200

    result, compacted, provenance = maybe_auto_compact_messages(
        messages, estimate_input_tokens=always_hot,
        context_window_tokens=100, compact_ratio=0.8, summary_chars=SUMMARY_CHARS)

    assert compacted is True
    assert provenance["fold_passes"] == provenance["pass_limit"]
    assert provenance["hit_pass_limit"] is True
    assert result[-1] == messages[-1]


# ---------- 净省不足回滚 ----------


def test_micro_compact_rolls_back_when_net_savings_below_threshold():
    messages = [
        {"role": "tool", "tool_call_id": "c1", "name": "read_file",
         "content": "a" * 2000},
        {"role": "tool", "tool_call_id": "c2", "name": "read_file",
         "content": "b" * 400},
    ]

    def estimator(candidate):
        # 压缩前 1000 token，压缩后 999 token，净省 1，远低于 256。
        return 1000 if len(candidate[0]["content"]) > 1000 else 999

    result, changed, meta = micro_compact_messages(
        messages, keep_recent=1, estimate_tokens=estimator)

    assert changed is False
    assert result == messages
    assert meta["rolled_back"] is True
    assert meta["estimate_source"] == "estimator"
    assert meta["net_saved_tokens"] == 1


def test_micro_compact_keeps_change_when_savings_meet_threshold():
    messages = [
        {"role": "tool", "tool_call_id": "c1", "name": "read_file",
         "content": "a" * 2000},
        {"role": "tool", "tool_call_id": "c2", "name": "read_file",
         "content": "b" * 400},
    ]

    def estimator(candidate):
        return 1000 if len(candidate[0]["content"]) > 1000 else 500

    result, changed, meta = micro_compact_messages(
        messages, keep_recent=1, estimate_tokens=estimator)

    assert changed is True
    assert meta["rolled_back"] is False
    assert meta["net_saved_tokens"] == 500
    assert result[0]["content"] != messages[0]["content"]


# ---------- 保留最近消息 ----------


def test_count_mode_retains_recent_messages_verbatim_in_order():
    messages = _assistant_history(10)

    compacted, summary = compact_messages(
        messages, max_messages=3, keep_recent=4, summary_chars=SUMMARY_CHARS)

    assert summary.startswith(SUMMARY_PREFIX)
    assert compacted[0] == {"role": "user", "content": summary}
    assert _tail_after_summary(compacted) == messages[-4:]


def test_token_budget_mode_retains_only_tail_within_budget():
    messages = _assistant_history(10)

    compacted, summary = compact_messages(
        messages, max_messages=3, keep_recent=4, summary_chars=SUMMARY_CHARS,
        keep_recent_tokens=20)

    assert summary.startswith(SUMMARY_PREFIX)
    assert _tail_after_summary(compacted) == messages[-1:]


def test_auto_compact_retains_recent_messages_and_records_kept_count():
    messages = [{"role": "user", "content": f"m{index} " + "x" * 20}
                for index in range(25)]

    def estimator(candidate):
        return 90 if len(candidate) > 15 else 30

    result, compacted, provenance = maybe_auto_compact_messages(
        messages, estimate_input_tokens=estimator,
        context_window_tokens=100, compact_ratio=0.8, summary_chars=SUMMARY_CHARS)

    assert compacted is True
    assert _tail_after_summary(result) == messages[-12:]
    assert provenance["kept_message_count"] == 12
    assert provenance["fold_passes"] == 1


def test_micro_compact_retains_latest_results_untouched():
    messages = [
        {"role": "tool", "tool_call_id": f"c{index}", "name": "bash",
         "content": "z" * 400}
        for index in range(5)
    ]

    compacted, changed, _ = micro_compact_messages(messages, keep_recent=2)

    assert changed is True
    assert compacted[-2:] == messages[-2:]
    assert compacted[:3][0]["content"].startswith(MICRO_COMPACT_CLEARED)
