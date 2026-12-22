"""融合压缩改造原子测试：token 尾部预算、工具白名单、净省回滚、auto 熔断、默认行为等价。

五条独立验收点各对应一个用例函数，另附边界用例。所有用例确定性：不 sleep、不联网、
不读绝对路径、不依赖当前时间或随机数。
"""
from __future__ import annotations

import threading

import pytest

from oi_core.context import (
    MICRO_COMPACT_CLEARED,
    MICRO_COMPACT_MIN_SAVED_TOKENS,
    _core,
    compact_messages,
    compact_messages_to_fit,
    maybe_auto_compact_messages,
    micro_compact_messages,
)
from oi_core.engine.runtime import AgentRuntime

from fake_kit import FakeModel, FakeTool, MemoryJournal, assistant


# ---------- 语料构造 ----------


def _history_messages(rest_count: int = 10, content_len: int = 60) -> list[dict]:
    """系统提示 + 初始请求 + 等长历史消息；历史条目字符数一致，便于按 token 预算核算。"""
    messages = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "initial task"},
    ]
    for index in range(rest_count):
        messages.append({"role": "user", "content": "x" * content_len, "note": index})
    return messages


def _tail_after_summary(compacted: list[dict]) -> list[dict]:
    """摘要消息之后原样保留的尾部消息。"""
    summary_index = next(
        (index for index, item in enumerate(compacted)
         if isinstance(item, dict)
         and str(item.get("content") or "").startswith("[COMPACTED CONTEXT]")),
        -1)
    return compacted[summary_index + 1:]


def _tool_corpus() -> list[dict]:
    """openai 形态工具结果：read_file/read_files 可压缩，bash 可压缩，write_file 不可压缩。"""
    return [
        {"role": "tool", "tool_call_id": "c1", "name": "read_file",
         "content": "r" * 301},
        {"role": "tool", "tool_call_id": "c2", "name": "bash",
         "content": "b" * 301},
        {"role": "tool", "tool_call_id": "c3", "name": "write_file",
         "content": "w" * 301},
        {"role": "tool", "tool_call_id": "c4", "name": "read_files",
         "content": "f" * 301},
    ]


# ---------- 验收点 1：keep_recent_tokens 按 token 预算保留尾部 ----------


def test_keep_recent_tokens_keeps_tail_by_token_budget():
    messages = _history_messages(10)

    legacy, _ = compact_messages(messages, max_messages=5, keep_recent=3,
                                 summary_chars=300)
    legacy_tail = _tail_after_summary(legacy)
    # None 走旧的按条数路径：保留最近 3 条原文。
    assert len(legacy_tail) == 3
    assert legacy_tail == messages[-3:]

    small, _ = compact_messages(messages, max_messages=5, keep_recent=3,
                                summary_chars=300, keep_recent_tokens=20)
    small_tail = _tail_after_summary(small)
    assert len(small_tail) == 1
    assert small_tail == messages[-1:]

    medium, _ = compact_messages(messages, max_messages=5, keep_recent=3,
                                  summary_chars=300, keep_recent_tokens=40)
    medium_tail = _tail_after_summary(medium)
    assert len(medium_tail) == 2
    assert medium_tail == messages[-2:]

    # 预算越小，尾部保留的原文越少。
    assert len(small_tail) < len(medium_tail) < len(legacy_tail)
    # 被折叠的早期历史不再以原文形式出现在结果里。
    assert all(item not in small for item in messages[2:-1])


def _latest_tool_batch(*output_chars):
    ids = [f"tail-{index}" for index in range(len(output_chars))]
    return [
        {"role": "assistant", "content": "", "tool_calls": [{"id": cid} for cid in ids]},
        *[{"role": "tool", "tool_call_id": cid, "content": "x" * chars}
          for cid, chars in zip(ids, output_chars)],
    ]


def test_tail_token_budget_preserves_latest_complete_tool_batch():
    batch = _latest_tool_batch(800)
    messages = _history_messages(4) + batch

    compacted, _ = compact_messages(messages, max_messages=0, keep_recent_tokens=64)

    assert _tail_after_summary(compacted) == batch


