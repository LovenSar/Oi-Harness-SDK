"""Transport atoms: estimator contract, deepcopy cost, catalog detection cache."""
from __future__ import annotations

import time

import pytest

import oi_core.engine.adapters as adapters
from oi_core import model_limits
from oi_core.contracts import ProtocolError


class _Model:
    def __init__(self, result=1):
        self.result = result
        self.calls = 0

    def estimate_request_tokens(self, messages, output_tokens):
        self.calls += 1
        return self.result


def test_estimator_deepcopies_exactly_once_per_call(monkeypatch):
    counter = {"n": 0}
    original = adapters._tracked_deepcopy

    def counting(value):
        counter["n"] += 1
        return original(value)

    monkeypatch.setattr(adapters, "_tracked_deepcopy", counting)
    model = _Model(7)

    assert adapters._estimate_request_tokens(model, [{"role": "user", "content": "x"}], 0) == 7
    assert counter["n"] == 1
    assert model.calls == 1


@pytest.mark.parametrize("bad", ["1", -1, 1.5, True])
def test_estimator_rejects_bad_return(bad):
    with pytest.raises(ProtocolError):
        adapters._estimate_request_tokens(_Model(bad), [], 0)


def test_estimator_without_method_raises_protocol_error():
    with pytest.raises(ProtocolError):
        adapters._estimate_request_tokens(object(), [], 0)


class _Response:
    def __init__(self, payload: bytes):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, limit):
        return self.payload


def _catalog(payload: bytes, counter: dict):
    def fake_urlopen(request, timeout):
        counter["n"] += 1
        return _Response(payload)

    return fake_urlopen


def test_detect_context_window_reads_catalog_and_caches(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://example.test")
    monkeypatch.setenv("LLM_MODEL", "m1")
    monkeypatch.setenv("LLM_API_KEY", "k")
    model_limits._CACHE.clear()
    counter = {"n": 0}
    monkeypatch.setattr(model_limits.urllib.request, "urlopen",
                        _catalog(b'{"data":[{"id":"m1","limit":{"context":123456}}]}', counter))

    assert model_limits.detect_context_window() == 123456
    assert model_limits.detect_context_window() == 123456
    assert counter["n"] == 1
    model_limits._CACHE.clear()


def test_detect_context_window_returns_none_without_key(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://example.test")
    monkeypatch.setenv("LLM_MODEL", "m1")
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert model_limits.detect_context_window() is None


def test_detect_context_window_survives_bad_payload(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://example.test")
    monkeypatch.setenv("LLM_MODEL", "m1")
    monkeypatch.setenv("LLM_API_KEY", "k")
    model_limits._CACHE.clear()
    monkeypatch.setattr(model_limits.urllib.request, "urlopen",
                        _catalog(b"not json", {"n": 0}))
    assert model_limits.detect_context_window() is None
    model_limits._CACHE.clear()


def test_estimator_cost_scales_with_history():
    model = _Model(1)
    messages = [{"role": "user", "content": "a" * 2000} for _ in range(200)]

    started = time.perf_counter()
    for _ in range(50):
        adapters._estimate_request_tokens(model, messages, 0)
    elapsed = time.perf_counter() - started

    assert elapsed < 3.0
