"""Configurable active-slot limits for the CTF router.

The active-lease pool is a deployment choice, not a hard-coded three. The
board, scheduler, supervisor, and CLI must agree on one limit, and every
multi-worker configuration must leave ``MIN_RESERVE_WORKERS`` slots free for
handoff and replacement work.
"""
from __future__ import annotations

import json
from dataclasses import replace

import pytest

from agent_runtime.domains.ctf_router.__main__ import main as cli_main
from agent_runtime.domains.ctf_router.board import RouterBoard
from agent_runtime.domains.ctf_router.contracts import (
    Challenge, LeaseLimitError, MAX_ACTIVE_LEASES, MAX_WORKER_SLOTS,
    MIN_RESERVE_WORKERS,
)
from agent_runtime.domains.ctf_router.scheduler import Scheduler
from agent_runtime.domains.ctf_router.supervisor import RouterSupervisor
from agent_runtime.domains.ctf_router.verifier import FlagVerifier
from agent_runtime.domains.ctf_router.worker import FakeWorker


class FakeClock:
    def __init__(self, now: float = 1_000.0):
        self.now = float(now)

    def __call__(self) -> float:
        return self.now


class FakePlatform:
    """Minimal in-memory platform; no network and no credentials."""

    def __init__(self, challenges):
        self.challenges = {challenge.code: challenge for challenge in challenges}
        self.start_calls: list[str] = []
        self.close_calls: list[str] = []

    def list_challenges(self):
        return list(self.challenges.values())

    def challenge_metadata(self, challenge_code: str):
        return {}

    def start(self, challenge_code: str):
        self.start_calls.append(challenge_code)
        current = self.challenges[challenge_code]
        addr = f"nc 127.0.0.1 {10000 + len(self.start_calls)}"
        self.challenges[challenge_code] = replace(
            current, container_status="available", container_addr=addr)
        return {"unique_code": challenge_code, "container_addr": [addr]}

    def close(self, challenge_code: str):
        self.close_calls.append(challenge_code)
        current = self.challenges[challenge_code]
        self.challenges[challenge_code] = replace(
            current, container_status="stopped", container_addr=None)
        return {"unique_code": challenge_code, "closed": True}

    def submit(self, challenge_code: str, flag: str, question_id: str = ""):
        current = self.challenges[challenge_code]
        return {"correct": False, "correct_flag_count": current.correct_flags,
                "total_flag_count": current.flag_count}


def _idle(_task, _index):
    return None


@pytest.fixture
def board(tmp_path):
    router_board = RouterBoard(tmp_path / "ctf_router.sqlite3")
    yield router_board
    router_board.close()


def seed(board, codes):
    board.upsert_challenges([
        Challenge(code=code, difficulty="easy", points=100) for code in codes])


def make_supervisor(board, platform, *, active_slots: int, workers: int,
                    lease_limit: int | None = None) -> RouterSupervisor:
    scheduler = Scheduler(
        board,
        lease_limit=active_slots if lease_limit is None else lease_limit,
        worker_slots=workers)
    return RouterSupervisor(
        board, scheduler, platform, FlagVerifier(board, platform),
        FakeWorker(_idle), clock=FakeClock(), sleep=lambda _seconds: None,
        active_slots=active_slots, max_workers=workers, work_root="work")


# ---------------------------------------------------------------------------
# contracts and board
# ---------------------------------------------------------------------------
def test_reserve_contract_keeps_the_default_alias():
    assert MIN_RESERVE_WORKERS == 2
    assert MAX_WORKER_SLOTS == 5
    assert MAX_ACTIVE_LEASES == MAX_WORKER_SLOTS - MIN_RESERVE_WORKERS == 3


def test_board_lease_limit_one_serializes_leases(tmp_path):
    router_board = RouterBoard(tmp_path / "slots.sqlite3", lease_limit=1)
    try:
        router_board.upsert_challenges([
            Challenge(code="C1"), Challenge(code="C2")])
        first = router_board.acquire_lease("C1", "worker-1")
        with pytest.raises(LeaseLimitError,
                           match="1 active container leases"):
            router_board.acquire_lease("C2", "worker-2")
        assert [lease.challenge_code
                for lease in router_board.active_leases()] == ["C1"]
        assert router_board.release_lease(first.lease_id) is True
        replacement = router_board.acquire_lease("C2", "worker-2")
        assert replacement.challenge_code == "C2"
    finally:
        router_board.close()


