from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from adapters.ctf.ctf_run_adapter import CTFRunAdapter
from adapters.ctf.ctf_tools import ToolBinding
from oi_core.orchestration import MailboxStore


class FakeState:
    def __init__(self):
        self.observations: list[str] = []

    def note_observation(self, text):
        self.observations.append(text)


class FakeHost:
    def __init__(self):
        self.logs: list[str] = []

    def log(self, text):
        self.logs.append(text)


def make_adapter(db_path: Path, mailbox_id: str = "C1") -> CTFRunAdapter:
    adapter = object.__new__(CTFRunAdapter)
    fake_host = FakeHost()
    adapter._mailbox = (str(db_path), mailbox_id)
    adapter.messages = []
    adapter.state = FakeState()
    adapter.services = SimpleNamespace(log=fake_host.log)
    adapter.logs = fake_host.logs
    return adapter


def test_a_continue_reason_is_injected_once_per_directive(tmp_path):
    db = tmp_path / "mailbox.sqlite3"
    store = MailboxStore(db)
    try:
        store.post("C1", sender="router", kind="directive", payload={
            "action": "continue", "reason": "pivot to the upload parser"})
    finally:
        store.close()

    adapter = make_adapter(db)
    adapter._inject_directives()

    assert len(adapter.messages) == 1
    content = adapter.messages[0]["content"]
    assert content.startswith("[ROUTER DIRECTIVE]")
    assert "pivot to the upload parser" in content
    assert "conflicts with platform state" in content
    assert adapter.state.observations == [
        "router directive 1: continue"]

    adapter._inject_directives()
    assert len(adapter.messages) == 1


def test_an_extend_without_a_reason_still_asks_for_more_work(tmp_path):
    db = tmp_path / "mailbox.sqlite3"
    store = MailboxStore(db)
    try:
        store.post("C1", sender="router", kind="directive",
                   payload={"action": "extend"})
    finally:
        store.close()

    adapter = make_adapter(db)
    adapter._inject_directives()

    assert len(adapter.messages) == 1
    assert "More budget was granted" in adapter.messages[0]["content"]


def test_a_continue_without_a_reason_is_not_injected(tmp_path):
    db = tmp_path / "mailbox.sqlite3"
    store = MailboxStore(db)
    try:
        store.post("C1", sender="router", kind="directive",
                   payload={"action": "continue"})
    finally:
        store.close()

    adapter = make_adapter(db)
    adapter._inject_directives()

    assert adapter.messages == []


def test_mailboxes_are_scoped_to_the_challenge(tmp_path):
    db = tmp_path / "mailbox.sqlite3"
    store = MailboxStore(db)
    try:
        store.post("C2", sender="router", kind="directive",
                   payload={"action": "continue", "reason": "other challenge"})
    finally:
        store.close()

    adapter = make_adapter(db, "C1")
    adapter._inject_directives()

    assert adapter.messages == []


def test_an_unreadable_mailbox_is_logged_and_skipped(tmp_path):
    broken = tmp_path / "broken"
    broken.mkdir()  # a directory cannot be opened as a SQLite database
    adapter = make_adapter(broken)

    adapter._inject_directives()

    assert adapter.messages == []
    assert adapter.logs
    assert "router mailbox unavailable" in adapter.logs[0]


def test_a_peer_note_is_injected_as_an_agent_message(tmp_path):
    db = tmp_path / "mailbox.sqlite3"
    store = MailboxStore(db)
    try:
        store.post("C1", sender="C2", kind="note", payload={
            "text": "the staging host leaks its env through /debug",
            "to": "C1"})
    finally:
        store.close()

    adapter = make_adapter(db)
    adapter._inject_directives()

    assert len(adapter.messages) == 1
    content = adapter.messages[0]["content"]
    assert content.startswith("[AGENT MESSAGE from C2]")
    assert "leaks its env" in content
    assert "send_message" in content
    assert adapter.state.observations == ["peer message 1: C2"]


def test_a_peer_question_uses_the_question_header(tmp_path):
    db = tmp_path / "mailbox.sqlite3"
    store = MailboxStore(db)
    try:
        store.post("C1", sender="C3", kind="question", payload={
            "text": "did your target also rotate the token?", "to": "C1"})
    finally:
        store.close()

    adapter = make_adapter(db)
    adapter._inject_directives()

    assert adapter.messages[0]["content"].startswith(
        "[AGENT QUESTION from C3]")


