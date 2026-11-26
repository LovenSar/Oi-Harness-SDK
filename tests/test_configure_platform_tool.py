"""The model may point the console at a competition; it never sees the token."""
from __future__ import annotations

import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import champion_agent  # noqa: E402
from agent_runtime.tools import TOOL_SPECS  # noqa: E402
from local_chat import LOCAL_CAPABILITIES  # noqa: E402


def test_the_tool_reuses_a_granted_capability():
    # A capability the policy does not grant would change the session runtime
    # specification and lock out every session recorded before it.
    spec = TOOL_SPECS["configure_platform"]
    assert spec.required == ("competition",)
    assert set(spec.capabilities) <= set(LOCAL_CAPABILITIES)


def test_worker_mode_refuses_the_configuration(monkeypatch):
    monkeypatch.setenv("CTFY_WORKER_MODE", "1")
    result = champion_agent.configure_platform(
        {"competition": "https://ctfy.io/competitions/c1"})
    assert result.startswith("Error:")
    assert "worker mode" in result


def test_the_commander_delegates_to_the_console(monkeypatch):
    seen = {}

    def fake_configure(text):
        seen["text"] = text
        return {"ok": True, "saved": ["CTFY_COMPETITION_ID"],
                "settings": {"CTFY_PLATFORM_URL": "https://ctfy.io",
                             "CTFY_COMPETITION_ID": "c1"},
                "probe": {"ok": True, "reason": "令牌可用"},
                "launched": {"ok": True, "pid": 5}}

    monkeypatch.setitem(
        sys.modules, "local_chat_platform",
        types.SimpleNamespace(configure_competition=fake_configure))
    monkeypatch.delenv("CTFY_WORKER_MODE", raising=False)
    result = champion_agent.configure_platform(
        {"competition": "https://ctfy.io/competitions/c1/team"})
    assert seen["text"] == "https://ctfy.io/competitions/c1/team"
    assert "competition=c1" in result
    assert "router=started" in result


def test_the_tool_reports_a_link_it_cannot_read(monkeypatch):
    def fake_configure(text):
        raise ValueError("看不出比赛 ID")

    monkeypatch.setitem(
        sys.modules, "local_chat_platform",
        types.SimpleNamespace(configure_competition=fake_configure))
    monkeypatch.delenv("CTFY_WORKER_MODE", raising=False)
    result = champion_agent.configure_platform({"competition": "https://ctfy.io"})
    assert result.startswith("Error:")
    assert "比赛 ID" in result


def test_the_tool_is_announced_to_the_commander_only():
    prompt = champion_agent.build_system_prompt(
        {"challenge": {"id": "C1"}}, {}, {})
    assert "configure_platform" in prompt
