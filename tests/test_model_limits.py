from __future__ import annotations

import json

from oi_core import model_limits


class _Response:
    def __init__(self, payload):
        self._payload = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self, _limit):
        return self._payload


def test_detects_context_window_from_openai_catalog(monkeypatch):
    model_limits._CACHE.clear()
    seen = {}

    def fake_urlopen(request, timeout):
        seen["url"] = request.full_url
        seen["auth"] = request.get_header("Authorization")
        seen["session"] = request.get_header("X-opencode-session")
        return _Response({"data": [{
            "id": "deepseek-v4.1-flash",
            "limit": {"context": 1_000_000, "output": 384_000},
        }]})

    monkeypatch.setattr(model_limits.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("LLM_BASE_URL", "https://opencode.ai/zen/go/v1")
    monkeypatch.setenv("LLM_MODEL", "deepseek-v4.1-flash")
    monkeypatch.setenv("LLM_API_KEY", "secret")
    monkeypatch.setenv("OI_CONTEXT_WINDOW_TOKENS", "auto")

    value = model_limits.resolve_context_window(default=262_144)
    assert value == 1_000_000
    assert seen == {
        "url": "https://opencode.ai/zen/go/v1/models",
        "auth": "Bearer secret",
        "session": "model-catalog",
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

    monkeypatch.setattr(model_limits.urllib.request, "urlopen", fail)
    assert model_limits.resolve_context_window(default=1) == 131_072


def test_custom_env_names_override(monkeypatch):
    model_limits._CACHE.clear()
    monkeypatch.delenv("OI_CONTEXT_WINDOW_TOKENS", raising=False)
    monkeypatch.setenv("CHAMPION_CONTEXT_WINDOW_TOKENS", "65536")
    assert model_limits.resolve_context_window(
        default=1, detect=False, env_names=("CHAMPION_CONTEXT_WINDOW_TOKENS",),
    ) == 65_536
