"""Easy-first scheduling, lease placement, and budget extension."""
from __future__ import annotations

from typing import Iterable

from adapters.ctf.ctf_router.board import RouterBoard
from adapters.ctf.ctf_router.contracts import (
    ACTION_ASSIGN, ACTION_CONTINUE, BoardError, Budget, Challenge,
    CHALLENGE_PARKED, difficulty_rank, expected_seconds_for, EXTENSION_RATIO,
    GLOBAL_RESERVE_RATIO, MAX_ACTIVE_LEASES, MAX_BUDGET_EXTENSIONS,
    MAX_WORKER_SLOTS, MIN_RESERVE_WORKERS, RouterDecision,
    TERMINAL_CHALLENGE_STATUSES,
)

DEFAULT_ASSIGN_LEASE_SECONDS = 900
LEASE_SECONDS_MARGIN = 300


def priority_score(challenge: Challenge) -> float:
    """points per expected second; higher means start earlier."""
    expected = max(1.0, float(expected_seconds_for(
        challenge.difficulty, challenge.flag_count)))
    return float(challenge.points) / expected


class Scheduler:
    """Order challenges and grant leases under the configured slot limits."""

    def __init__(self, board: RouterBoard, *, lease_limit: int = MAX_ACTIVE_LEASES,
                 worker_slots: int = MAX_WORKER_SLOTS,
                 global_seconds: float | None = None,
                 global_tool_calls: int | None = None,
                 global_input_tokens: int | None = None,
                 budget_scale: float = 1.0):
        worker_slots = int(worker_slots)
        lease_limit = int(lease_limit)
        budget_scale = float(budget_scale)
        if not budget_scale > 0:
            raise ValueError("budget_scale must be positive")
        if not 1 <= worker_slots <= MAX_WORKER_SLOTS:
            raise ValueError(
                f"worker_slots must be between 1 and {MAX_WORKER_SLOTS}")
        # Extra workers scout queued challenges; they do not consume the
        # platform's active-instance slots.
        reserve = MIN_RESERVE_WORKERS if worker_slots > 1 else 0
        max_lease_limit = worker_slots - reserve
        if not 1 <= lease_limit <= max_lease_limit:
            raise ValueError(
                f"lease_limit must be from 1 to {max_lease_limit} "
                f"for {worker_slots} worker slots "
                f"(at least {MIN_RESERVE_WORKERS} stay in reserve)")
        self.board = board
        self.lease_limit = lease_limit
        self.worker_slots = worker_slots
        self.global_seconds = global_seconds
        self.global_tool_calls = global_tool_calls
        self.global_input_tokens = global_input_tokens
        self.budget_scale = budget_scale

    # ------------------------------------------------------------------
    # ordering
    # ------------------------------------------------------------------
    def is_started(self, challenge: Challenge) -> bool:
        return challenge.status != "open"

    def next_candidates(self, limit: int | None = None, *,
                        exclude: Iterable[str] = (),
                        opening: bool | None = None) -> list[Challenge]:
        """Return unparked, unlocked challenges in start order.

        Primary key is ``points / expected_seconds``. Unstarted challenges
        win ties, then easy before medium before hard. While fewer than
        ``lease_limit`` leases are active, easy/medium challenges sort ahead
        of hard ones so the opening fill avoids hard targets first.
        """
        excluded = {str(code) for code in exclude}
        leased = {lease.challenge_code for lease in self.board.active_leases()}
        eligible = [
            challenge for challenge in self.board.list_challenges()
            if challenge.code not in excluded
            and challenge.code not in leased
            and challenge.status != CHALLENGE_PARKED
            and challenge.status not in TERMINAL_CHALLENGE_STATUSES
        ]
        if opening is None:
            opening = len(leased) < self.lease_limit
        ordered = sorted(eligible, key=lambda challenge: (
            0 if opening and difficulty_rank(challenge.difficulty) <= 1 else 1,
            -priority_score(challenge),
            0 if not self.is_started(challenge) else 1,
            difficulty_rank(challenge.difficulty),
            challenge.code,
        ))
        return ordered if limit is None else ordered[:max(0, int(limit))]

    # ------------------------------------------------------------------
    # assignment
    # ------------------------------------------------------------------
    def assign(self, worker_id: str, challenge_code: str | None = None, *,
               ttl_seconds: float | None = None,
               exclude: Iterable[str] = ()) -> RouterDecision | None:
        """Lease one challenge to a worker and return the router decision."""
        if not str(worker_id or "").strip():
            raise ValueError("worker_id must be non-empty")
        active = self.board.active_leases()
        held = [lease for lease in active if lease.worker_id == worker_id]
        if held:
            return RouterDecision(
                action=ACTION_CONTINUE, challenge_code=held[0].challenge_code,
                worker_id=worker_id,
                reason="worker already holds an active lease")
        if len(active) >= self.lease_limit:
            return None
        if challenge_code is None:
            candidates = self.next_candidates(limit=1, exclude=exclude)
            if not candidates:
                return None
            challenge = candidates[0]
        else:
            challenge = self.board.get_challenge(challenge_code)
            if challenge is None:
                raise BoardError(f"unknown challenge: {challenge_code!r}")
            if challenge.status in TERMINAL_CHALLENGE_STATUSES:
                raise BoardError(
                    f"challenge {challenge.code!r} is {challenge.status}")
        seconds = self.budget_for(challenge)
        lease = self.board.acquire_lease(
            challenge.code, worker_id,
            ttl_seconds=(float(ttl_seconds) if ttl_seconds is not None
                         else max(DEFAULT_ASSIGN_LEASE_SECONDS,
                                  seconds + LEASE_SECONDS_MARGIN)))
        if self.board.get_budget(challenge.code) is None:
            self.board.set_budget(challenge.code, max_seconds=seconds)
        reason = (f"points_per_second={priority_score(challenge):.4f} "
                  f"difficulty={challenge.difficulty}")
        self.board.emit_event("challenge_assigned", {
            "challenge_code": challenge.code, "worker_id": worker_id,
            "lease_id": lease.lease_id, "budget_seconds": seconds,
            "difficulty": challenge.difficulty, "points": challenge.points,
            "flag_count": challenge.flag_count, "reason": reason,
        })
        return RouterDecision(
            action=ACTION_ASSIGN, challenge_code=challenge.code,
            worker_id=worker_id, reason=reason, budget_seconds=seconds)

    # ------------------------------------------------------------------
    # budgets
    # ------------------------------------------------------------------
    def budget_for(self, challenge: Challenge | str) -> int:
        if isinstance(challenge, str):
            found = self.board.get_challenge(challenge)
            if found is None:
                raise BoardError(f"unknown challenge: {challenge!r}")
            challenge = found
        base = expected_seconds_for(challenge.difficulty, challenge.flag_count)
        return max(1, int(round(base * self.budget_scale)))

    def can_extend(self, challenge: Challenge | str,
                   progress_rate: float) -> bool:
        """One extension is allowed only when the progress rate is positive."""
        if float(progress_rate) <= 0.0:
            return False
        code = challenge.code if isinstance(challenge, Challenge) else str(challenge)
        budget = self.board.get_budget(code)
        extensions = budget.extensions if budget is not None else 0
        return extensions < MAX_BUDGET_EXTENSIONS

    def extend_budget(self, challenge: Challenge | str,
                      progress_rate: float) -> Budget | None:
        """Apply the single 50 percent extension, or return None."""
        if not self.can_extend(challenge, progress_rate):
            return None
        code = challenge.code if isinstance(challenge, Challenge) else str(challenge)
        budget = self.board.get_budget(code)
        base = budget.max_seconds if budget is not None else self.budget_for(challenge)
        new_max = int(round(float(base) * (1.0 + EXTENSION_RATIO)))
        updated = self.board.set_budget(
            code, max_seconds=new_max,
            extensions=(budget.extensions if budget is not None else 0) + 1)
        self.board.emit_event("budget_extended", {
            "challenge_code": code, "from_seconds": base,
            "max_seconds": updated.max_seconds,
            "progress_rate": float(progress_rate),
        })
        return updated

    # ------------------------------------------------------------------
    # global budget
    # ------------------------------------------------------------------
    def global_remaining(self) -> dict[str, int]:
        """Remaining global budget after the 10 percent closing reserve."""
        totals = self.board.budget_totals()
        result: dict[str, int] = {}
        for name, limit, used_key in (
                ("seconds", self.global_seconds, "used_seconds"),
                ("tool_calls", self.global_tool_calls, "used_tool_calls"),
                ("input_tokens", self.global_input_tokens, "used_input_tokens")):
            if limit is None:
                continue
            reserve = int(round(float(limit) * GLOBAL_RESERVE_RATIO))
            result[name] = max(0, int(limit) - int(totals[used_key]) - reserve)
        return result

    def global_allows(self) -> bool:
        return all(value > 0 for value in self.global_remaining().values())


__all__ = ["Scheduler", "priority_score", "DEFAULT_ASSIGN_LEASE_SECONDS"]
