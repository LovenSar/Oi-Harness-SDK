"""Independent local Worker capacity and remote lease-limit contracts."""
from __future__ import annotations

from dataclasses import replace

import pytest
from hypothesis import given, strategies as st

from adapters.ctf.ctf_router.board import RouterBoard
from adapters.ctf.ctf_router.contracts import (
    Challenge, LeaseLimitError, MAX_ACTIVE_LEASES, MAX_WORKER_SLOTS,
    DEFAULT_WORKER_SLOTS,
)
from adapters.ctf.ctf_router.capacity import (
    DEFAULT_WORKER_MEMORY_MB, MAX_WORKER_MEMORY_MB, MIN_WORKER_MEMORY_MB,
    WORKER_MEMORY_ENV, calculate_worker_capacity, parse_worker_memory_mb,
    resolve_worker_capacity,
)
from adapters.ctf.ctf_router import supervisor as supervisor_module
from adapters.ctf.ctf_router.scheduler import Scheduler
from adapters.ctf.ctf_router.supervisor import RouterSupervisor
from adapters.ctf.ctf_router.verifier import FlagVerifier
from adapters.ctf.ctf_router.worker import FakeWorker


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
def test_worker_and_remote_lease_caps_are_independent():
    assert DEFAULT_WORKER_SLOTS == 5
    assert MAX_WORKER_SLOTS == 64
    assert MAX_ACTIVE_LEASES == 3


@pytest.mark.parametrize(
    "cpu,memory_mb,effective,limiting_factor",
    [
        (16, 10 * 1024, 16, "cpu"),
        (64, 2 * 256, 2, "memory"),
        (128, 128 * 1024, 64, "safety_limit"),
        (64, 0, 1, "memory"),
    ],
)
def test_auto_capacity_is_bounded_by_cpu_memory_and_safety_cap(
        cpu, memory_mb, effective, limiting_factor):
    decision = calculate_worker_capacity(
        0, cpu=cpu, memory_available_mb=memory_mb)

    assert decision.effective == effective
    assert decision.limiting_factor == limiting_factor
    assert decision.memory_per_worker_mb == DEFAULT_WORKER_MEMORY_MB
    assert decision.safety_limit == 64