@pytest.mark.parametrize("window,kept", [(400, True), (182, False)])
def test_overflow_fallback_only_folds_latest_tool_batch_if_needed(window, kept):
    batch = _latest_tool_batch(380, 380)
    messages = _history_messages(12, 300) + [{"role": "user", "content": "p" * 1600}] + batch

    def fits(candidate, output_tokens):
        return sum(len(item.get("content") or "") // 4 + 6 for item in candidate) + output_tokens <= window

    compacted, changed, _ = compact_messages_to_fit(messages, fits, summary_chars=128)

    assert changed is True
    assert fits(compacted, 1)
    assert [item for item in compacted if item in batch] == (batch if kept else [])


def test_tail_token_budget_calls_estimator_once_on_rest():
    """估算器只对 rest 整体估一次，不逐条调用；scale 用整体折算比。"""
    messages = _history_messages(10)
    calls: list[int] = []

    def estimator(candidate):
        calls.append(len(candidate))
        return 120  # total_tokens；scale = 120 / 600 = 0.2

    result, _ = compact_messages(
        messages, max_messages=5, keep_recent=3, summary_chars=300,
        keep_recent_tokens=30, estimate_tokens=estimator)

    assert calls == [10]
    assert _tail_after_summary(result) == messages[-2:]


def test_tail_token_budget_degrades_to_char_proxy_on_bad_estimator():
    """估算器抛异常或返回非法值时退回 0.25 字符代理口径，且不向上抛异常。"""
    messages = _history_messages(10)
    base_kwargs = dict(max_messages=5, keep_recent=3, summary_chars=300,
                       keep_recent_tokens=20)

    baseline, _ = compact_messages(messages, **base_kwargs, estimate_tokens=None)

    def exploding(_candidate):
        raise RuntimeError("estimator exploded")

    degraded, _ = compact_messages(messages, **base_kwargs,
                                   estimate_tokens=exploding)
    assert degraded == baseline

    def negative(_candidate):
        return -5

    illegal, _ = compact_messages(messages, **base_kwargs,
                                  estimate_tokens=negative)
    assert illegal == baseline

    # 健康估算器走另一套折算比（scale 0.2，留 2 条），证明退化确实落到
    # 0.25 字符代理（留 1 条），而不是恒等复制语料。
    healthy, _ = compact_messages(
        messages, max_messages=5, keep_recent=3, summary_chars=300,
        keep_recent_tokens=30, estimate_tokens=lambda _candidate: 120)
    assert _tail_after_summary(healthy) != _tail_after_summary(baseline)


def test_auto_compact_token_mode_records_provenance_and_single_pass():
    """token 模式 keep 链退化为单趟；provenance 带预算与尾部保留条数。"""
    messages = [{"role": "user", "content": f"m{i} " + "x" * 20}
                for i in range(25)]

    def estimator(candidate):
        return 90 if len(candidate) > 15 else 30

    result, compacted, provenance = maybe_auto_compact_messages(
        messages, estimate_input_tokens=estimator,
        context_window_tokens=100, compact_ratio=0.8, keep_recent_tokens=20)

    assert compacted is True
    assert provenance is not None
    assert provenance["keep_recent_tokens"] == 20
    # 固定语料折叠后摘要之后原样保留 5 条（result 共 7 条：前缀 1 + 摘要 1 + 尾部 5）。
    assert provenance["kept_message_count"] == 5
    assert provenance["fold_passes"] == 1
    assert len(result) < len(messages)


# ---------- 验收点 2：tool_allowlist 只清白名单内工具 ----------


def test_tool_allowlist_clears_only_whitelisted_gate_tools():
    messages = _tool_corpus()

    result, changed, meta = micro_compact_messages(
        messages, keep_recent=1, tool_allowlist=["read_file", "read_files"])

    assert changed is True
    # 白名单 ∩ 可压缩门槛：旧结果被清空。
    assert MICRO_COMPACT_CLEARED in result[0]["content"]
    assert result[0]["content"] != messages[0]["content"]
    # 在门槛内但不在白名单：原样保留。
    assert result[1]["content"] == messages[1]["content"]
    # 在白名单内但过不了 MICRO 门槛：不产生清空。
    assert result[2]["content"] == messages[2]["content"]
    # 白名单内的最近结果作为尾部保留。
    assert result[3]["content"] == messages[3]["content"]
    assert meta["tool_allowlist"] == ("read_file", "read_files")


def test_tool_allowlist_none_is_equivalent_to_omitted():
    messages = _tool_corpus()
    explicit, changed_explicit, meta_explicit = micro_compact_messages(
        messages, keep_recent=1, tool_allowlist=None)
    omitted, changed_omitted, meta_omitted = micro_compact_messages(
        messages, keep_recent=1)

    assert explicit == omitted
    assert changed_explicit == changed_omitted
    assert meta_explicit == meta_omitted


def test_allowlist_with_only_non_gate_tool_clears_nothing():
    messages = _tool_corpus()
    result, changed, _ = micro_compact_messages(
        messages, keep_recent=1, tool_allowlist=["write_file"])

    assert changed is False
    assert [item["content"] for item in result] == [
        item["content"] for item in messages]


def test_unnamed_tool_result_excluded_by_allowlist():
    """name 为 None 的旧结果在白名单模式下视为不命中，原样保留。"""
    messages = [
        {"role": "tool", "tool_call_id": "n1", "content": "n" * 301},
        {"role": "tool", "tool_call_id": "c1", "name": "read_file",
         "content": "r" * 301},
        {"role": "tool", "tool_call_id": "c2", "name": "read_file",
         "content": "s" * 301},
    ]

    result, changed, _ = micro_compact_messages(
        messages, keep_recent=1, tool_allowlist=["read_file"])

    assert changed is True
    assert result[0]["content"] == messages[0]["content"]
    assert MICRO_COMPACT_CLEARED in result[1]["content"]
    assert result[2]["content"] == messages[2]["content"]


def test_openai_tool_result_recovers_name_from_assistant_call():
    """openai_chat 不写 tool 消息 name 时按 tool_call_id 回查，避免误清非白名单工具。"""
    messages = [
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "w1", "type": "function",
                         "function": {"name": "write_file", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "w1", "content": "w" * 400},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "r1", "type": "function",
                         "function": {"name": "read_file", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "r1", "content": "r" * 400},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "r2", "type": "function",
                         "function": {"name": "read_file", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "r2", "content": "s" * 400},
    ]

    result, changed, _ = micro_compact_messages(messages, keep_recent=1)
    assert changed is True
    assert result[1]["content"] == "w" * 400
    assert MICRO_COMPACT_CLEARED in result[3]["content"]
    assert result[5]["content"] == "s" * 400

    filtered, changed_filtered, _ = micro_compact_messages(
        messages, keep_recent=1, tool_allowlist=["read_file"])
    assert changed_filtered is True
    assert filtered[1]["content"] == "w" * 400
    assert MICRO_COMPACT_CLEARED in filtered[3]["content"]
    assert filtered[5]["content"] == "s" * 400


def test_embedded_result_respects_tool_allowlist():
    messages = [
        {"role": "user",
         "content": ("[tool_result call_id=e1 name=read_file status=ok]\n"
                     + "e" * 301 + "\n\n"
                     + "[tool_result call_id=e2 name=bash status=ok]\n"
                     + "g" * 301)},
        {"role": "tool", "tool_call_id": "e3", "name": "read_file",
         "content": "h" * 301},
    ]

    result, changed, _ = micro_compact_messages(
        messages, keep_recent=1, tool_allowlist=["read_file"])

    assert changed is True
    assert MICRO_COMPACT_CLEARED in result[0]["content"]
    # bash 结果不在白名单，正文原样保留。
    assert "g" * 301 in result[0]["content"]
    assert result[1]["content"] == messages[1]["content"]


# ---------- 验收点 3：最小净省不足时整批回滚 ----------


def test_rolls_back_when_estimator_saved_below_threshold():
    messages = [
        {"role": "tool", "tool_call_id": "c1", "name": "read_file",
         "content": "a" * 2000},
        {"role": "tool", "tool_call_id": "c2", "name": "read_file",
         "content": "b" * 400},
    ]

    def estimator(candidate):
        # 压缩前 1000，压缩后 990，净省 10 < 256。
        return 1000 if len(candidate[0]["content"]) > 1000 else 990

    result, changed, meta = micro_compact_messages(
        messages, keep_recent=1, estimate_tokens=estimator)

    assert changed is False
    assert result == messages
    assert meta["rolled_back"] is True
    assert meta["estimate_source"] == "estimator"
    assert meta["net_saved_tokens"] == 10
    assert meta["threshold_tokens"] == MICRO_COMPACT_MIN_SAVED_TOKENS


def test_equal_threshold_saving_does_not_roll_back():
    messages = [
        {"role": "tool", "tool_call_id": "c1", "name": "read_file",
         "content": "a" * 2000},
        {"role": "tool", "tool_call_id": "c2", "name": "read_file",
         "content": "b" * 400},
    ]

    def estimator(candidate):
        # 净省 256，正好等于阈值：契约是严格小于才回滚。
        return 1000 if len(candidate[0]["content"]) > 1000 else 744

    result, changed, meta = micro_compact_messages(
        messages, keep_recent=1, estimate_tokens=estimator)

    assert changed is True
    assert meta["rolled_back"] is False
    assert meta["net_saved_tokens"] == MICRO_COMPACT_MIN_SAVED_TOKENS


# ---------- 验收点 5：不传新参数时与旧行为一致 ----------


def test_default_keywords_match_legacy_compact_messages():
    messages = _history_messages(10)

    legacy, legacy_summary = compact_messages(
        messages, max_messages=5, keep_recent=3, summary_chars=300)
    current, current_summary = compact_messages(
        messages, max_messages=5, keep_recent=3, summary_chars=300,
        keep_recent_tokens=None, estimate_tokens=None)

    # 逐条比对消息与摘要文本，不是只看长度。
    assert current == legacy
    assert current_summary == legacy_summary


def test_default_keywords_match_legacy_micro_compact_messages():
    messages = [
        {"role": "tool", "tool_call_id": "c1", "name": "read_file",
         "content": "a" * 2000},
        {"role": "tool", "tool_call_id": "c2", "name": "read_file",
         "content": "b" * 400},
    ]

    legacy, legacy_changed, legacy_meta = micro_compact_messages(
        messages, keep_recent=1)
    current, current_changed, current_meta = micro_compact_messages(
        messages, keep_recent=1, estimate_tokens=None,
        min_saved_tokens=MICRO_COMPACT_MIN_SAVED_TOKENS, tool_allowlist=None)

    assert current == legacy
    assert current_changed == legacy_changed
    assert current_meta == legacy_meta


# ---------- 验收点 4：连续失败达上限后跳过 auto 并发出可观测事件 ----------


def _noop_fit(messages, _predicate, **_kwargs):
    return list(messages), False, None


def _failing_auto(calls: list[int]):
    def _auto(_messages, **_kwargs):
        calls.append(1)
        raise RuntimeError("auto compact exploded")
    return _auto


def _build_runtime(*, auto_compact, limit: int = 2, cancel_event=None):
    journal = MemoryJournal()
    runtime = AgentRuntime(
        model=FakeModel([assistant()]),
        tools=FakeTool(),
        messages=[{"role": "user", "content": "task"}],
        journal=journal,
        context_window_tokens=100,
        auto_compact_max_consecutive_failures=limit,
        auto_compact=auto_compact,
        compact_to_fit=_noop_fit,
        cancel_event=cancel_event,
    )
    return runtime, journal


def test_auto_compact_circuit_opens_after_consecutive_failures():
    calls: list[int] = []
    runtime, journal = _build_runtime(auto_compact=_failing_auto(calls), limit=2)
    task = [{"role": "user", "content": "task"}]

    # 前两趟：auto 逐次失败，streak 递增。
    runtime._fit_context_window(task, False)
    runtime._fit_context_window(task, False)
    assert len(calls) == 2

    # 第三趟：熔断打开，不再尝试调用 auto。
    runtime._fit_context_window(task, False)
    assert len(calls) == 2

    failed = [e for e in journal.events if e.kind == "auto_compact_failed"]
    assert [e.payload["streak"] for e in failed] == [1, 2]
    assert all(e.payload["limit"] == 2 for e in failed)
    assert all(e.payload["error_kind"] == "RuntimeError" for e in failed)

    opened = [e for e in journal.events if e.kind == "auto_compact_circuit_open"]
    assert len(opened) == 1
    assert opened[0].payload["failures"] == 2
    assert opened[0].payload["limit"] == 2

    skipped = [e for e in journal.events if e.kind == "auto_compact_skipped"]
    assert len(skipped) == 1
    assert skipped[0].payload["reason"] == "circuit_open"
    assert skipped[0].payload["failures"] == 2
    assert skipped[0].payload["limit"] == 2

    # 熔断期间计数不自增。
    assert runtime._auto_compact_failure_streak == 2


def test_cancel_state_exception_propagates_without_counting_failure():
    cancel_event = threading.Event()
    cancel_event.set()
    calls: list[int] = []
    runtime, journal = _build_runtime(
        auto_compact=_failing_auto(calls), limit=2, cancel_event=cancel_event)

    # 取消态异常必须原样抛出，不计失败、不发失败事件。
    with pytest.raises(RuntimeError):
        runtime._fit_context_window([{"role": "user", "content": "task"}], False)

    assert calls == [1]
    assert not [e for e in journal.events if e.kind == "auto_compact_failed"]
    assert runtime._auto_compact_failure_streak == 0
    # 取消态异常不计失败，累计总数同样不动。
    assert runtime._auto_compact_failure_total == 0


# ---------- Runtime 接线：新旋钮透传到默认回调（纯函数覆盖不到） ----------


def _wiring_history(count: int = 30, chars: int = 4000) -> list[dict]:
    return [{"role": "user", "content": f"m{i} " + "x" * chars}
            for i in range(count)]


def _build_wiring_runtime(**kwargs):
    journal = MemoryJournal()
    runtime = AgentRuntime(
        model=FakeModel([assistant()]),
        tools=FakeTool(),
        messages=_wiring_history(),
        journal=journal,
        context_window_tokens=100,
        micro_compact_min_chars=1,
        **kwargs,
    )
    auto_kwargs_seen: list[dict] = []
    micro_kwargs_seen: list[dict] = []
    original_auto = runtime._auto_compact
    original_micro = runtime._micro_compact

    def recording_auto(messages, **kwargs):
        auto_kwargs_seen.append(kwargs)
        return original_auto(messages, **kwargs)

    def recording_micro(messages, **kwargs):
        micro_kwargs_seen.append(kwargs)
        return original_micro(messages, **kwargs)

    runtime._auto_compact = recording_auto
    runtime._micro_compact = recording_micro
    return runtime, journal, auto_kwargs_seen, micro_kwargs_seen


def test_runtime_wires_token_budget_and_micro_knobs_to_default_callbacks():
    runtime, _, auto_seen, micro_seen = _build_wiring_runtime(
        compact_keep_recent_tokens=5000,
        compact_keep_min_tokens=10000,
        micro_compact_tool_allowlist=["read_file"],
        micro_compact_min_saved_tokens=300,
    )
    runtime.run()

    assert len(auto_seen) == 1
    auto_kwargs = auto_seen[0]
    # max 合并：低于下限的尾部预算被抬到下限（max(5000, 10000)=10000）。
    assert auto_kwargs["keep_recent_tokens"] == 10000

    assert len(micro_seen) == 1
    micro_kwargs = micro_seen[0]
    assert micro_kwargs["tool_allowlist"] == ("read_file",)
    assert micro_kwargs["min_saved_tokens"] == 300


def test_runtime_without_new_keeps_legacy_callback_kwargs():
    runtime, _, auto_seen, micro_seen = _build_wiring_runtime()
    runtime.run()

    assert len(auto_seen) == 1
    # 未配置尾部 token 预算：auto 调用不带 keep_recent_tokens 键。
    assert "keep_recent_tokens" not in auto_seen[0]

    assert len(micro_seen) == 1
    # 未配置白名单：micro 调用不带 tool_allowlist 键。
    assert "tool_allowlist" not in micro_seen[0]
    # min_saved_tokens 是默认 micro 始终透传的键，缺省取模块常量，行为不变。
    assert micro_seen[0]["min_saved_tokens"] == MICRO_COMPACT_MIN_SAVED_TOKENS


# ---------- 盲区补测：单趟证明、参数校验、签名守护、熔断优先级、成功复位 ----------


def _construct_runtime(**overrides):
    """构造最小可用 Runtime；参数非法时在校验阶段即抛异常，不触发模型调用。"""
    journal = MemoryJournal()
    return AgentRuntime(
        model=FakeModel([assistant()]),
        tools=FakeTool(),
        messages=[{"role": "user", "content": "task"}],
        journal=journal,
        context_window_tokens=100,
        **overrides,
    )


def test_token_mode_single_pass_vs_count_mode_gradient_chain(monkeypatch):
    """token 模式 keep 链退化为单元素：压完仍超触发线也只调一趟 compact_messages；
    同一语料在按条数模式（keep_recent_tokens=None）下梯度链会重复折叠多趟。
    既有断言只看 fold_passes，区分不了单趟与错误保留梯度链；这里用调用计数区分。
    """
    messages = [{"role": "user", "content": f"m{i} " + "x" * 20}
                for i in range(25)]
    original_compact = _core.compact_messages

    def _run(keep_recent_tokens):
        calls: list[int] = []

        def spy(candidate, *args, **kwargs):
            calls.append(len(candidate))
            return original_compact(candidate, *args, **kwargs)

        monkeypatch.setattr(_core, "compact_messages", spy)
        _, compacted, provenance = maybe_auto_compact_messages(
            messages,
            estimate_input_tokens=lambda _candidate: 200,
            context_window_tokens=100,
            compact_ratio=0.8,
            summary_chars=300,
            keep_recent_tokens=keep_recent_tokens,
        )
        return calls, compacted, provenance

    token_calls, token_compacted, token_provenance = _run(20)
    count_calls, count_compacted, count_provenance = _run(None)

    # 触发阈值 int(100*0.8)=80；估算器固定返回 200，折叠后复评仍高于触发线。
    assert token_provenance["trigger_threshold_tokens"] == 80
    assert token_provenance["trigger_tokens"] == 200

    # 实测调用次数：token 模式 1 次；条数模式梯度链 3 次（命中趟数上限）。
    assert token_compacted is True
    assert len(token_calls) == 1
    assert token_provenance["fold_passes"] == 1

    assert count_compacted is True
    assert len(count_calls) > 1
    assert len(count_calls) == count_provenance["fold_passes"]
    assert count_provenance["hit_pass_limit"] is True


def test_runtime_rejects_invalid_keep_recent_tokens():
    # bool 不算 int；0 与负数低于正整数下限。
    with pytest.raises(ValueError):
        _construct_runtime(compact_keep_recent_tokens=True)
    with pytest.raises(ValueError):
        _construct_runtime(compact_keep_recent_tokens=0)
    with pytest.raises(ValueError):
        _construct_runtime(compact_keep_recent_tokens=-3)
    # 合法边界：None（退回按条数路径）与正整数 1。
    _construct_runtime(compact_keep_recent_tokens=None)
    _construct_runtime(compact_keep_recent_tokens=1)


def test_runtime_rejects_invalid_keep_min_tokens():
    with pytest.raises(ValueError):
        _construct_runtime(compact_keep_min_tokens=0)
    with pytest.raises(ValueError):
        _construct_runtime(compact_keep_min_tokens=False)
    with pytest.raises(ValueError):
        _construct_runtime(compact_keep_min_tokens=-1)
    # 合法边界：1。
    _construct_runtime(compact_keep_min_tokens=1)


def test_runtime_rejects_invalid_tool_allowlist():
    # str 本身是 Sequence，必须先显式排除，不能只判 Sequence 成员。
    with pytest.raises(TypeError):
        _construct_runtime(micro_compact_tool_allowlist="read_file")
    # 含非 str 元素的序列抛 TypeError。
    with pytest.raises(TypeError):
        _construct_runtime(micro_compact_tool_allowlist=["read_file", 1])
    with pytest.raises(TypeError):
        _construct_runtime(micro_compact_tool_allowlist=(3, 4))
    # 合法边界：None 与字符串序列。
    _construct_runtime(micro_compact_tool_allowlist=None)
    _construct_runtime(micro_compact_tool_allowlist=["read_file"])


def test_runtime_rejects_invalid_min_saved_tokens():
    with pytest.raises(ValueError):
        _construct_runtime(micro_compact_min_saved_tokens=-1)
    with pytest.raises(ValueError):
        _construct_runtime(micro_compact_min_saved_tokens=True)
    # 合法边界：0（净省门槛允许为 0）与默认 256。
    _construct_runtime(micro_compact_min_saved_tokens=0)
    _construct_runtime(micro_compact_min_saved_tokens=256)


def test_runtime_rejects_invalid_max_consecutive_failures():
    # 上限取 0 会让熔断第一轮就永久打开，必须拒绝；bool 不算 int。
    with pytest.raises(ValueError):
        _construct_runtime(auto_compact_max_consecutive_failures=0)
    with pytest.raises(ValueError):
        _construct_runtime(auto_compact_max_consecutive_failures=False)
    with pytest.raises(ValueError):
        _construct_runtime(auto_compact_max_consecutive_failures=-2)
    # 合法边界：1。
    _construct_runtime(auto_compact_max_consecutive_failures=1)


def test_custom_callbacks_keep_legacy_keyword_signature():
    """注入的自定义 micro/auto 回调保持旧签名：新旋钮只透传给内置实现。"""
    micro_seen: list[dict] = []
    auto_seen: list[dict] = []

    def legacy_micro(messages, keep_recent=4, **kwargs):
        micro_seen.append(kwargs)
        return list(messages), False, {}

    def legacy_auto(messages, **kwargs):
        auto_seen.append(kwargs)
        return list(messages), False, None

    # 即便给 micro 配了白名单与净省门槛，自定义 micro 也不应收到对应新键。
    micro_journal = MemoryJournal()
    micro_runtime = AgentRuntime(
        model=FakeModel([assistant()]),
        tools=FakeTool(),
        messages=_wiring_history(30, 4000),
        journal=micro_journal,
        context_window_tokens=100,
        micro_compact_min_chars=1,
        micro_compact=legacy_micro,
        micro_compact_tool_allowlist=["read_file"],
        micro_compact_min_saved_tokens=300,
    )
    micro_runtime.run()

    assert len(micro_seen) == 1
    micro_kwargs = micro_seen[0]
    assert "tool_allowlist" not in micro_kwargs
    assert "min_saved_tokens" not in micro_kwargs
    assert "estimate_tokens" not in micro_kwargs

    # 未配置 compact_keep_recent_tokens 时，自定义 auto 不收 keep_recent_tokens。
    auto_journal = MemoryJournal()
    auto_runtime = AgentRuntime(
        model=FakeModel([assistant()]),
        tools=FakeTool(),
        messages=_wiring_history(30, 4000),
        journal=auto_journal,
        context_window_tokens=100,
        auto_compact=legacy_auto,
    )
    auto_runtime.run()

    assert len(auto_seen) == 1
    assert "keep_recent_tokens" not in auto_seen[0]


def test_circuit_open_outranks_rapid_refill_guard():
    """熔断与 rapid-refill 护栏同时成立时，熔断在前：只发 circuit_open 跳过事件，
    不发 suppressed，auto 回调根本不被调用。"""
    attempts: list[int] = []

    def auto(_messages, **_kwargs):
        attempts.append(1)
        raise RuntimeError("should not be reached")

    runtime, journal = _build_runtime(auto_compact=auto, limit=2)
    # 连续失败 streak 顶到上限，同时置上一轮刚压缩过的护栏标志。
    runtime._auto_compact_failure_streak = 2
    runtime._auto_compacted_last_turn = True

    runtime._fit_context_window([{"role": "user", "content": "task"}], False)

    assert attempts == []
    skipped = [e for e in journal.events if e.kind == "auto_compact_skipped"]
    suppressed = [e for e in journal.events if e.kind == "auto_compact_suppressed"]
    assert len(skipped) == 1
    assert skipped[0].payload["reason"] == "circuit_open"
    assert suppressed == []
    # 熔断期间累计总数持平不增。
    assert skipped[0].payload["total_failures"] == runtime._auto_compact_failure_total


def test_success_resets_streak_and_auto_recovers_after_guard():
    """成功一趟 streak 归零；成功当轮置 rapid-refill 标志，下一趟被护栏抑制且不计
    失败；再下一趟 auto 重新被尝试，streak 从 0 起算。"""
    mode = {"state": "fail"}
    attempts: list[int] = []

    def auto(messages, **_kwargs):
        attempts.append(1)
        if mode["state"] == "fail":
            raise RuntimeError("auto compact exploded")
        return list(messages), True, {"fold_passes": 1}

    runtime, journal = _build_runtime(auto_compact=auto, limit=3)
    task = [{"role": "user", "content": "task"}]

    # 段一：一次失败，streak=1、total=1。
    runtime._fit_context_window(task, False)
    assert runtime._auto_compact_failure_streak == 1
    assert runtime._auto_compact_failure_total == 1

    # 段二：成功当轮 streak 归零，并置 rapid-refill 标志。
    mode["state"] = "ok"
    runtime._fit_context_window(task, False)
    assert runtime._auto_compact_failure_streak == 0
    assert runtime._auto_compacted_last_turn is True

    # 段三：下一趟被护栏抑制，auto 不被调用、不计失败，total 不增。
    runtime._fit_context_window(task, False)
    suppressed = [e for e in journal.events if e.kind == "auto_compact_suppressed"]
    assert len(suppressed) == 1
    assert runtime._auto_compact_failure_streak == 0
    assert runtime._auto_compact_failure_total == 1
    assert runtime._auto_compacted_last_turn is False

    # 段四：再下一趟 auto 重新被尝试，streak 从 0 起算，total 跨轮累计到 2。
    mode["state"] = "fail"
    runtime._fit_context_window(task, False)
    assert len(attempts) == 3
    assert runtime._auto_compact_failure_streak == 1
    assert runtime._auto_compact_failure_total == 2


def test_total_failures_accumulates_then_flat_during_circuit():
    """失败跨轮累计递增；熔断打开后跳过轮的 total_failures 与熔断事件持平，不自增。"""
    attempts: list[int] = []

    def failing_auto(_messages, **_kwargs):
        attempts.append(1)
        raise RuntimeError("boom")

    runtime, journal = _build_runtime(auto_compact=failing_auto, limit=2)
    task = [{"role": "user", "content": "task"}]

    # 两趟失败达限，第三趟起熔断跳过。
    runtime._fit_context_window(task, False)
    runtime._fit_context_window(task, False)
    runtime._fit_context_window(task, False)

    failed = [e.payload for e in journal.events if e.kind == "auto_compact_failed"]
    opened = [e.payload for e in journal.events
              if e.kind == "auto_compact_circuit_open"]
    skipped = [e.payload for e in journal.events if e.kind == "auto_compact_skipped"]

    assert [p["total_failures"] for p in failed] == [1, 2]
    assert len(opened) == 1
    assert opened[0]["total_failures"] == 2
    assert len(skipped) == 1
    # 熔断跳过轮总数持平在 2，不随跳过轮次增长。
    assert skipped[0]["total_failures"] == 2
    assert runtime._auto_compact_failure_total == 2


def test_new_runtime_resets_failure_streak_and_total():
    """total 只在本实例内累计；新建 Runtime（新 run）把 streak 与 total 都复位为 0，
    不继承旧实例的失败计数。"""
    first_calls: list[int] = []
    first, _ = _build_runtime(auto_compact=_failing_auto(first_calls), limit=3)
    task = [{"role": "user", "content": "task"}]

    first._fit_context_window(task, False)
    assert first._auto_compact_failure_streak == 1
    assert first._auto_compact_failure_total == 1

    # 同参数新建实例：连续失败计数与累计总数都从 0 起算。
    second, _ = _build_runtime(auto_compact=_failing_auto([]), limit=3)
    assert second._auto_compact_failure_streak == 0
    assert second._auto_compact_failure_total == 0
