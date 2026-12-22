"""C1：关键值跨多轮压缩存活、普通行可裁、摘要不超上限。

守护行为：
- 领域策略 ``extract`` 抽到的关键值优先占住摘要空间，跨 3~5 轮压缩后仍能从
  新一轮摘要里再次 extract 出来；
- 非保留的普通旧行在预算紧张时可以被裁剪（摘要不靠无限扩张保信息）；
- 摘要总长不超过 ``summary_chars``；reminder 行要么整行保留，要么整行丢弃，
  不允许被末尾硬切片切到一半。
"""
from __future__ import annotations

import re

from hypothesis import given, settings, strategies as st

from oi_core.context import SUMMARY_PREFIX, compact_messages

KV_RE = re.compile(r"KV-[a-f0-9]{6}")
REMINDER = "RECORD: keep retained values in notes."


class _LocalPolicy:
    """本地保留策略：识别 ``KV-xxxxxx`` 形态的关键值，渲染成独立保留行。"""

    def extract(self, messages):
        found: list[str] = []
        for message in messages:
            text = str(message.get("content") or "")
            for value in KV_RE.findall(text):
                if value not in found:
                    found.append(value)
        return found

    def render(self, values):
        return "retained: " + ", ".join(values) if values else ""

    def reminder(self):
        return REMINDER


def _transcript(value_message: str, noise_count: int, noise_prefix: str) -> list[dict]:
    messages = [
        {"role": "system", "content": "system constraints"},
        {"role": "user", "content": "task transcript"},
        {"role": "user", "content": value_message},
    ]
    messages.extend(
        {"role": "assistant" if index % 2 else "user",
         "content": f"{noise_prefix}-{index} " + "x" * 120}
        for index in range(noise_count))
    return messages


def _extract_from_summary(summary: str) -> list[str]:
    return _LocalPolicy().extract([{"role": "user", "content": summary}])


def _assert_summary_budget_and_reminder(summary: str, summary_chars: int) -> None:
    # 总长契约：摘要不允许超上限。
    assert len(summary) <= summary_chars, f"summary over budget: {len(summary)}"
    # reminder 要么整行在，要么整行不在；不允许出现半截提醒行。
    if REMINDER in summary:
        assert summary.count(REMINDER) == 1
    else:
        for cut in range(len(REMINDER) // 2, len(REMINDER)):
            assert REMINDER[:cut] not in summary, "reminder was sliced in half"


def test_deterministic_multipass_keeps_values_and_crops_noise():
    """旧缺陷复现：塞满的旧摘要不得把新折叠进来的关键值挤出；普通噪声可裁。"""
    policy = _LocalPolicy()
    values = ["KV-aaa111", "KV-bbb222", "KV-ccc333"]
    noise = [f"NOISE-{index}" for index in range(24)]
    value_message = "found " + ", ".join(values)
    messages = _transcript(value_message, len(noise), "NOISE")

    current = messages
    summary_chars = 900
    for pass_index in range(3):
        current, summary = compact_messages(
            current, max_messages=5, keep_recent=3,
            summary_chars=summary_chars, retained=policy)
        surviving = _extract_from_summary(summary)
        for value in values:
            assert value in surviving, f"{value} dropped on pass {pass_index}"
        _assert_summary_budget_and_reminder(summary, summary_chars)
        # 摘要里只保留摘要消息，不重复堆叠旧前缀。
        assert summary.count(SUMMARY_PREFIX) == 1

    # 普通噪声行被裁剪：早期噪声不必全部进摘要（证明不是靠扩张正文保信息）。
    noise_in_summary = sum(token in summary for token in noise)
    assert noise_in_summary < len(noise), "ordinary noise lines were not cropped"


def test_full_previous_summary_does_not_push_out_new_retained_value():
    """旧摘要塞满正文时，新折叠进来的关键值仍必须留在保留行里。"""
    policy = _LocalPolicy()
    old_summary = SUMMARY_PREFIX + "\n" + "- user: " + "y" * 4000
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "task"},
        {"role": "user", "content": old_summary},
        {"role": "user", "content": "result KV-a1b2c3"},
        {"role": "assistant", "content": "still exploring"},
        {"role": "user", "content": "recent request"},
        {"role": "assistant", "content": "recent answer"},
    ]

    _, summary = compact_messages(
        messages, max_messages=3, keep_recent=2,
        summary_chars=1000, retained=policy)

    assert "KV-a1b2c3" in _extract_from_summary(summary)
    _assert_summary_budget_and_reminder(summary, 1000)


