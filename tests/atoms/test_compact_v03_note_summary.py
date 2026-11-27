"""V-03：没有 system/developer 消息时，摘要不再静默丢弃。

守护行为：无承载消息时优先在队首插入 developer 消息；列表含非对象条目
无法安全插入时发 ``note_summary_skipped`` 事件并带回原因。原有 system
路径行为保持不变。
"""
from __future__ import annotations

from oi_core.capabilities import DomainCapabilities
from oi_core.engine.context_prep import ContextPrepMixin


def _obj(events: list | None = None) -> ContextPrepMixin:
    runtime = object.__new__(ContextPrepMixin)
    runtime.workspace = ""
    runtime._capabilities = DomainCapabilities(
        note_summary=lambda _ws: "durable note",
        world_state=lambda _ws: "world state",
    )
    if events is not None:
        def _emit(kind: str, **payload):
            events.append({"kind": kind, **payload})
        runtime._emit = _emit  # type: ignore[attr-defined]
    return runtime


def test_inserts_developer_message_when_no_system_or_developer():
    runtime = _obj()
    original = [{"role": "user", "content": "user"}]
    result = ContextPrepMixin._inject_note_summary(runtime, original)
    assert result != original
    assert result[0]["role"] == "developer"
    assert "[PERSISTED NOTES]" in result[0]["content"]
    assert result[1] == original[0]


def test_system_path_appends_into_system_message():
    runtime = _obj()
    original = [{"role": "system", "content": "system"}]
    result = ContextPrepMixin._inject_note_summary(runtime, original)
    assert len(result) == 1
    assert result[0]["role"] == "system"
    assert "[PERSISTED NOTES]" in result[0]["content"]
    assert not any(item.get("role") == "developer" for item in result)


def test_skips_with_event_when_entries_are_not_objects():
    events: list[dict] = []
    runtime = _obj(events)
    original = ["not-a-dict"]
    result = ContextPrepMixin._inject_note_summary(runtime, original)
    assert result == original
    assert len(events) == 1
    assert events[0]["reason"]
