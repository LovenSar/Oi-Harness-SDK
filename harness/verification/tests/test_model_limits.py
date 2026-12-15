from __future__ import annotations

import json

from oi_core import model_limits


def test_detects_context_window_from_openai_catalog(monkeypatch):
    model_limits._CACHE.clear()
    seen = {}

    def fake_request_bytes(method, url, *, headers=None, timeout=30.0, max_bytes=None, **_kwargs):
        lowered = {k.lower(): v for k, v in (headers or {}).items()}
        seen["method"] = method
        seen["url"] = url
        seen["auth"] = lowered.get("authorization")
        seen["session"] = lowered.get("x-opencode-session")
        seen["timeout"] = timeout
        seen["max_bytes"] = max_bytes
        payload = json.dumps({"data": [{
            "id": "deepseek-v4.1-flash",
            "limit": {"context": 1_000_000, "output": 384_000},
        }]}).encode("utf-8")
        return 200, {"content-type": "application/json"}, payload

    monkeypatch.setattr(model_limits, "request_bytes", fake_request_bytes)
    monkeypatch.setenv("LLM_BASE_URL", "https://opencode.ai/zen/go/v1")
    monkeypatch.setenv("LLM_MODEL", "deepseek-v4.1-flash")
    monkeypatch.setenv("LLM_API_KEY", "secret")
    monkeypatch.setenv("OI_CONTEXT_WINDOW_TOKENS", "auto")

    value = model_limits.resolve_context_window(default=262_144)
    assert value == 1_000_000
    assert seen == {
        "method": "GET",
        "url": "https://opencode.ai/zen/go/v1/models",
        "auth": "Bearer secret",
        "session": "model-catalog",
        "timeout": 3.0,
        "max_bytes": 2_000_000,
    }
    # A second lookup is served from the process cache.
    assert model_limits.detect_context_window() == 1_000_000


def test_numeric_override_does_not_query_the_catalog(monkeypatch):
    model_limits._CACHE.clear()
    monkeypatch.setenv("OI_CONTEXT_WINDOW_TOKENS", "131072")
    monkeypatch.setenv("LLM_BASE_URL", "https://example.test/v1")
    monkeypatch.setenv("LLM_MODEL", "m")
    monkeypatch.setenv("LLM_API_KEY", "k")

    def fail(*_args, **_kwargs):
        raise AssertionError("catalog must not be queried")

    monkeypatch.setattr(model_limits, "request_bytes", fail)
    assert model_limits.resolve_context_window(default=1) == 131_072


def test_custom_env_names_override(monkeypatch):
    model_limits._CACHE.clear()
    monkeypatch.delenv("OI_CONTEXT_WINDOW_TOKENS", raising=False)
    monkeypatch.setenv("CHAMPION_CONTEXT_WINDOW_TOKENS", "65536")
    assert model_limits.resolve_context_window(
        default=1, detect=False, env_names=("CHAMPION_CONTEXT_WINDOW_TOKENS",),
    ) == 65_536