def test_dispatch_routes_fleet_status_to_the_agent_handler():
    adapter = object.__new__(CTFRunAdapter)
    adapter.registry = {
        "fleet_status": ToolBinding(
            spec=None,
            run=lambda _ctx, _call, *, cancel_event=None, deadline=None:
                "tick=1 workers=5")}
    result = adapter.registry["fleet_status"].run(
        None, {"tool": "fleet_status"})
    assert result == "tick=1 workers=5"


def test_dispatch_routes_send_message_to_the_agent_handler():
    adapter = object.__new__(CTFRunAdapter)
    calls = []

    def send_agent_message(call):
        calls.append(call)
        return "Message delivered to router (seq 1)."

    adapter.registry = {
        "send_message": ToolBinding(
            spec=None,
            run=lambda _ctx, call, *, cancel_event=None, deadline=None:
                send_agent_message(call))}
    result = adapter.registry["send_message"].run(
        None, {"tool": "send_message", "to": "router",
               "text": "need a hint"})
    assert result.startswith("Message delivered")
    assert calls == [{"tool": "send_message", "to": "router",
                      "text": "need a hint"}]


def test_a_progress_update_reaches_the_router_mailbox(tmp_path, monkeypatch):
    db = tmp_path / "mailbox.sqlite3"
    adapter = make_adapter(db)
    adapter.turns_used = 3
    adapter.tool_calls_made = 7
    adapter._last_update_at = 0.0
    adapter._update_interval = 45.0
    monkeypatch.setenv("CTF_WORKER_ID", "worker-2")

    adapter._post_update("trying /admin\nwith a forged token", "completed")

    store = MailboxStore(db)
    try:
        page = store.poll("router")
    finally:
        store.close()
    assert len(page["messages"]) == 1
    message = page["messages"][0]
    assert message["kind"] == "worker_update"
    assert message["sender"] == "C1"
    assert message["payload"] == {
        "challenge_code": "C1", "worker_id": "worker-2", "turn": 3,
        "tool_calls": 7, "status": "completed",
        "text": "turn=3 tools=7 status=completed reply",
    }


def test_progress_updates_are_throttled(tmp_path):
    db = tmp_path / "mailbox.sqlite3"
    adapter = make_adapter(db)
    adapter.turns_used = 1
    adapter.tool_calls_made = 1
    adapter._last_update_at = 0.0
    adapter._update_interval = 45.0

    adapter._post_update("first", "completed")
    adapter._post_update("second", "completed")

    store = MailboxStore(db)
    try:
        page = store.poll("router")
    finally:
        store.close()
    assert [m["payload"]["text"] for m in page["messages"]] == [
        "turn=1 tools=1 status=completed reply"]


def test_mailbox_interrupt_checker_ignores_notes_and_detects_interrupt(tmp_path):
    db = tmp_path / "mailbox.sqlite3"
    store = MailboxStore(db)
    try:
        store.post("C1", sender="router", kind="directive",
                   payload={"action": "continue", "reason": "keep going"})
        store.post("C1", sender="C2", kind="note",
                   payload={"text": "just a peer note", "to": "C1"})
    finally:
        store.close()

    adapter = make_adapter(db, "C1")
    assert adapter._mailbox_interrupt_checker() is False

    store = MailboxStore(db)
    try:
        store.post("C1", sender="router", kind="command",
                   payload={"text": "stop worker"})
    finally:
        store.close()
    assert adapter._mailbox_interrupt_checker() is True

    # 只读轮询：检查打断不得消费待投递消息。
    store = MailboxStore(db)
    try:
        page = store.poll("C1", unconsumed=True)
    finally:
        store.close()
    assert len(page["messages"]) == 3


def test_mailbox_interrupt_checker_is_false_without_mailbox():
    adapter = object.__new__(CTFRunAdapter)
    adapter._mailbox = None
    assert adapter._mailbox_interrupt_checker() is False


def test_mailbox_config_reads_both_variables(monkeypatch):
    monkeypatch.setenv("CTF_MAILBOX_DB", "/tmp/mailbox.sqlite3")
    monkeypatch.setenv("CTF_MAILBOX_ID", "C1")
    assert CTFRunAdapter._mailbox_config() == ("/tmp/mailbox.sqlite3", "C1")
    monkeypatch.delenv("CTF_MAILBOX_ID")
    assert CTFRunAdapter._mailbox_config() is None
