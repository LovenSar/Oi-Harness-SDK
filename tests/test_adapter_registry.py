"""Entry-point discovery: loading, duplicate detection, and validation."""
from __future__ import annotations

import importlib.metadata

import pytest

from oi_core.adapter_registry import (
    ADAPTER_ENTRY_POINT_GROUP,
    AdapterDiscoveryError,
    AdapterLoadError,
    discover_adapters,
    load_adapter,
    validate_discovered,
)


class _FakeEntryPoint:
    def __init__(self, name, loader):
        self.name = name
        self._loader = loader

    def load(self):
        return self._loader()


class _GoodAdapter:
    session_id = "session"
    task_id = "task"
    request_id = "request"

    def task_budget(self):
        return {"max_request_attempts": 1}

    def task_deadline(self):
        return None

    def build_runtime(self, *, cancel_event=None, resume_plan=None):
        return None

    def handle_result(self, result):
        return None

    def handle_skip(self):
        return None


def _install(monkeypatch, entries):
    calls = []

    def fake_entry_points(**kwargs):
        calls.append(kwargs)
        return list(entries)

    monkeypatch.setattr(importlib.metadata, "entry_points", fake_entry_points)
    return calls


def test_empty_registry(monkeypatch):
    calls = _install(monkeypatch, [])
    assert discover_adapters() == {}
    assert calls == [{"group": ADAPTER_ENTRY_POINT_GROUP}]


def test_single_adapter(monkeypatch):
    adapter = _GoodAdapter()
    _install(monkeypatch, [_FakeEntryPoint("echo", lambda: adapter)])

    assert discover_adapters() == {"echo": adapter}
    assert load_adapter("echo") is adapter


def test_duplicate_names_raise_before_loading(monkeypatch):
    loaded = []
    entries = [
        _FakeEntryPoint("dup", lambda: loaded.append(1) or object()),
        _FakeEntryPoint("dup", lambda: loaded.append(2) or object()),
    ]
    _install(monkeypatch, entries)

    with pytest.raises(AdapterDiscoveryError, match="duplicate adapter entry point"):
        discover_adapters()
    assert loaded == []


def test_load_failure_is_collected(monkeypatch):
    def explode():
        raise RuntimeError("boom")

    adapter = _GoodAdapter()
    _install(monkeypatch, [
        _FakeEntryPoint("broken", explode),
        _FakeEntryPoint("ok", lambda: adapter),
    ])

    discovered = discover_adapters()
    assert discovered["ok"] is adapter
    error = discovered["broken"]
    assert isinstance(error, AdapterLoadError)
    assert error.name == "broken"
    assert isinstance(error.cause, RuntimeError)
    assert "boom" in str(error)


def test_load_adapter_missing_name(monkeypatch):
    _install(monkeypatch, [])
    with pytest.raises(AdapterDiscoveryError, match="no adapter entry point"):
        load_adapter("absent")


def test_load_adapter_wraps_failure(monkeypatch):
    def explode():
        raise ValueError("bad factory")

    _install(monkeypatch, [_FakeEntryPoint("broken", explode)])
    with pytest.raises(AdapterLoadError) as info:
        load_adapter("broken")
    assert isinstance(info.value.__cause__, ValueError)


def test_validate_discovered_reports_structural_problems(monkeypatch):
    def explode():
        raise RuntimeError("x")

    _install(monkeypatch, [
        _FakeEntryPoint("good", lambda: _GoodAdapter()),
        _FakeEntryPoint("bad", lambda: object()),
        _FakeEntryPoint("broken", explode),
    ])

    problems = validate_discovered()
    assert problems["good"] == []
    assert any("missing method: task_budget" in item for item in problems["bad"])
    assert "broken" not in problems
