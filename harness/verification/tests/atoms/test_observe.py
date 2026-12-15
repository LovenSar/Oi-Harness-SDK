"""Observe atom: how tool results and environment feedback become model-visible history.

Covers the ``_append`` history boundary, the frozen tool-output context rule
(ledger 3.17), probe/history count agreement, and deterministic efficiency
counters. Every test is offline, writes only to ``tmp_path`` when a spill is
needed, and never reads a real clock.
"""
from __future__ import annotations

import threading

import pytest

import oi_core.engine.runtime as runtime_module
from oi_core.contracts import ToolCall, ToolResult
from oi_core.engine.adapters import RuntimeHooks
from oi_core.engine.runtime import AgentRuntime
from oi_core.engine.tools import ToolExecutionMixin
from oi_core.observability.probes import message_shape
from oi_core.tools._core import ToolEffect, ToolSpec


class _ObserveHost(ToolExecutionMixin):
    """Minimal runtime host: only the fields the observe path actually reads."""

    def __init__(self, *, workspace: str = "", specs=None, history_lock=None) -> None:
        self.messages: list[dict] = []
        self.hooks = RuntimeHooks(history_lock=history_lock)
        self.workspace = workspace
        self.tool_specs = dict(specs) if specs else {}
        self._sequence = 0

    # Bound the runtime-body method onto this host without constructing a full AgentRuntime.
    _append = AgentRuntime._append


def _call(call_id: str = "c1", name: str = "probe") -> ToolCall:
    return ToolCall(call_id, name, {"q": "x"})


def _spec(name: str, effect: ToolEffect, limit: int) -> dict[str, ToolSpec]:
    return {name: ToolSpec(name, effect=effect, max_output_chars=limit)}


# ── 有效：历史追加边界 ──────────────────────────────────────────────────────


def test_append_preserves_order_and_content():
    """追加一批消息后，历史条数、顺序与内容与输入一致。"""
    host = _ObserveHost()
    items = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "second"},
    ]

    host._append(items)

    assert [m["role"] for m in host.messages] == ["user", "assistant"]
    assert [m["content"] for m in host.messages] == ["first", "second"]


def test_append_deepcopy_isolates_history_from_source():
    """深拷贝隔离：追加后改原列表或原嵌套对象，历史不得被带回改动。"""
    host = _ObserveHost()
    nested = {"meta": {"k": "v"}}
    items = [{"role": "user", "content": "keep", "nested": nested}]

    host._append(items)
    items[0]["content"] = "mutated"
    nested["meta"]["k"] = "changed"

    assert host.messages[0]["content"] == "keep"
    assert host.messages[0]["nested"]["meta"]["k"] == "v"


def test_append_empty_batch_is_noop():
    """空批次追加不抛异常，历史保持原样。"""
    host = _ObserveHost()
    host._append([{"role": "user", "content": "seed"}])

    host._append(())
    host._append([])

    assert len(host.messages) == 1


def test_append_non_mapping_entries_kept_by_copy():
    """按当前代码行为反推：非 Mapping 元素也被原样深拷贝入历史，不做类型拒绝。"""
    host = _ObserveHost()

    host._append([{"role": "user", "content": "ok"}, "plain", 42])

    assert len(host.messages) == 3
    assert host.messages[1] == "plain"
    assert host.messages[2] == 42


# ── 有效：工具输出进上下文（台账 3.17 冻结规则）───────────────────────────────


def test_bound_output_keeps_full_text_at_or_under_limit():
    """冻结规则：未超 max_output_chars 的结果全文保留，不触发落盘。"""
    limit = 20
    host = _ObserveHost(specs=_spec("t", ToolEffect.READ, limit))
    result = ToolResult("c1", "t", "x" * limit)

    bounded = host._bound_tool_output(_call(name="t"), result)

    # 恰好等于上限仍属「未超限」，同一对象原样返回。
    assert bounded is result
    assert bounded.output == "x" * limit
    assert bounded.artifact_uri == ""


def test_bound_output_spills_preview_with_path_under_limit(tmp_path):
    """冻结规则：超限落盘，上下文只给预览加完整路径，且输出总量不超上限。"""
    limit = 400
    host = _ObserveHost(specs=_spec("t", ToolEffect.READ, limit), workspace=str(tmp_path))
    body = "head-" + "y" * 860 + "-tail"
    result = ToolResult("c1", "t", body)

    bounded = host._bound_tool_output(_call(name="t"), result)

    assert bounded.status == "completed"
    assert bounded.artifact_uri
    assert "full output:" in bounded.output
    assert "use read_file on this path" in bounded.output
    # 预览不得把被截断的尾部标记再塞回上下文。
    assert "-tail" not in bounded.output
    assert len(bounded.output) <= limit


def test_spill_failure_degrades_to_failed_notice(monkeypatch):
    """冻结规则：落盘失败不回落全文，置 failed、空 uri，错误带冻结前缀串。"""
    import oi_core.engine.tools as tools_module

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(tools_module, "spill_output", boom)
    limit = 100
    host = _ObserveHost(specs=_spec("t", ToolEffect.READ, limit), workspace="C:/work")

    bounded = host._bound_tool_output(
        _call(name="t"), ToolResult("c1", "t", "z" * 300))

    assert bounded.status == "failed"
    assert bounded.artifact_uri == ""
    assert bounded.error.startswith("tool output could not be stored:")
    assert "[output truncated" in bounded.output
    assert len(bounded.output) <= limit


