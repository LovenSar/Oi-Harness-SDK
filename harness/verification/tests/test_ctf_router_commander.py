from __future__ import annotations

import json

import pytest

from adapters.ctf.ctf_router.board import RouterBoard
from adapters.ctf.ctf_router.commander import (
    Commander, CommanderAdvice, CommanderConfig, parse_advice,
)
from adapters.ctf.ctf_router.contracts import (
    ACTION_VERIFY, Challenge, Intent, RouterDecision,
)
from adapters.ctf.ctf_router.scheduler import Scheduler
from adapters.ctf.ctf_router.supervisor import RouterSupervisor
from adapters.ctf.ctf_router.verifier import FlagVerifier
from oi_core.orchestration import MailboxStore


class FakeClock:
    def __init__(self, now: float = 1_000.0):
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class FakePlatform:
    """The commander path never touches the platform; record calls anyway."""

    base_url = "https://bench.example"

    def __init__(self):
        self.start_calls: list[str] = []
        self.close_calls: list[str] = []
        self.submit_calls: list[tuple[str, str]] = []

    def list_challenges(self):
        return []

    def challenge_metadata(self, challenge_code: str):
        return {"solves_count": 42} if challenge_code == "C1" else {}

    def start(self, challenge_code: str):
        self.start_calls.append(challenge_code)
        return {"container_addr": {"host": "127.0.0.1", "port": 1}}

    def close(self, challenge_code: str):
        self.close_calls.append(challenge_code)
        return {"closed": True}

    def submit(self, challenge_code: str, flag: str, question_id: str = ""):
        self.submit_calls.append((challenge_code, flag))
        return {"correct": True}


class FakeCommander:
    def __init__(self, advice: CommanderAdvice):
        self.advice = advice
        self.calls = 0
        self.briefs: list[dict] = []

    def advise(self, brief):
        self.calls += 1
        self.briefs.append(dict(brief))
        return self.advice


@pytest.fixture
def board(tmp_path):
    router_board = RouterBoard(tmp_path / "ctf_router.sqlite3")
    yield router_board
    router_board.close()


def seed_leased(board) -> None:
    board.upsert_challenges([Challenge(
        code="C1", difficulty="easy", points=100, flag_count=1,
        correct_flags=0, status="open", container_status="available",
        container_addr=None, description="")])
    board.set_budget("C1", max_seconds=300)
    board.acquire_lease("C1", "worker-1")


def make_supervisor(board, commander, clock, **kwargs):
    platform = FakePlatform()
    scheduler = Scheduler(board, lease_limit=1, worker_slots=3)
    return RouterSupervisor(
        board, scheduler, platform, FlagVerifier(board, platform), object(),
        clock=clock, sleep=lambda _seconds: None, active_slots=1,
        max_workers=3, work_root="work", commander=commander, **kwargs)


def test_parse_advice_keeps_only_valid_actions_and_unique_codes():
    text = "```json\n" + json.dumps({
        "thought": "focus C1",
        "decisions": [
            {"action": "handoff", "challenge_code": "C1", "reason": "stuck"},
            {"action": "close", "challenge_code": "C2"},
            {"action": "park", "challenge_code": "C1"},
            {"action": "continue"},
        ],
    }) + "\n```"
    advice = parse_advice(text)
    assert advice.thought == "focus C1"
    assert advice.decisions == (
        {"action": "handoff", "challenge_code": "C1", "reason": "stuck"},)


def test_parse_advice_ignores_non_json():
    assert parse_advice("not json").decisions == ()


def test_ctf_commander_role_fixes_the_resource_policy():
    prompt = Commander(CommanderConfig(
        base_url="https://gateway.example/v1", api_key="test",
        model="test-model")).system_prompt()
    for needle in ("active_slots", "max_workers", "本地离线", "抢占",
                   "知识库", "park"):
        assert needle in prompt
    assert "5 个 worker" not in prompt


