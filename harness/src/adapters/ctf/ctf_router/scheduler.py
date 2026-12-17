"""Easy-first scheduling, lease placement, and budget extension."""
from __future__ import annotations

from typing import Iterable

from adapters.ctf.ctf_router.board import RouterBoard
from adapters.ctf.ctf_router.contracts import (
    ACTION_ASSIGN, ACTION_CONTINUE, BoardError, Budget, Challenge,
    CHALLENGE_PARKED, difficulty_rank, expected_seconds_for, EXTENSION_RATIO,
    GLOBAL_RESERVE_RATIO, MAX_ACTIVE_LEASES, MAX_BUDGET_EXTENSIONS,
    DEFAULT_WORKER_SLOTS, MAX_WORKER_SLOTS, RouterDecision,
    TERMINAL_CHALLENGE_STATUSES,
)

DEFAULT_ASSIGN_LEASE_SECONDS = 900
LEASE_SECONDS_MARGIN = 300
MAX_ACTIVE_MULTIFLAG_LEASES = 1


def priority_score(challenge: Challenge) -> float:
    """points per expected second; higher means start earlier."""
    expected = max(1.0, float(expected_seconds_for(
        challenge.difficulty, challenge.flag_count)))
    return float(challenge.points) / expected


class Scheduler:
    """Order challenges and grant leases under the configured slot limits."""

    def __init__(self, board: RouterBoard, *, lease_limit: int = MAX_ACTIVE_LEASES,
                 worker_slots: int = DEFAULT_WORKER_SLOTS,
                 global_seconds: float | None = None,
                 global_tool_calls: int | None = None,
                 global_input_tokens: int | None = None,
                 budget_scale: float = 1.0,
                 max_multiflag_leases: int = MAX_ACTIVE_MULTIFLAG_LEASES,
                 automatic_opening: bool = True):
        worker_slots = int(worker_slots)
        lease_limit = int(lease_limit)
        max_multiflag_leases = int(max_multiflag_leases)
        budget_scale = float(budget_scale)
        if not budget_scale > 0:
            raise ValueError("budget_scale must be positive")
        if not 1 <= worker_slots <= MAX_WORKER_SLOTS:
            raise ValueError(
                f"worker_slots must be between 1 and {MAX_WORKER_SLOTS}")
        if not 1 <= lease_limit <= MAX_ACTIVE_LEASES:
            raise ValueError(
                f"lease_limit must be between 1 and {MAX_ACTIVE_LEASES}")
        if not 0 <= max_multiflag_leases <= lease_limit:
            raise ValueError(
                "max_multiflag_leases must be between 0 and lease_limit")
        self.board = board
        self.lease_limit = lease_limit
        self.max_multiflag_leases = max_multiflag_leases
        self.automatic_opening = bool(automatic_opening)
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
                        opening: bool | None = None,
                        include_multiflag: bool = False
                        ) -> list[Challenge]:
        """Return unparked, unlocked challenges in start order.

        Primary key is ``points / expected_seconds``. Unstarted challenges
        win ties, then easy before medium before hard. While fewer than
        ``lease_limit`` leases are active, single-flag easy/medium challenges
        sort first, followed by other single-flag challenges and then
        multi-flag challenges. By default, the returned candidates contain
        only as many multi-flag challenges as can still be leased. Scout
        enumeration may set ``include_multiflag`` to inspect the full queue.
        """
        excluded = {str(code) for code in exclude}
        active_leases = self.board.active_leases()
        leased = {lease.challenge_code for lease in active_leases}
        challenges = self.board.list_challenges()
        by_code = {challenge.code: challenge for challenge in challenges}
        active_multiflag = sum(
            1 for lease in active_leases
            if (challenge := by_code.get(lease.challenge_code)) is not None
            and challenge.flag_count > 1)
        eligible = [
            challenge for challenge in challenges
            if challenge.code not in excluded
            and challenge.code not in leased
            and challenge.status != CHALLENGE_PARKED
            and challenge.status not in TERMINAL_CHALLENGE_STATUSES
        ]
        if opening is None:
            opening = (self.automatic_opening
                       and len(leased) < self.lease_limit)
        if opening:
            ordered = sorted(eligible, key=lambda challenge: (
                0 if challenge.flag_count == 1
                and difficulty_rank(challenge.difficulty) <= 1
                else 1 if challenge.flag_count == 1 else 2,
                -priority_score(challenge),
                0 if not self.is_started(challenge) else 1,
                difficulty_rank(challenge.difficulty),
                challenge.code,
            ))
        else:
            ordered = sorted(eligible, key=lambda challenge: (
                -priority_score(challenge),
                0 if not self.is_started(challenge) else 1,
                difficulty_rank(challenge.difficulty),
                challenge.code,
            ))
        if not include_multiflag:
            allowed_multiflag = max(
                0, self.max_multiflag_leases - active_multiflag)
            filtered: list[Challenge] = []
            for challenge in ordered:
                if challenge.flag_count > 1:
                    if allowed_multiflag <= 0:
                        continue
                    allowed_multiflag -= 1
                filtered.append(challenge)
            ordered = filtered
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
            if challenge.flag_count > 1:
                active_multiflag = sum(
                    1 for lease in active
                    if (leased_challenge := self.board.get_challenge(
                        lease.challenge_code)) is not None
                    and leased_challenge.flag_count > 1)
                if active_multiflag >= self.max_multiflag_leases:
                    return None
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