@pytest.mark.parametrize("effect,expected_unknown", [
    (ToolEffect.READ, False),
    (ToolEffect.WRITE, True),
    (ToolEffect.IRREVERSIBLE, True),
    (ToolEffect.UNKNOWN, True),
])
def test_spill_failure_flags_unknown_only_for_mutating_effects(
        monkeypatch, effect, expected_unknown):
    """冻结规则：落盘失败时仅 write/irreversible/unknown 置 side_effect_unknown，read 不置。"""
    import oi_core.engine.tools as tools_module

    def boom(*_args, **_kwargs):
        raise OSError("offline")

    monkeypatch.setattr(tools_module, "spill_output", boom)
    host = _ObserveHost(specs=_spec("t", effect, 100), workspace="C:/work")

    bounded = host._bound_tool_output(
        _call(name="t"), ToolResult("c1", "t", "z" * 300))

    assert bounded.side_effect_unknown is expected_unknown


def test_successful_spill_does_not_raise_side_effect_flag(tmp_path):
    """成功落盘路径不新置 unknown：read 保持 False，既有标记不被覆盖。"""
    host = _ObserveHost(
        specs=_spec("t", ToolEffect.READ, 40), workspace=str(tmp_path))
    result = ToolResult("c1", "t", "y" * 200)

    bounded = host._bound_tool_output(_call(name="t"), result)

    assert bounded.status == "completed"
    assert bounded.side_effect_unknown is False


# ── 有效：观察侧计数与历史一致 ──────────────────────────────────────────────


def test_probe_shape_matches_history_after_append():
    """换角度锁住「观察层看到的就是历史里的」：_append 后探针统计逐项等于消息集合。"""
    host = _ObserveHost()
    host._append([
        {"role": "system", "content": "S"},
        {"role": "user", "content": "abc"},
        {"role": "tool", "content": "x", "tool_call_id": "c1"},
        {"role": "assistant", "content": [{"text": "hi"}]},
    ])

    shape = message_shape(host.messages)

    assert shape["message_count"] == len(host.messages)
    assert shape["role_counts"] == {"assistant": 1, "system": 1, "tool": 1, "user": 1}
    assert shape["message_chars"] == 1 + 3 + 1 + 2
    assert shape["tool_result_count"] == 1


def test_probe_shape_stable_after_source_mutation():
    """追加完成后再改源对象，探针统计不得随之漂移。"""
    host = _ObserveHost()
    source = [{"role": "user", "content": "abc", "extra": {"n": 1}}]
    host._append(source)
    before = message_shape(host.messages)

    source[0]["content"] = "changed"
    source[0]["extra"]["n"] = 99

    assert message_shape(host.messages) == before


# ── 鲁棒：锁、并发与畸形历史 ────────────────────────────────────────────────


def test_append_uses_history_lock_when_present():
    """配置 history_lock 时追加走加锁路径，且仍正确写入历史。"""
    class _CountingLock:
        def __init__(self) -> None:
            self.acquired = 0

        def acquire(self) -> bool:
            self.acquired += 1
            return True

        def release(self) -> None:
            return None

        def __enter__(self):
            self.acquire()
            return self

        def __exit__(self, *_exc) -> None:
            self.release()

    lock = _CountingLock()
    host = _ObserveHost(history_lock=lock)

    host._append([{"role": "user", "content": "locked"}])

    assert lock.acquired == 1
    assert host.messages[0]["content"] == "locked"


def test_append_concurrent_batches_keep_count():
    """持锁并发追加不丢条：两批各 100 条，最终条数确定为 200。"""
    lock = threading.RLock()
    host = _ObserveHost(history_lock=lock)

    def fill(offset: int) -> None:
        host._append(
            [{"role": "user", "content": f"m{offset}-{i}"} for i in range(100)])

    threads = [threading.Thread(target=fill, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(host.messages) == 200
    assert all(isinstance(m, dict) for m in host.messages)


def test_bound_output_missing_spec_uses_default_limit():
    """按代码行为反推：工具不在注册表时回退默认上限 8000，无 workspace 走失败降级。"""
    host = _ObserveHost(specs={})

    bounded = host._bound_tool_output(
        _call(name="ghost"), ToolResult("c1", "ghost", "q" * 9000))

    assert bounded.status == "failed"
    assert bounded.artifact_uri == ""
    assert "no workspace" in bounded.error


def test_probe_shape_tolerates_malformed_history_entries():
    """历史混入非 Mapping 条目时探针不崩，只统计可识别的 Mapping。"""
    host = _ObserveHost()
    host._append([None, 42, {"role": "user", "content": "ok"}])

    shape = message_shape(host.messages)

    assert shape["message_count"] == 3
    assert shape["role_counts"] == {"user": 1}
    assert shape["message_chars"] == 2


# ── 高效：确定性计数，不读时钟 ───────────────────────────────────────────────


def test_append_makes_one_deepcopy_independent_of_payload_size(monkeypatch):
    """一次追加只 deepcopy 整批一次；无关字段拉长不增加拷贝调用次数。"""
    real_deepcopy = runtime_module.deepcopy
    calls: list[int] = []

    def counting(value):
        calls.append(len(value) if hasattr(value, "__len__") else 0)
        return real_deepcopy(value)

    monkeypatch.setattr(runtime_module, "deepcopy", counting)
    host = _ObserveHost()

    host._append([{"role": "user", "content": "a" * 10}])
    host._append([{"role": "user", "content": "b" * 1000, "note": "c" * 1000}])

    # 两批各一次 deepcopy；第二条的长字段不产生额外拷贝调用。
    assert len(calls) == 2
    assert calls == [1, 1]


def test_probe_chars_ignore_unrelated_metadata_fields():
    """字符计数只算可见 content：无关元数据字段再长也不计入 message_chars。"""
    short = [{"role": "user", "content": "abc"}]
    padded = [{"role": "user", "content": "abc", "meta": {"blob": "d" * 1000}}]

    assert message_shape(short)["message_chars"] == message_shape(padded)["message_chars"]
