"""An operator instruction outranks the commander and reaches it at once."""
from __future__ import annotations

import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

from agent_runtime.domains.ctf_router.board import RouterBoard
from agent_runtime.domains.ctf_router.contracts import RouterDecision
from agent_runtime.domains.ctf_router.scheduler import Scheduler
from agent_runtime.domains.ctf_router.supervisor import RouterSupervisor
from agent_runtime.domains.ctf_router.verifier import FlagVerifier
from agent_runtime.domains.ctf_router.worker import FakeWorker
from agent_runtime.orchestration import Advice
from agent_runtime.orchestration.mailbox import MailboxStore, send_message

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "harness" / "tools"))


class FakeClock:
    def __init__(self, now: float = 1000.0):
        self.now = float(now)

    def __call__(self) -> float:
        return self.now


class FakePlatform:
    """In-memory platform; nothing leaves the process."""

    def list_challenges(self):
        return []

    def challenge_metadata(self, challenge_code: str):
        return {}

    def start(self, challenge_code: str):
        return {}

    def close(self, challenge_code: str):
        return {}

    def submit(self, challenge_code: str, flag: str, question_id: str = ""):
        return {}


class FakeCommander:
    """Records every brief the commander was asked about."""

    def __init__(self):
        self.briefs: list[dict] = []
        self.config = types.SimpleNamespace(model="fake-model")

    def advise(self, brief):
        self.briefs.append(dict(brief))
        return Advice(thought="ok", model="fake-model")

    def system_prompt(self):
        return "role"


def make_supervisor(tmp_path, commander, mailbox, events=None):
    board = RouterBoard(tmp_path / "board.sqlite3")
    scheduler = Scheduler(board, lease_limit=1, worker_slots=1)
    platform = FakePlatform()
    return RouterSupervisor(
        board, scheduler, platform, FlagVerifier(board, platform), FakeWorker(),
        clock=FakeClock(), sleep=lambda _seconds: None, active_slots=1,
        max_workers=1, work_root=tmp_path / "work", commander=commander,
        commander_interval=60.0, mailbox=mailbox, event_sink=events)


RULES = {"C1": RouterDecision(action="continue", challenge_code="C1")}


def test_an_operator_directive_reaches_the_brief_and_forces_a_new_thought(tmp_path):
    mailbox = MailboxStore(tmp_path / "mailbox.sqlite3")
    send_message(mailbox.path, sender="operator", recipient="router",
                 text="先集中攻 C1", kind="question",
                 extra={"operator_directive": "1"})
    commander = FakeCommander()
    events: list[tuple[str, dict]] = []
    supervisor = make_supervisor(
        tmp_path, commander, mailbox,
        lambda kind, data: events.append((kind, data)))

    supervisor._drain_worker_messages()

    assert supervisor._operator_directives[-1]["text"] == "先集中攻 C1"
    assert supervisor._commander_due is True
    assert supervisor.metrics["operator_directives"] == 1
    assert any(kind == "router_operator_directive" for kind, _ in events)

    advice = supervisor._commander_advice(RULES, {})

    assert advice is not None
    assert commander.briefs[-1]["operator_directives"][-1]["text"] == "先集中攻 C1"


def test_a_directive_makes_the_commander_think_again_within_the_interval(tmp_path):
    commander = FakeCommander()
    mailbox = MailboxStore(tmp_path / "mailbox.sqlite3")
    supervisor = make_supervisor(tmp_path, commander, mailbox)

    assert supervisor._commander_advice(RULES, {}) is not None
    assert len(commander.briefs) == 1
    # The interval keeps the commander quiet until it passes.
    assert supervisor._commander_advice(RULES, {}) is None
    assert len(commander.briefs) == 1

    send_message(mailbox.path, sender="operator", recipient="router",
                 text="换目标", kind="question", extra={"operator_directive": "1"})
    supervisor._drain_worker_messages()

    assert supervisor._commander_advice(RULES, {}) is not None
    assert len(commander.briefs) == 2


def test_a_worker_note_is_not_an_operator_directive(tmp_path):
    mailbox = MailboxStore(tmp_path / "mailbox.sqlite3")
    send_message(mailbox.path, sender="worker-1", recipient="router",
                 text="找到线索", kind="note")
    commander = FakeCommander()
    supervisor = make_supervisor(tmp_path, commander, mailbox)

    supervisor._drain_worker_messages()

    assert supervisor._operator_directives == []
    assert supervisor._commander_due is False
    assert supervisor._worker_updates[-1]["text"] == "找到线索"


def test_the_role_prompt_puts_the_operator_above_the_commander():
    from agent_runtime.domains.ctf_router import commander as commander_module

    assert "operator_directives" in commander_module._CTF_ROLE
    assert "优先级高于" in commander_module._CTF_ROLE


def test_the_console_delivers_the_directive_to_the_router_mailbox(
        tmp_path, monkeypatch):
    import local_chat_directive

    monkeypatch.setenv("CTF_MAILBOX_DB", str(tmp_path / "mailbox.sqlite3"))

    result = local_chat_directive.deliver("先做 C1")

    assert result["ok"] is True
    store = MailboxStore(tmp_path / "mailbox.sqlite3")
    try:
        messages = store.poll("router")["messages"]
    finally:
        store.close()
    assert len(messages) == 1
    assert messages[0]["sender"] == "operator"
    assert messages[0]["payload"]["text"] == "先做 C1"
    assert messages[0]["payload"]["operator_directive"] == "1"


