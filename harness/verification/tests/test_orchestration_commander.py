from __future__ import annotations

import json

import pytest

from oi_core.orchestration import (
    Commander, CommanderConfig, CommanderError, parse_advice,
)
from oi_core.orchestration import commander as commander_module

ACTIONS = {"hold": "keep going", "escalate": "raise priority"}


def test_parse_advice_is_domain_neutral_and_drops_nested_payloads():
    text = "```json\n" + json.dumps({
        "thought": "one target is stuck",
        "decisions": [
            {"action": "escalate", "target": "T1", "reason": "stalled",
             "extra": {"nested": "dropped"}},
            {"action": "delete", "target": "T2"},
            {"action": "hold", "target": "T1"},
            {"action": "hold"},
        ],
    }) + "\n```"
    advice = parse_advice(text, allowed_actions=ACTIONS)
    assert advice.thought == "one target is stuck"
    assert advice.decisions == (
        {"action": "escalate", "target": "T1", "reason": "stalled"},)


def test_parse_advice_accepts_a_custom_identifier_field():
    advice = parse_advice(
        '{"decisions": [{"action": "hold", "case_id": "C-9"}]}',
        allowed_actions=ACTIONS, id_field="case_id")
    assert advice.decisions == ({"action": "hold", "case_id": "C-9"},)


def test_config_reads_the_requested_prefix_before_shared_llm_settings(monkeypatch):
    for name in ("WORKER_BASE_URL", "WORKER_API_KEY", "WORKER_MODEL",
                 "WORKER_REASONING_EFFORT",
                 "LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL",
                 "LLM_REASONING_EFFORT",
                 "OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL"):
        monkeypatch.delenv(name, raising=False)
    assert CommanderConfig.from_env(prefix="WORKER") is None
    monkeypatch.setenv("LLM_BASE_URL", "https://shared.example/v1")
    monkeypatch.setenv("LLM_API_KEY", "shared-key")
    monkeypatch.setenv("LLM_MODEL", "shared-model")
    monkeypatch.setenv("LLM_REASONING_EFFORT", "max")
    fallback = CommanderConfig.from_env(prefix="WORKER")
    assert fallback is not None
    assert fallback.model == "shared-model"
    assert fallback.reasoning_effort == "max"
    monkeypatch.setenv("WORKER_BASE_URL", "https://worker.example/v1")
    monkeypatch.setenv("WORKER_API_KEY", "worker-key")
    monkeypatch.setenv("WORKER_MODEL", "worker-model")
    monkeypatch.setenv("WORKER_REASONING_EFFORT", "high")
    own = CommanderConfig.from_env(prefix="WORKER")
    assert own is not None
    assert own.model == "worker-model"
    assert own.api_key == "worker-key"
    assert own.reasoning_effort == "high"


def test_config_preserves_a_large_output_budget_and_clamps_invalid_values(monkeypatch):
    for name in (
        "WORKER_BASE_URL", "WORKER_API_KEY", "WORKER_MODEL",
        "WORKER_MAX_TOKENS", "LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL",
        "LLM_MAX_TOKENS", "OPENAI_MAX_TOKENS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_BASE_URL", "https://shared.example/v1")
    monkeypatch.setenv("LLM_API_KEY", "shared-key")
    monkeypatch.setenv("LLM_MODEL", "shared-model")
    monkeypatch.setenv("LLM_MAX_TOKENS", "128000")

    configured = CommanderConfig.from_env(prefix="WORKER")

    assert configured is not None
    assert configured.max_tokens == 128000

    monkeypatch.setenv("LLM_MAX_TOKENS", "not-an-integer")
    invalid = CommanderConfig.from_env(prefix="WORKER")
    assert invalid is not None
    assert invalid.max_tokens == commander_module.DEFAULT_MAX_TOKENS

    monkeypatch.setenv("LLM_MAX_TOKENS", "999999999")
    oversized = CommanderConfig.from_env(prefix="WORKER")
    assert oversized is not None
    assert oversized.max_tokens == commander_module.MAX_MAX_TOKENS


def test_system_prompt_lists_the_actions_and_target_field():
    commander = Commander(
        CommanderConfig(base_url="https://example/v1", api_key="k",
                        model="m"),
        actions=ACTIONS, role="You coordinate jobs.", id_field="case_id")
    prompt = commander.system_prompt()
    assert "You coordinate jobs." in prompt
    assert "- escalate：raise priority" in prompt
    assert "case_id" in prompt


def test_advise_posts_to_chat_completions_and_parses_the_reply(monkeypatch):
    calls: list[dict] = []

    def fake_request(url, token, method, body, timeout, headers=None):
        calls.append({"url": url, "token": token, "body": body,
                      "timeout": timeout, "headers": dict(headers or {})})
        return {
            "choices": [{"message": {
                "content": json.dumps({
                    "thought": "ok",
                    "decisions": [{"action": "hold", "target": "T1",
                                   "reason": "fine"}],
                }),
                "reasoning_content": "the target is still moving",
            }}],
            "usage": {"total_tokens": 33},
        }

    monkeypatch.setattr(commander_module, "request_json_any", fake_request)
    commander = Commander(
        CommanderConfig(base_url="https://gateway.example/v1", api_key="key",
                        model="model", timeout=12, max_tokens=256,
                        reasoning_effort="max"),
        actions=ACTIONS, role="role")
    advice = commander.advise({"jobs": [{"id": "T1"}]})

    assert advice.decisions[0]["target"] == "T1"
    assert advice.reasoning == "the target is still moving"
    assert advice.content.startswith('{"thought"')
    assert advice.model == "model"
    assert advice.duration_seconds is not None
    assert advice.usage == {"total_tokens": 33}
    assert calls[0]["url"] == "https://gateway.example/v1/chat/completions"
    assert calls[0]["token"] == "key"
    assert calls[0]["body"]["model"] == "model"
    assert calls[0]["body"]["reasoning_effort"] == "max"
    assert calls[0]["timeout"] == 12
    assert calls[0]["body"]["messages"][0]["role"] == "system"


def test_advise_wraps_transport_failures(monkeypatch):
    def broken(*_args, **_kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(commander_module, "request_json_any", broken)
    commander = Commander(
        CommanderConfig(base_url="https://example/v1", api_key="k",
                        model="m"),
        actions=ACTIONS, role="role")
    with pytest.raises(CommanderError):
        commander.advise({})
