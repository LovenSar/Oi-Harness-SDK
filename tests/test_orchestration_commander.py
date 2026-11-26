from __future__ import annotations

import json

import pytest

from agent_runtime.orchestration import (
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
                 "LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL",
                 "OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL"):
        monkeypatch.delenv(name, raising=False)
    assert CommanderConfig.from_env(prefix="WORKER") is None
    monkeypatch.setenv("LLM_BASE_URL", "https://shared.example/v1")
    monkeypatch.setenv("LLM_API_KEY", "shared-key")
    monkeypatch.setenv("LLM_MODEL", "shared-model")
    fallback = CommanderConfig.from_env(prefix="WORKER")
    assert fallback is not None
    assert fallback.model == "shared-model"
    monkeypatch.setenv("WORKER_BASE_URL", "https://worker.example/v1")
    monkeypatch.setenv("WORKER_API_KEY", "worker-key")
    monkeypatch.setenv("WORKER_MODEL", "worker-model")
    own = CommanderConfig.from_env(prefix="WORKER")
    assert own is not None
    assert own.model == "worker-model"
    assert own.api_key == "worker-key"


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
                        model="model", timeout=12, max_tokens=256),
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