def test_the_console_refuses_an_empty_directive(tmp_path, monkeypatch):
    import local_chat_directive

    monkeypatch.setenv("CTF_MAILBOX_DB", str(tmp_path / "mailbox.sqlite3"))

    with pytest.raises(ValueError):
        local_chat_directive.deliver("   ")


def test_the_console_needs_a_mailbox(monkeypatch):
    import local_chat_directive

    monkeypatch.delenv("CTF_MAILBOX_DB", raising=False)

    with pytest.raises(RuntimeError):
        local_chat_directive.deliver("先做 C1")


def test_the_console_endpoint_accepts_the_directive(tmp_path, monkeypatch):
    import http.client
    import json
    import threading
    from http.server import ThreadingHTTPServer

    import local_chat_directive
    import local_chat_web

    monkeypatch.setenv("CTF_MAILBOX_DB", str(tmp_path / "mailbox.sqlite3"))
    server = ThreadingHTTPServer(("127.0.0.1", 0), local_chat_web.ChatHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        connection = http.client.HTTPConnection(
            "127.0.0.1", server.server_address[1], timeout=5)
        connection.request("POST", "/api/router/directive",
                           body=json.dumps({"text": "先做 C1"}),
                           headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        payload = json.loads(response.read())
        assert response.status == 200
        assert payload["ok"] is True
    finally:
        server.shutdown()
        server.server_close()
    store = MailboxStore(tmp_path / "mailbox.sqlite3")
    try:
        messages = store.poll("router")["messages"]
    finally:
        store.close()
    assert messages[0]["payload"]["text"] == "先做 C1"


def test_the_page_shows_that_the_ctf_mode_input_reaches_the_commander():
    from harness.tools.local_chat_page import PAGE, ROUTER_JS

    assert 'id="routerDirectiveMessage"' in PAGE
    assert 'id="routerDirectiveTarget"' in PAGE
    assert "在 CTF Mode 里输入会发送给指挥官" in PAGE
    assert '"/api/router/directive"' in ROUTER_JS
    assert "deliverRouterDirective" in ROUTER_JS


def test_the_ctf_mode_composer_talks_to_the_commander_not_the_local_agent():
    from harness.tools.local_chat_page_js import PAGE_JS

    send = PAGE_JS.split("async function sendText()", 1)[1]
    send = send.split("function steerText", 1)[0]
    assert 'currentView === "router"' in send
    assert "deliverRouterDirective(text)" in send
    # The router branch returns before the local agent is told anything.
    branch = send.split('currentView === "router"', 1)[1]
    assert branch.index("deliverRouterDirective(text)") < branch.index('post("send"')
    assert "return;" in branch.split('post("send"')[0]


def test_the_console_can_address_a_worker_instead_of_the_commander(
        tmp_path, monkeypatch):
    import local_chat_directive

    monkeypatch.setenv("CTF_MAILBOX_DB", str(tmp_path / "mailbox.sqlite3"))

    result = local_chat_directive.deliver("先做这个", "AUTHORED-37DA5EFD")

    assert result["ok"] is True
    assert result["target"] == "AUTHORED-37DA5EFD"
    store = MailboxStore(tmp_path / "mailbox.sqlite3")
    try:
        messages = store.poll("AUTHORED-37DA5EFD")["messages"]
        router_messages = store.poll("router")["messages"]
    finally:
        store.close()
    assert len(messages) == 1
    assert messages[0]["payload"]["text"] == "先做这个"
    assert router_messages == []


NODE_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
let posted = null;
function element() {
  return {
    textContent: '', value: '', hidden: false, dataset: {},
    addEventListener() {}, classList: {toggle() {}, add() {}, remove() {}},
    replaceChildren() {}, append() {},
  };
}
const context = vm.createContext({
  console,
  document: { querySelector: () => element(), querySelectorAll: () => [] },
  fetch: async (url, options) => {
    posted = {url, options};
    return {ok: true, json: async () => ({ok: true})};
  },
  setInterval: () => 0, clearInterval: () => {}, setTimeout: () => 0,
});
vm.runInContext(fs.readFileSync('router.js', 'utf8'), context);
(async () => {
  const accepted = await vm.runInContext(
    'deliverRouterDirective("先做 C1")', context);
  if (!accepted) throw new Error('the directive must be accepted');
  if (!posted || posted.url !== '/api/router/directive')
    throw new Error('the directive must go to the router endpoint');
  const body = JSON.parse(posted.options.body);
  if (body.text !== '先做 C1')
    throw new Error('the operator text must travel as it is');
  if (body.target !== 'router')
    throw new Error('without a picked worker the commander is the target');
  const empty = await vm.runInContext('deliverRouterDirective("   ")', context);
  if (empty !== false) throw new Error('an empty directive must be refused');
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_directive_goes_to_the_router_endpoint(tmp_path):
    from harness.tools.local_chat_page import ROUTER_JS

    (tmp_path / "router.js").write_text(ROUTER_JS, encoding="utf-8")
    (tmp_path / "harness.js").write_text(NODE_HARNESS, encoding="utf-8")
    result = subprocess.run(["node", "harness.js"], cwd=tmp_path,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
