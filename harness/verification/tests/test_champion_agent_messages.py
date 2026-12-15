from __future__ import annotations

import json

import pytest

from adapters.ctf import champion_agent as agent
from agent_runtime.orchestration import MailboxStore


@pytest.fixture(autouse=True)
def _reset_message_counter():
    with agent._AGENT_MESSAGES_LOCK:
        agent._AGENT_MESSAGES["sent"] = 0
    yield
    with agent._AGENT_MESSAGES_LOCK:
        agent._AGENT_MESSAGES["sent"] = 0


def configured(tmp_path, monkeypatch, ident="C1"):
    db = tmp_path / "mailbox.sqlite3"
    monkeypatch.setenv("CTF_MAILBOX_DB", str(db))
    monkeypatch.setenv("CTF_MAILBOX_ID", ident)
    monkeypatch.setenv("CTF_WORKER_ID", "worker-1")
    return db


def test_send_agent_message_delivers_to_a_peer(tmp_path, monkeypatch):
    db = configured(tmp_path, monkeypatch)

    result = agent.send_agent_message({
        "to": "C2", "text": "use the leaked key", "kind": "note"})

    assert result.startswith("Message delivered to C2")
    store = MailboxStore(db)
    try:
        page = store.poll("C2")
    finally:
        store.close()
    message = page["messages"][0]
    assert message["sender"] == "C1"
    assert message["kind"] == "note"
    assert message["payload"] == {
        "text": "use the leaked key", "to": "C2", "worker_id": "worker-1"}


def test_send_agent_message_aliases_the_commander_to_router(tmp_path, monkeypatch):
    db = configured(tmp_path, monkeypatch)

    result = agent.send_agent_message({"to": "commander", "text": "need a hint"})

    assert "router" in result
    store = MailboxStore(db)
    try:
        assert store.poll("router")["messages"][0]["payload"]["text"] == "need a hint"
    finally:
        store.close()


def test_send_agent_message_requires_a_configured_mailbox(monkeypatch):
    monkeypatch.delenv("CTF_MAILBOX_DB", raising=False)
    monkeypatch.delenv("CTF_MAILBOX_ID", raising=False)
    result = agent.send_agent_message({"to": "router", "text": "hi"})
    assert result.startswith("Error: no agent mailbox")


def test_send_agent_message_validates_inputs(tmp_path, monkeypatch):
    configured(tmp_path, monkeypatch)
    assert agent.send_agent_message({"text": "hi"}).startswith("Error:")
    assert agent.send_agent_message({"to": "C2"}).startswith("Error:")
    assert agent.send_agent_message({"to": "C1", "text": "hi"}).startswith(
        "Error: cannot send a message to the sender")
    assert agent.send_agent_message({
        "to": "C2", "text": "hi", "kind": "shout"}).startswith("Error: kind")
    assert agent.send_agent_message({
        "to": "C2", "text": "x" * 801}).startswith("Error: message text exceeds")


def test_send_agent_message_stops_at_the_run_limit(tmp_path, monkeypatch):
    configured(tmp_path, monkeypatch)
    monkeypatch.setattr(agent, "MAX_AGENT_MESSAGES", 1)

    assert agent.send_agent_message({"to": "C2", "text": "one"}).startswith(
        "Message delivered")
    assert agent.send_agent_message({"to": "C3", "text": "two"}).startswith(
        "Error: this run reached its send_message limit")


def test_a_peer_message_is_consumed_by_the_receiving_worker(tmp_path, monkeypatch):
    db = configured(tmp_path, monkeypatch, ident="C2")
    agent.send_agent_message({"to": "C1", "text": "token rotates every 60s"})

    from agent_runtime.domains.ctf_run_adapter import CTFRunAdapter

    class State:
        def __init__(self):
            self.observations = []

        def note_observation(self, text):
            self.observations.append(text)

    adapter = object.__new__(CTFRunAdapter)
    adapter._mailbox = (str(db), "C1")
    adapter.messages = []
    adapter.state = State()
    adapter.services = type("Services", (),
                            {"log": staticmethod(lambda _text: None)})()
    adapter._inject_directives()

    assert len(adapter.messages) == 1
    assert adapter.messages[0]["content"].startswith("[AGENT MESSAGE from C2]")
    assert "token rotates" in adapter.messages[0]["content"]
    assert adapter.state.observations == ["peer message 1: C2"]


def test_fleet_status_reports_workers_and_queue(tmp_path, monkeypatch):
    status_path = tmp_path / "router_status.json"
    status_path.write_text(json.dumps({
        "tick": 42, "phase": "tick_done", "active_leases": 1,
        "active_slots": 3, "active_workers": 5, "max_workers": 5,
        "scouts": 3, "counts": {"open": 1, "leased": 1, "solved": 16},
        "queue": ["SAMPLE-020"],
        "workers": [{"worker_id": "worker-3", "state": "scouting",
                     "mode": "scout", "challenge_code": "SAMPLE-020",
                     "intent_id": "scout:worker-3:SAMPLE-020"}],
        "metrics": {"solved": 16, "scouts_started": 3},
    }), encoding="utf-8")
    monkeypatch.setenv("CTF_ROUTER_STATUS", str(status_path))
    monkeypatch.delenv("CTF_ROUTER_DB", raising=False)

    text = agent.fleet_status()

    assert "tick=42" in text
    assert "scouts=3" in text
    assert "worker-3 scouting" in text
    assert "SAMPLE-020" in text


def test_fleet_status_is_advertised_to_the_chat_agent(monkeypatch):
    monkeypatch.setenv("CTFY_WORKER_MODE", "")
    task = {"challenge": {"id": "web-1", "name": "web-1", "category": "web",
                          "description": "desc", "tags": []},
            "questions": []}
    prompt = agent.build_system_prompt(task, {}, {})
    assert '"fleet_status"' in prompt
    assert "fleet_status:" in prompt


def test_worker_prompt_advertises_send_message(tmp_path, monkeypatch):
    monkeypatch.setenv("CTFY_WORKER_MODE", "1")
    task = {
        "challenge": {"id": "web-1", "name": "web-1", "category": "web",
                      "description": "desc", "tags": []},
        "questions": [{"id": "flag", "prompt": "flag"}],
    }
    prompt = agent.build_system_prompt(task, {}, {})
    assert '"send_message"' in prompt
    assert "posts a bounded note" in prompt
    assert "AGENT QUESTION" not in prompt  # peer headers stay out of the prompt