def test_tiny_summary_budget_keeps_complete_retained_values():
    """summary_chars≤200 时按预算渲染保留值，不靠末尾切片把值切掉或丢空。"""
    from adapters.ctf.verifier import FlagRetainedValuePolicy

    policy = FlagRetainedValuePolicy()
    short = ["flag{" + "a" * 18 + "}", "flag{" + "b" * 18 + "}"]
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "task"},
        {"role": "user", "content": "found " + " ".join(short)},
        {"role": "assistant", "content": "working"},
        {"role": "user", "content": "recent request"},
        {"role": "assistant", "content": "recent answer"},
    ]
    _, summary = compact_messages(
        messages, max_messages=3, keep_recent=2,
        summary_chars=200, retained=policy)
    assert len(summary) <= 200
    for value in short:
        assert value in summary

    long_flags = [
        f"flag{{{letter * 100}{index}}}"
        for index, letter in enumerate("abcd")
    ]
    long_messages = list(messages)
    long_messages[2] = {"role": "user", "content": "found " + " ".join(long_flags)}
    _, long_summary = compact_messages(
        long_messages, max_messages=3, keep_recent=2,
        summary_chars=200, retained=policy)
    assert len(long_summary) <= 200
    retained_lines = [
        line for line in long_summary.splitlines()
        if line.startswith("Flag candidates observed:")
    ]
    assert len(retained_lines) == 1
    assert retained_lines[0].endswith("…") or retained_lines[0].endswith("more)")


def test_legacy_policy_without_budget_renderer_keeps_visible_prefix():
    """只实现旧 render 的领域策略也有整预算兜底，不会把保留行整段丢空。"""
    class _LongPolicy(_LocalPolicy):
        def extract(self, messages):
            return ["KV-" + "z" * 400] if messages else []

        def render(self, values):
            return "retained: " + ", ".join(values) if values else ""

    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "task KV-" + "z" * 400},
        {"role": "assistant", "content": "working"},
        {"role": "user", "content": "recent request"},
        {"role": "assistant", "content": "recent answer"},
    ]
    _, summary = compact_messages(
        messages, max_messages=3, keep_recent=2,
        summary_chars=200, retained=_LongPolicy())
    assert len(summary) <= 200
    retained_lines = [line for line in summary.splitlines()
                      if line.startswith("retained: KV-")]
    assert len(retained_lines) == 1
    assert retained_lines[0].endswith("…")


@st.composite
def _compact_case(draw):
    passes = draw(st.integers(3, 5))
    value_count = draw(st.integers(2, 5))
    values = [
        f"KV-{draw(st.text(alphabet='abcdef0123456789', min_size=6, max_size=6))}"
        for _ in range(value_count)
    ]
    # 去重：抽取出来的关键值不允许互相撞车。
    values = list(dict.fromkeys(values))
    noise_count = draw(st.integers(20, 40))
    summary_chars = draw(st.integers(600, 1200))
    weights = draw(st.one_of(
        st.none(),
        st.dictionaries(st.sampled_from(values), st.integers(1, 40)),
    ))
    messages = _transcript("found " + ", ".join(values), noise_count, "NOISE")
    return passes, values, messages, summary_chars, weights


@given(case=_compact_case())
@settings(max_examples=20, suppress_health_check=())
def test_values_survive_repeated_compaction(case):
    passes, values, messages, summary_chars, weights = case
    policy = _LocalPolicy()
    current = messages

    for pass_index in range(passes):
        current, summary = compact_messages(
            current, max_messages=5, keep_recent=3,
            summary_chars=summary_chars, weights=weights, retained=policy)
        surviving = _extract_from_summary(summary)
        for value in values:
            assert value in surviving, f"{value} dropped on pass {pass_index}"
        _assert_summary_budget_and_reminder(summary, summary_chars)
        assert summary.count(SUMMARY_PREFIX) == 1