@given(
    cpu=st.integers(min_value=1, max_value=1024),
    memory_mb=st.one_of(st.none(), st.integers(min_value=0, max_value=1_000_000)),
)
def test_auto_capacity_properties_hold_for_cpu_and_memory_inputs(cpu, memory_mb):
    decision = calculate_worker_capacity(
        0, cpu=cpu, memory_available_mb=memory_mb)
    assert 1 <= decision.effective <= 64
    assert decision.effective <= cpu
    if memory_mb is not None:
        assert decision.effective <= max(
            1, memory_mb // decision.memory_per_worker_mb)


def test_explicit_capacity_override_is_honored_within_the_safety_cap():
    decision = calculate_worker_capacity(
        12, cpu=1, memory_available_mb=0)
    assert decision.requested == 12
    assert decision.effective == 12
    assert decision.limiting_factor == "explicit"
    with pytest.raises(ValueError, match="requested"):
        calculate_worker_capacity(65, cpu=64, memory_available_mb=64 * 1024)


@pytest.mark.parametrize("value", ["0", "63", "65537", "-1", "1.5", "bad"])
def test_worker_memory_environment_rejects_unreasonable_values(value):
    with pytest.raises(ValueError, match=WORKER_MEMORY_ENV):
        parse_worker_memory_mb(value)


def test_worker_memory_environment_accepts_safe_override_and_falls_back(monkeypatch):
    assert parse_worker_memory_mb("512") == 512
    assert parse_worker_memory_mb(None) == DEFAULT_WORKER_MEMORY_MB
    decision = resolve_worker_capacity(
        0, environ={WORKER_MEMORY_ENV: "invalid"})
    assert decision.memory_per_worker_mb == DEFAULT_WORKER_MEMORY_MB
    assert decision.memory_config_source == "invalid_environment_defaulted"
    monkeypatch.setattr(
        "adapters.ctf.ctf_router.capacity._probe_cpu_count",
        lambda: (32, "test_cpu"))
    monkeypatch.setattr(
        "adapters.ctf.ctf_router.capacity._probe_available_memory",
        lambda: (8 * 1024, "test_memory"))
    override = resolve_worker_capacity(
        0, environ={WORKER_MEMORY_ENV: "512"})
    assert override.effective == 16
    assert override.memory_per_worker_mb == 512
    assert override.memory_config_source == "environment"
    assert MIN_WORKER_MEMORY_MB == 64
    assert MAX_WORKER_MEMORY_MB == 65_536


def test_capacity_probe_failures_fall_back_to_one(monkeypatch):
    def fail():
        raise OSError("synthetic probe failure")

    monkeypatch.setattr("adapters.ctf.ctf_router.capacity._probe_cpu_count", fail)
    monkeypatch.setattr("adapters.ctf.ctf_router.capacity._probe_available_memory", fail)
    decision = resolve_worker_capacity(0, environ={})
    assert decision.effective == 1
    assert decision.cpu == 1
    assert decision.memory_available_mb is None


def test_missing_memory_probe_uses_safe_single_worker_fallback(monkeypatch):
    monkeypatch.setattr(
        "adapters.ctf.ctf_router.capacity._probe_cpu_count",
        lambda: (16, "test_cpu"))
    monkeypatch.setattr(
        "adapters.ctf.ctf_router.capacity._probe_available_memory",
        lambda: (None, "unavailable"))
    decision = resolve_worker_capacity(0, environ={})
    assert decision.cpu == 16
    assert decision.memory_available_mb is None
    assert decision.effective == 1
    assert decision.limiting_factor == "probe_fallback"


@pytest.mark.parametrize("worker_slots", [1, 6, 12, 64])
def test_scheduler_accepts_worker_counts_independent_of_three_leases(
        board, worker_slots):
    scheduler = Scheduler(board, lease_limit=3, worker_slots=worker_slots)
    assert scheduler.lease_limit == 3
    assert scheduler.worker_slots == worker_slots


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
@pytest.mark.parametrize("lease_limit,worker_slots", [(1, 1), (3, 6), (3, 12)])
def test_scheduler_accepts_independent_limits(board, lease_limit, worker_slots):
    scheduler = Scheduler(board, lease_limit=lease_limit,
                          worker_slots=worker_slots)
    assert scheduler.lease_limit == lease_limit
    assert scheduler.worker_slots == worker_slots


@pytest.mark.parametrize("lease_limit,worker_slots",
                         [(MAX_ACTIVE_LEASES + 1, 1),
                          (MAX_ACTIVE_LEASES + 1, 64)])
def test_scheduler_rejects_remote_lease_limits_above_three(
        board, lease_limit, worker_slots):
    with pytest.raises(ValueError, match="lease_limit"):
        Scheduler(board, lease_limit=lease_limit, worker_slots=worker_slots)


@pytest.mark.parametrize("worker_slots", [0, MAX_WORKER_SLOTS + 1])
def test_scheduler_rejects_worker_counts_outside_safe_range(board, worker_slots):
    with pytest.raises(ValueError, match="worker_slots"):
        Scheduler(board, lease_limit=MAX_ACTIVE_LEASES,
                  worker_slots=worker_slots)


# ---------------------------------------------------------------------------
# supervisor
# ---------------------------------------------------------------------------
def test_supervisor_accepts_one_active_slot_with_five_workers(board):
    seed(board, ["C1", "C2", "C3"])
    platform = FakePlatform(board.list_challenges())
    supervisor = make_supervisor(board, platform, active_slots=1, workers=5)

    assert supervisor.active_slots == 1
    assert len(supervisor.worker_ids) == 5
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


def test_supervisor_rejects_active_slots_above_the_platform_cap(board):
    scheduler = Scheduler(board, lease_limit=MAX_ACTIVE_LEASES,
                          worker_slots=MAX_WORKER_SLOTS)
    platform = FakePlatform([])
    with pytest.raises(ValueError, match="active_slots"):
        RouterSupervisor(
            board, scheduler, platform, FlagVerifier(board, platform),
            FakeWorker(_idle), clock=FakeClock(), sleep=lambda _seconds: None,
            active_slots=MAX_ACTIVE_LEASES + 1, max_workers=64,
            work_root="work")


def test_supervisor_allows_three_remote_slots_with_one_local_worker(board):
    scheduler = Scheduler(board, lease_limit=3, worker_slots=1)
    platform = FakePlatform([])
    supervisor = RouterSupervisor(
        board, scheduler, platform, FlagVerifier(board, platform),
        FakeWorker(_idle), clock=FakeClock(), sleep=lambda _seconds: None,
        active_slots=3, max_workers=1, work_root="work")
    assert supervisor.active_slots == 3
    assert len(supervisor.worker_ids) == 1


def test_supervisor_auto_sizes_zero_worker_request(board, monkeypatch):
    decision = calculate_worker_capacity(
        0, cpu=12, memory_available_mb=8 * 1024)
    monkeypatch.setattr(supervisor_module, "resolve_worker_capacity",
                        lambda requested: decision)
    scheduler = Scheduler(board, lease_limit=3, worker_slots=5)
    platform = FakePlatform([])
    supervisor = RouterSupervisor(
        board, scheduler, platform, FlagVerifier(board, platform),
        FakeWorker(_idle), clock=FakeClock(), sleep=lambda _seconds: None,
        active_slots=3, max_workers=0, work_root="work")
    assert supervisor.max_workers == decision.effective
    assert scheduler.worker_slots == decision.effective
    assert len(supervisor.worker_ids) == decision.effective
    assert supervisor.dynamic_workers is True


@pytest.mark.parametrize("worker_count", [6, 12, 64])
def test_supervisor_accepts_six_twelve_and_sixty_four_workers(board, worker_count):
    scheduler = Scheduler(board, lease_limit=3, worker_slots=worker_count)
    platform = FakePlatform([])
    supervisor = RouterSupervisor(
        board, scheduler, platform, FlagVerifier(board, platform),
        FakeWorker(_idle), clock=FakeClock(), sleep=lambda _seconds: None,
        active_slots=3, max_workers=worker_count, work_root="work")
    assert scheduler.worker_slots == worker_count
    assert len(supervisor.worker_ids) == worker_count


def test_supervisor_snapshot_and_start_event_report_effective_limits(board):
    scheduler = Scheduler(board, lease_limit=3, worker_slots=12)
    platform = FakePlatform([])
    supervisor = RouterSupervisor(
        board, scheduler, platform, FlagVerifier(board, platform),
        FakeWorker(_idle), clock=FakeClock(), sleep=lambda _seconds: None,
        active_slots=3, max_workers=12, work_root="work")

    supervisor.run(max_ticks=0)
    snapshot = supervisor.status_snapshot()
    started = board.events(kind="router_started")[-1]["payload"]

    assert snapshot["max_workers"] == started["max_workers"] == 12
    assert snapshot["active_slots"] == started["active_slots"] == 3


def test_supervisor_rejects_more_than_safe_worker_cap(board):
    scheduler = Scheduler(board, lease_limit=3, worker_slots=64)
    platform = FakePlatform([])
    with pytest.raises(ValueError, match="max_workers"):
        RouterSupervisor(
            board, scheduler, platform, FlagVerifier(board, platform),
            FakeWorker(_idle), clock=FakeClock(), sleep=lambda _seconds: None,
            active_slots=3, max_workers=65, work_root="work")
