"""End-to-end router simulation over a 63-challenge benchmark board.

The simulation mirrors the TSecBench difficulty mix (9 easy, 25 medium,
29 hard) and drives the real RouterBoard, Scheduler, Stagnation judge,
Handoff dossier builder, FlagVerifier, and RouterSupervisor. Only the
benchmark platform and the worker processes are faked.

Covered invariants:

- only three active containers exist at any time and the fourth challenge
  waits for a released lease;
- all single-flag easy/medium challenges are resolved before the first hard;
- remaining single-flag challenges, including hard, are scheduled before multi-flag work;
- a stalled challenge is handed off with a dossier and a new hypothesis;
- one active intent and one lease per challenge;
- a worker's ``solved`` claim without a platform receipt changes nothing;
  a multi-flag challenge is solved only after ``correct_flag_count`` reaches
  ``flag_count``;
- a new supervisor on the same board resumes leases without repeating
  ``start``, ``close``, or ``submit``;
- final metrics and the peak active-lease count match the simulation.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
from pathlib import Path

from adapters.ctf.ctf_router.board import RouterBoard
from adapters.ctf.ctf_router.contracts import (
    Challenge, DEFAULT_WORKER_SLOTS, MAX_ACTIVE_LEASES,
)
from adapters.ctf.ctf_router.scheduler import Scheduler
from adapters.ctf.ctf_router.supervisor import RouterSupervisor
from adapters.ctf.ctf_router.submission import (
    SubmissionRequest, SubmissionResult, SubmissionStatus,
)
from adapters.ctf.ctf_router.verifier import FlagVerifier
from adapters.ctf.ctf_router.worker import FakeWorker

EASY_COUNT, MEDIUM_COUNT, HARD_COUNT = 9, 25, 29
TOTAL_CHALLENGES = EASY_COUNT + MEDIUM_COUNT + HARD_COUNT
DIFFICULTY_POINTS = {"easy": 100, "medium": 250, "hard": 500}
HANDOFF_CODE = "M01"
FALSE_DONE_CODE = "E09"
TERMINAL_STATUSES = {"solved", "closed", "parked"}


class FakeClock:
    def __init__(self, now: float = 1_000.0):
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


def build_challenges() -> list[Challenge]:
    challenges: list[Challenge] = []
    for index in range(EASY_COUNT):
        code = f"E{index + 1:02d}"
        challenges.append(Challenge(
            code=code, difficulty="easy", points=DIFFICULTY_POINTS["easy"],
            flag_count=2 if code == FALSE_DONE_CODE else 1))
    for index in range(MEDIUM_COUNT):
        code = f"M{index + 1:02d}"
        challenges.append(Challenge(
            code=code, difficulty="medium",
            points=DIFFICULTY_POINTS["medium"]))
    for index in range(HARD_COUNT):
        code = f"H{index + 1:02d}"
        challenges.append(Challenge(
            code=code, difficulty="hard", points=DIFFICULTY_POINTS["hard"]))
    return challenges


def expected_flags(code: str) -> set[str]:
    if code == FALSE_DONE_CODE:
        return {f"flag{{{code}:one}}", f"flag{{{code}:two}}"}
    return {f"flag{{{code}}}"}


class SimPlatform:
    """In-memory benchmark platform with explicit call recording."""

    token = "integration-token-must-not-leak"

    def __init__(self, challenges):
        self.challenges = {challenge.code: challenge for challenge in challenges}
        self.start_calls: list[str] = []
        self.close_calls: list[str] = []
        self.submit_calls: list[tuple[str, str]] = []
        self.accepted_values: dict[str, set[tuple[str, str]]] = {}

    def list_challenges(self):
        return list(self.challenges.values())

    def start(self, challenge_code: str):
        self.start_calls.append(challenge_code)
        current = self.challenges[challenge_code]
        addr = f"nc 127.0.0.1 {20000 + len(self.start_calls)}"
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
        self.submit_calls.append((challenge_code, flag))
        current = self.challenges[challenge_code]
        if flag not in expected_flags(challenge_code):
            return SubmissionResult(
                SubmissionStatus.WRONG,
                receipt={"status": "wrong", "accepted": False,
                         "correct_flags": current.correct_flags,
                         "flag_count": current.flag_count})
        accepted = self.accepted_values.setdefault(challenge_code, set())
        key = (question_id, flag)
        if key in accepted:
            return SubmissionResult(
                SubmissionStatus.DUPLICATE,
                receipt={"status": "duplicate", "duplicate": True,
                         "correct_flags": current.correct_flags,
                         "flag_count": current.flag_count})
        accepted.add(key)
        correct = min(current.flag_count, current.correct_flags + 1)
        self.challenges[challenge_code] = replace(
            current, correct_flags=correct)
        return SubmissionResult(
            SubmissionStatus.ACCEPTED,
            receipt={"status": "accepted", "accepted": True,
                     "correct_flags": correct,
                     "flag_count": current.flag_count})

    def submit_normalized(self, request: SubmissionRequest) -> SubmissionResult:
        return self.submit(request.challenge_code, request.flag,
                           request.question_id)


def simulation_script(task, index: int):
    """One deterministic report sequence per challenge archetype."""
    code = task.challenge_code
    if code == HANDOFF_CODE:
        if task.dossier is not None:
            # Replacement worker: different hypothesis, separate signature,
            # and a flag backed by the fact the old worker confirmed.
            if index == 0:
                return {
                    "status": "progress", "artifacts": ["notes.md"],
                    "flags": [{"value": f"flag{{{code}}}", "question_id": "q1",
                               "evidence_ref": f"fact-{code}-login"}],
                }
            return None
        if index == 0:
            return {
                "status": "progress", "artifacts": ["notes.md"],
                "facts": [{"fact_id": f"fact-{code}-login", "kind": "confirmed",
                           "statement": "login page reachable",
                           "evidence_ref": "notes.md"}],
            }
        if index == 1:
            return {
                "status": "stuck", "artifacts": ["notes.md"],
                "facts": [{"fact_id": f"fact-{code}-waf", "kind": "ruled_out",
                           "statement": "sqlmap blocked by WAF",
                           "evidence_ref": "notes.md"}],
                "next_hypothesis": "try path traversal on the download endpoint",
            }
        return None
    if code == FALSE_DONE_CODE:
        if index == 0:
            return {"status": "solved",
                    "output_summary": "claimed done without a receipt"}
        if index == 1:
            return {
                "status": "progress", "artifacts": ["notes.md"],
                "facts": [{"fact_id": f"fact-{code}", "kind": "confirmed",
                           "statement": f"{code} recon",
                           "evidence_ref": "notes.md"}],
                "flags": [{"value": f"flag{{{code}:one}}", "question_id": "q1",
                           "evidence_ref": f"fact-{code}"}],
            }
        if index == 2:
            return {
                "status": "progress", "artifacts": ["notes.md"],
                "flags": [{"value": f"flag{{{code}:two}}", "question_id": "q2",
                           "evidence_ref": f"fact-{code}"}],
            }
        return None
    if index == 0:
        return {
            "status": "progress", "artifacts": ["notes.md"],
            "facts": [{"fact_id": f"fact-{code}", "kind": "confirmed",
                       "statement": f"{code} reconnaissance",
                       "evidence_ref": "notes.md"}],
        }
    if index == 1:
        return {
            "status": "progress", "artifacts": ["notes.md"],
            "flags": [{"value": f"flag{{{code}}}", "question_id": "q1",
                       "evidence_ref": f"fact-{code}"}],
        }
    return None


class RouterSimulation:
    """Drive one router supervisor and enforce the board invariants per tick."""

    def __init__(self, board: RouterBoard, challenges, work_root: Path):
        self.board = board
        self.clock = FakeClock()
        self.work_root = work_root
        self.peak_active_leases = 0
        self.ticks = 0
        self.platform = SimPlatform(challenges)
        self.auto_submit = False
        self._deferred_flags: dict[str, list[dict]] = {}
        self.worker = FakeWorker(self._worker_script)
        self.supervisor = self._build_supervisor()

    def _worker_script(self, task, index: int):
        report = simulation_script(task, index)
        code = task.challenge_code
        challenge = self.board.get_challenge(code)
        defer = (code == FALSE_DONE_CODE or
                 (challenge is not None and challenge.difficulty == "hard"))
        if report and defer and not self.auto_submit:
            flags = list(report.get("flags") or [])
            if flags:
                self._deferred_flags.setdefault(code, []).extend(flags)
                report = {key: value for key, value in report.items()
                          if key != "flags"}
                if not report:
                    report = None
        queued = self._deferred_flags.get(code, [])
        if self.auto_submit and queued:
            if report is None:
                report = {"status": "progress"}
            report = dict(report)
            report["flags"] = list(report.get("flags") or []) + [queued.pop(0)]
            if not queued:
                self._deferred_flags.pop(code, None)
        return report

    def _build_supervisor(self) -> RouterSupervisor:
        scheduler = Scheduler(self.board, lease_limit=MAX_ACTIVE_LEASES,
                              worker_slots=DEFAULT_WORKER_SLOTS)
        verifier = FlagVerifier(self.board, self.platform)
        return RouterSupervisor(
            self.board, scheduler, self.platform, verifier, self.worker,
            clock=self.clock, sleep=lambda _seconds: None,
            active_slots=MAX_ACTIVE_LEASES, max_workers=DEFAULT_WORKER_SLOTS,
            work_root=self.work_root)

    def tick(self):
        summary = self.supervisor.tick()
        self.ticks += 1
        self.assert_invariants()
        return summary

    def run_until(self, predicate, *, limit: int = 300) -> None:
        for _ in range(limit):
            if predicate():
                return
            self.tick()
        unfinished = [
            (challenge.code, challenge.status, challenge.correct_flags,
             challenge.flag_count)
            for challenge in self.board.list_challenges()
            if challenge.status not in TERMINAL_STATUSES]
        counts = [
            (code, self.board.get_challenge(code).status,
             self.board.get_challenge(code).correct_flags,
             self.platform.challenges[code].correct_flags)
            for code, *_ in unfinished][:6]
        raise AssertionError(
            f"simulation did not reach the requested state after {self.ticks} ticks; "
            f"unfinished={unfinished[:8]}; counts={counts}; "
            f"auto={self.auto_submit}; "
            f"leases={[(lease.challenge_code, lease.worker_id) for lease in self.board.active_leases()]}")

    def assert_invariants(self) -> None:
        leases = self.board.active_leases()
        assert len(leases) <= MAX_ACTIVE_LEASES, leases
        self.peak_active_leases = max(self.peak_active_leases, len(leases))
        assert len({lease.challenge_code for lease in leases}) == len(leases)
        assert len({lease.worker_id for lease in leases}) == len(leases)
        intents = self.board.intents(status="active")
        per_challenge = Counter(intent.challenge_code for intent in intents)
        assert all(count <= 1 for count in per_challenge.values()), per_challenge
        handled = [
            handle.challenge_code
            for handle in self.supervisor._handles.values()
            if str(getattr(getattr(handle, "task", None), "mode", ""))
            != "scout"]
        assert len(handled) == len(set(handled)), handled

    def restart(self) -> None:
        """Simulate a router crash: keep the board and the external platform.

        The platform is an external system; accepted submissions survive a
        router restart. Only runtime objects and the per-process call log reset.
        """
        self.worker = FakeWorker(simulation_script)
        self.supervisor = self._build_supervisor()
        self.platform.start_calls.clear()
        self.platform.close_calls.clear()
        self.platform.submit_calls.clear()


def active_lease_for(board: RouterBoard, code: str):
    return next(lease for lease in board.active_leases()
                if lease.challenge_code == code)


def test_63_challenge_router_simulation(tmp_path):
    board = RouterBoard(":memory:")
    try:
        challenges = build_challenges()
        board.upsert_challenges(challenges)
        # Keep one challenge on a short stall threshold so the handoff does
        # not require simulating the full difficulty budget.
        board.set_budget(HANDOFF_CODE, max_seconds=60)
        sim = RouterSimulation(board, challenges, tmp_path / "work")

        # -- opening: three active containers, the fourth waits -------------
        sim.tick()
        leases = board.active_leases()
        assert len(leases) == MAX_ACTIVE_LEASES == 3
        assert len(sim.platform.start_calls) == 3
        assert len({lease.challenge_code for lease in leases}) == 3
        assert all(board.get_challenge(lease.challenge_code).difficulty
                   in {"easy", "medium"} for lease in leases)
        waiting = ({challenge.code for challenge in challenges}
                   - set(sim.platform.start_calls))
        assert len(waiting) == TOTAL_CHALLENGES - 3
        assert not (waiting & set(sim.platform.start_calls))

        # -- handoff: stalled challenge changes worker and hypothesis -------
        old_intent = board.active_intents(HANDOFF_CODE)[0]
        old_lease = active_lease_for(board, HANDOFF_CODE)
        old_handle = next(handle for handle in sim.worker.handles
                          if handle.challenge_code == HANDOFF_CODE)
        sim.tick()  # old worker reports a confirmed fact
        sim.tick()  # old worker reports a ruled-out route and asks for help
        assert any(fact.kind == "ruled_out"
                   for fact in board.facts(HANDOFF_CODE))
        sim.clock.advance(61)
        sim.tick()  # time alone no longer hands off
        assert old_handle.stopped is False
        assert sim.supervisor.metrics["handoff"] == 0

        # A handoff still exists as an explicit operator action.
        assert sim.supervisor.handoff(HANDOFF_CODE,
                                      reason="stagnated_no_progress") is True
        assert old_handle.stopped is True
        releases = [event for event in board.events(kind="lease_released")
                    if event["payload"].get("lease_id") == old_lease.lease_id]
        assert releases and releases[0]["payload"]["reason"].startswith("handoff")
        current = board.active_intents(HANDOFF_CODE)
        assert len(current) == 1
        new_intent = current[0]
        assert new_intent.signature != old_intent.signature
        assert new_intent.hypothesis != old_intent.hypothesis
        assert new_intent.worker_id != old_intent.worker_id
        new_lease = active_lease_for(board, HANDOFF_CODE)
        assert new_lease.lease_id != old_lease.lease_id
        assert new_lease.worker_id == new_intent.worker_id
        replacement = next(task for task in sim.worker.starts
                           if task.challenge_code == HANDOFF_CODE
                           and task.dossier is not None)
        dossier = replacement.dossier
        assert dossier["confirmed_facts"]
        assert dossier["ruled_out"]
        assert old_intent.signature in dossier["avoid_repeating"]
        assert replacement.hypothesis == new_intent.hypothesis
        assert replacement.intent_id == new_intent.intent_id
        assert sim.supervisor.metrics["handoff"] == 1

        # -- all single-flag easy/medium before the first hard --------------
        sim.auto_submit = True
        sim.run_until(lambda: {
            board.get_challenge(lease.challenge_code).difficulty
            for lease in board.active_leases()} == {"hard"})
        starts = list(sim.platform.start_calls)
        first_hard = next(index for index, code in enumerate(starts)
                          if board.get_challenge(code).difficulty == "hard")
        single_easy_medium = {
            challenge.code for challenge in challenges
            if challenge.flag_count == 1
            and challenge.difficulty in {"easy", "medium"}}
        assert all(
            board.get_challenge(code).flag_count == 1
            and board.get_challenge(code).difficulty in {"easy", "medium"}
            for code in starts[:first_hard])
        assert set(starts[:first_hard]) <= single_easy_medium
        # A scout can solve a queued single-flag easy/medium challenge without
        # a container; it must still be solved before the first hard starts.
        solved_without_start = single_easy_medium - set(starts[:first_hard])
        assert all(board.get_challenge(code).status == "solved"
                   for code in solved_without_start)

        # Freeze the three live hard leases at a real in-progress point. The
        # multi-flag E09 remains queued until the single-flag queue is scheduled.
        sim.auto_submit = False
        phase1 = sim.supervisor
        starts_before_restart = list(sim.platform.start_calls)
        closes_before_restart = list(sim.platform.close_calls)
        submits_before_restart = list(sim.platform.submit_calls)
        leases_before_restart = {lease.lease_id
                                 for lease in board.active_leases()}
        assert len(leases_before_restart) == 3
        solved_before_restart = {
            challenge.code for challenge in board.list_challenges()
            if challenge.status in TERMINAL_STATUSES}
        assert single_easy_medium <= solved_before_restart

        # -- restart: new supervisor, same board ----------------------------
        sim.restart()
        phase2 = sim.supervisor
        sim.tick()
        assert sim.platform.start_calls == []
        assert sim.platform.close_calls == []
        assert sim.platform.submit_calls == []
        assert {lease.lease_id for lease in board.active_leases()} == \
            leases_before_restart
        assert phase2.metrics["recovered"] == 3
        resumed = [task for task in sim.worker.starts if task.resume]
        assert len(resumed) == 3
        assert all(task.fresh is False for task in resumed)

        # E09 can start after single-flag work. Its worker claim is not a
        # platform receipt and must leave the challenge open and unclosed.
        # 由 Router 的标准化平台适配器接收候选；Worker 只报告答案。
        sim.auto_submit = True
        sim.run_until(lambda: any(
            event["payload"].get("challenge_code") == FALSE_DONE_CODE
            for event in board.events(kind="worker_claimed_solved")))
        claimed = board.get_challenge(FALSE_DONE_CODE)
        assert claimed.flag_count == 2
        assert claimed.status != "solved"
        assert claimed.correct_flags == 0
        assert FALSE_DONE_CODE not in sim.platform.close_calls
        single_flag_codes = {
            challenge.code for challenge in challenges
            if challenge.flag_count == 1}
        all_started = set(starts_before_restart) | set(sim.platform.start_calls)
        scout_solved = {
            code for code in single_flag_codes
            if board.get_challenge(code).status == "solved"}
        assigned = {
            handle.challenge_code
            for handle in sim.supervisor._handles.values()}
        assert single_flag_codes <= all_started | scout_solved | assigned

        sim.run_until(
            lambda: board.get_challenge(FALSE_DONE_CODE).correct_flags >= 1)
        partial = board.get_challenge(FALSE_DONE_CODE)
        assert partial.correct_flags == 1
        assert partial.status != "solved"
        assert FALSE_DONE_CODE not in sim.platform.close_calls

        sim.run_until(
            lambda: board.get_challenge(FALSE_DONE_CODE).status == "solved")
        solved_multi = board.get_challenge(FALSE_DONE_CODE)
        assert solved_multi.correct_flags == solved_multi.flag_count == 2
        assert FALSE_DONE_CODE in sim.platform.close_calls
        assert len([code for code, _flag in sim.platform.submit_calls
                    if code == FALSE_DONE_CODE]) == 2

        # -- finish the board ----------------------------------------------
        sim.run_until(lambda: all(
            challenge.status in TERMINAL_STATUSES
            for challenge in board.list_challenges()))
        finished = board.list_challenges()
        assert len(finished) == TOTAL_CHALLENGES
        assert all(challenge.status == "solved" for challenge in finished)
        assert all(challenge.correct_flags == challenge.flag_count
                   for challenge in finished)

        # -- no repeated platform side effects ------------------------------
        all_starts = starts_before_restart + sim.platform.start_calls
        all_closes = closes_before_restart + sim.platform.close_calls
        all_submits = submits_before_restart + sim.platform.submit_calls
        assert len(all_starts) == len(set(all_starts))
        # Scout-resolved challenges have no platform start. Reserve scouts
        # may read hard targets after the easy/medium queue drains, so this
        # set must be measured from the final board, not only from the
        # easy/medium prefix that existed before the first hard start.
        unstarted = ({challenge.code for challenge in challenges}
                     - set(all_starts))
        assert set(all_starts) | unstarted == {
            challenge.code for challenge in challenges}
        assert len(all_starts) + len(unstarted) == TOTAL_CHALLENGES
        assert all(board.get_challenge(code).status == "solved"
                   for code in unstarted)
        assert len(all_closes) == len(set(all_closes))
        assert set(all_closes) == set(all_starts)
        submitted = Counter(code for code, _flag in all_submits)
        assert set(submitted) == {challenge.code for challenge in challenges}
        assert submitted[FALSE_DONE_CODE] == 2
        assert all(count == 1 for code, count
                   in submitted.items() if code != FALSE_DONE_CODE)
        assert all(flag in expected_flags(code) for code, flag in all_submits)
        assert {lease.challenge_code for lease in board.active_leases()} == set()

        # -- final metrics --------------------------------------------------
        totals = Counter()
        for supervisor in (phase1, phase2):
            totals.update(supervisor.metrics)
        assert totals["started"] + totals["submission_starts"] == len(all_starts)
        assert totals["solved"] == TOTAL_CHALLENGES
        assert totals["handoff"] == 1
        assert totals["stagnated"] == 0
        assert totals["duplicate_intent"] == 0
        assert totals["recovered"] == 3
        assert sim.peak_active_leases == MAX_ACTIVE_LEASES
        assert sim.platform.token not in repr(board.events())
    finally:
        board.close()