def test_commander_config_requires_a_key_and_clamps_limits(monkeypatch):
    for name in ("CTF_COMMANDER_BASE_URL", "CTF_COMMANDER_API_KEY",
                 "CTF_COMMANDER_MODEL", "LLM_BASE_URL", "LLM_API_KEY",
                 "LLM_MODEL", "OPENAI_BASE_URL", "OPENAI_API_KEY",
                 "LLM_PRIMARY_BASE_URL", "LLM_PRIMARY_API_KEY",
                 "LLM_PRIMARY_MODEL", "LLM_FALLBACK_BASE_URL",
                 "LLM_FALLBACK_API_KEY", "LLM_FALLBACK_MODEL"):
        monkeypatch.delenv(name, raising=False)
    assert CommanderConfig.from_env() is None
    monkeypatch.setenv("LLM_BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("LLM_API_KEY", "key")
    monkeypatch.setenv("LLM_MODEL", "model")
    monkeypatch.setenv("CTF_COMMANDER_TIMEOUT", "9999")
    config = CommanderConfig.from_env()
    assert config is not None
    assert config.model == "model"
    assert config.timeout == 300.0
    # 独立主端点优先于 worker 共用的 LLM，避免指挥官被 worker 配额 429。
    monkeypatch.setenv("LLM_PRIMARY_BASE_URL", "https://primary.example/v1")
    monkeypatch.setenv("LLM_PRIMARY_API_KEY", "pkey")
    monkeypatch.setenv("LLM_PRIMARY_MODEL", "primary-model")
    assert CommanderConfig.from_env().model == "primary-model"


def test_model_advice_replaces_a_rule_continue_and_records_its_source(board):
    seed_leased(board)
    commander = FakeCommander(CommanderAdvice(
        thought="park the dead end",
        decisions=({"action": "park", "challenge_code": "C1",
                    "reason": "no signal"},)))
    clock = FakeClock()
    supervisor = make_supervisor(board, commander, clock,
                                 commander_interval=60)

    supervisor.decide()

    decision = board.events(kind="router_decision")[-1]["payload"]
    assert decision["source"] == "model"
    assert decision["action"] == "park"
    assert commander.calls == 1
    assert commander.briefs[0]["challenges"][0]["code"] == "C1"
    assert commander.briefs[0]["challenges"][0]["platform_solves"] == 42
    assert supervisor.metrics["commander_calls"] == 1
    merge = board.events(kind="router_commander_merge")[-1]["payload"]
    assert merge["accepted"][0]["challenge_code"] == "C1"


def test_commander_runs_at_most_once_per_interval(board):
    seed_leased(board)
    commander = FakeCommander(CommanderAdvice(
        decisions=({"action": "continue", "challenge_code": "C1"},)))
    clock = FakeClock()
    supervisor = make_supervisor(board, commander, clock,
                                 commander_interval=60)

    supervisor.decide()
    supervisor.decide()
    assert commander.calls == 1
    clock.advance(61)
    supervisor.decide()
    assert commander.calls == 2


def test_rule_owned_verify_cannot_be_overridden(board):
    seed_leased(board)
    commander = FakeCommander(CommanderAdvice(
        decisions=({"action": "park", "challenge_code": "C1"},)))
    supervisor = make_supervisor(board, commander, FakeClock())

    rules = {"C1": RouterDecision(action=ACTION_VERIFY, challenge_code="C1")}
    updated = supervisor._merge_commander_advice(
        commander.advice, rules, {})

    assert updated == {}
    merge = board.events(kind="router_commander_merge")[-1]["payload"]
    assert merge["rejected"][0]["reason_rejected"] == "rule_owned"


def test_model_continue_is_delivered_to_the_challenge_mailbox(board, tmp_path):
    seed_leased(board)
    mailbox = MailboxStore(tmp_path / "mailbox.sqlite3")
    try:
        commander = FakeCommander(CommanderAdvice(
            decisions=({"action": "continue", "challenge_code": "C1",
                        "reason": "pivot to the upload parser"},)))
        supervisor = make_supervisor(board, commander, FakeClock(),
                                     commander_interval=60, mailbox=mailbox)

        supervisor.decide()

        page = mailbox.poll("C1", unconsumed=True)
        assert len(page["messages"]) == 1
        payload = page["messages"][0]["payload"]
        assert payload["action"] == "continue"
        assert payload["reason"] == "pivot to the upload parser"
        assert payload["worker_id"] == "worker-1"
        assert supervisor.metrics["directives"] == 1
        event = board.events(kind="router_directive")[-1]["payload"]
        assert event["mailbox_seq"] == page["messages"][0]["seq"]
    finally:
        mailbox.close()


def test_rule_continue_is_not_delivered_to_the_mailbox(board, tmp_path):
    seed_leased(board)
    mailbox = MailboxStore(tmp_path / "mailbox.sqlite3")
    try:
        supervisor = make_supervisor(board, None, FakeClock(), mailbox=mailbox)

        supervisor.decide()

        assert mailbox.poll("C1", unconsumed=True)["messages"] == []
        assert supervisor.metrics["directives"] == 0
    finally:
        mailbox.close()


def test_worker_task_carries_the_mailbox_descriptor(board, tmp_path):
    seed_leased(board)
    mailbox = MailboxStore(tmp_path / "mailbox.sqlite3")
    try:
        supervisor = make_supervisor(board, None, FakeClock(), mailbox=mailbox)
        challenge = board.get_challenge("C1")
        intent = Intent(intent_id="intent-1", challenge_code="C1",
                        worker_id="worker-1", hypothesis="try upload",
                        technique="web", signature="upload")

        task = supervisor._worker_task(challenge, "worker-1", intent, fresh=True)

        assert task.to_dict()["mailbox"] == {
            "path": str((tmp_path / "mailbox.sqlite3").resolve()), "id": "C1"}

        scout = supervisor._worker_task(
            challenge, "worker-1", intent, fresh=True, mode="scout")
        assert scout.to_dict()["mailbox"] is None
    finally:
        mailbox.close()


def test_commander_records_its_brief_thought_and_usage(board):
    seed_leased(board)
    advice = CommanderAdvice(
        thought="try the parser",
        reasoning="the error names a parser",
        content='{"thought": "try the parser"}',
        model="commander-model",
        duration_seconds=0.42,
        usage={"total_tokens": 33},
        decisions=({"action": "continue", "challenge_code": "C1",
                    "reason": "pivot to the parser"},),
    )
    supervisor = make_supervisor(board, FakeCommander(advice), FakeClock(),
                                 commander_interval=60)

    supervisor.decide()

    requested = board.events(kind="commander_requested")[-1]["payload"]
    assert requested["challenge_codes"] == ["C1"]
    assert requested["brief"]["challenges"][0]["code"] == "C1"
    response = board.events(kind="router_commander")[-1]["payload"]
    assert response["model"] == "commander-model"
    assert response["thought"] == "try the parser"
    assert response["reasoning"] == "the error names a parser"
    assert response["content"].startswith('{"thought"')
    assert response["duration_seconds"] == 0.42
    assert response["usage"] == {"total_tokens": 33}


def test_worker_updates_reach_the_commander_brief(board, tmp_path):
    seed_leased(board)
    mailbox = MailboxStore(tmp_path / "mailbox.sqlite3")
    try:
        mailbox.post("router", sender="C1", kind="worker_update", payload={
            "challenge_code": "C1", "worker_id": "worker-1", "turn": 4,
            "tool_calls": 9, "status": "completed",
            "text": "found a debug endpoint"})
        commander = FakeCommander(CommanderAdvice(
            decisions=({"action": "continue", "challenge_code": "C1",
                        "reason": "pivot to that endpoint"},)))
        supervisor = make_supervisor(board, commander, FakeClock(),
                                     commander_interval=60, mailbox=mailbox)

        supervisor.decide()

        assert supervisor._worker_updates[0]["text"] == "found a debug endpoint"
        assert commander.briefs[0]["worker_messages"][0]["worker_id"] == "worker-1"
        assert commander.briefs[0]["max_workers"] == 3
        assert commander.briefs[0]["active_slots"] == 1
        event = board.events(kind="router_worker_message")[-1]["payload"]
        assert event["challenge_code"] == "C1"
        assert mailbox.poll("router", unconsumed=True)["messages"] == []
    finally:
        mailbox.close()


def test_commander_failure_falls_back_to_rules(board):
    class BrokenCommander:
        def advise(self, _brief):
            from adapters.ctf.ctf_router.commander import (
                CommanderError,
            )
            raise CommanderError("gateway down")

    seed_leased(board)
    supervisor = make_supervisor(board, BrokenCommander(), FakeClock())

    supervisor.decide()

    decision = board.events(kind="router_decision")[-1]["payload"]
    assert decision["source"] == "rules"
    assert supervisor.metrics["commander_failures"] == 1
    failure = board.events(kind="router_commander_failed")[-1]["payload"]
    assert "gateway down" in failure["error"]