@pytest.mark.parametrize("lease_limit", [0, MAX_ACTIVE_LEASES + 1])
def test_board_rejects_lease_limits_outside_the_default_cap(
        tmp_path, lease_limit):
    with pytest.raises(ValueError, match="lease_limit"):
        RouterBoard(tmp_path / f"slots-{lease_limit}.sqlite3",
                    lease_limit=lease_limit)


# ---------------------------------------------------------------------------
# scheduler
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("lease_limit,worker_slots",
                         [(1, 5), (2, 5), (3, 5), (2, 4)])
def test_scheduler_accepts_pools_that_keep_two_workers_in_reserve(
        board, lease_limit, worker_slots):
    scheduler = Scheduler(board, lease_limit=lease_limit,
                          worker_slots=worker_slots)
    assert scheduler.lease_limit == lease_limit
    assert scheduler.worker_slots == worker_slots


@pytest.mark.parametrize("lease_limit,worker_slots",
                         [(MAX_ACTIVE_LEASES + 1, MAX_WORKER_SLOTS),
                          (3, 4), (1, 2)])
def test_scheduler_rejects_pools_without_two_reserve_workers(
        board, lease_limit, worker_slots):
    with pytest.raises(ValueError, match="lease_limit"):
        Scheduler(board, lease_limit=lease_limit, worker_slots=worker_slots)


def test_scheduler_rejects_more_than_five_worker_slots(board):
    with pytest.raises(ValueError, match="worker_slots"):
        Scheduler(board, lease_limit=MAX_ACTIVE_LEASES,
                  worker_slots=MAX_WORKER_SLOTS + 1)


# ---------------------------------------------------------------------------
# supervisor
# ---------------------------------------------------------------------------
def test_supervisor_accepts_one_active_slot_with_five_workers(board):
    seed(board, ["C1", "C2", "C3"])
    platform = FakePlatform(board.list_challenges())
    supervisor = make_supervisor(board, platform, active_slots=1, workers=5)

    assert supervisor.active_slots == 1
    assert len(supervisor.worker_ids) == MAX_WORKER_SLOTS
    supervisor.tick()

    leases = board.active_leases()
    assert len(leases) == 1
    assert platform.start_calls == [leases[0].challenge_code]


def test_fill_slots_uses_active_slots_below_the_scheduler_limit(board):
    seed(board, ["C1", "C2", "C3"])
    platform = FakePlatform(board.list_challenges())
    supervisor = make_supervisor(board, platform, active_slots=1, workers=5,
                                 lease_limit=MAX_ACTIVE_LEASES)

    supervisor.tick()

    assert len(board.active_leases()) == 1
    assert len(platform.start_calls) == 1


def test_supervisor_rejects_active_slots_above_the_reserve_limit(board):
    scheduler = Scheduler(board, lease_limit=MAX_ACTIVE_LEASES,
                          worker_slots=MAX_WORKER_SLOTS)
    platform = FakePlatform([])
    with pytest.raises(ValueError, match="active_slots"):
        RouterSupervisor(
            board, scheduler, platform, FlagVerifier(board, platform),
            FakeWorker(_idle), clock=FakeClock(), sleep=lambda _seconds: None,
            active_slots=MAX_ACTIVE_LEASES + 1, max_workers=MAX_WORKER_SLOTS,
            work_root="work")


def test_supervisor_rejects_two_workers_without_a_reserve(board):
    scheduler = Scheduler(board, lease_limit=1, worker_slots=3)
    platform = FakePlatform([])
    with pytest.raises(ValueError, match="active_slots"):
        RouterSupervisor(
            board, scheduler, platform, FlagVerifier(board, platform),
            FakeWorker(_idle), clock=FakeClock(), sleep=lambda _seconds: None,
            active_slots=1, max_workers=2, work_root="work")


# ---------------------------------------------------------------------------
# CLI dry-run
# ---------------------------------------------------------------------------
def test_dry_run_with_one_active_slot_lists_at_most_one_candidate(
        tmp_path, capsys):
    db_path = tmp_path / "dry-run.sqlite3"
    seeded = RouterBoard(db_path)
    try:
        seed(seeded, ["C1", "C2", "C3"])
    finally:
        seeded.close()

    exit_code = cli_main(["--dry-run", "--db", str(db_path),
                          "--workers", "5", "--active-slots", "1"])

    assert exit_code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["active_slots"] == 1
    assert summary["worker_slots"] == MAX_WORKER_SLOTS
    assert len(summary["next_candidates"]) == 1
