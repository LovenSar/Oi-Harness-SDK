"""Flag evidence gate between worker proposals and the platform.

A worker never submits a flag. It writes candidates with an ``evidence_ref``;
the router reads those files and calls this verifier. A candidate is accepted
only when all of the following hold:

- the value has a valid flag shape;
- the question id is usable for the challenge's flag count;
- the evidence reference exists in the board facts or worker artifacts;
- the flag was not already accepted for this challenge;
- the platform receipt reports ``correct=true``.

Only an accepted receipt changes ``correct_flags`` or adds a fact. A worker
that reports ``DONE`` or ``solved`` without a platform receipt changes nothing.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Mapping

from adapters.ctf.verifier import is_placeholder_flag
from .board import RouterBoard
from .contracts import CHALLENGE_CLOSED, CHALLENGE_SOLVED, Fact, FlagCandidate
from .platform import (
    ERROR_DUPLICATE, ERROR_TASK_FINISHED, PlatformError,
)

FLAG_CORRECT_KIND = "flag_correct"
FLAG_MAX_LENGTH = 4096
MAX_REJECTED_FLAGS_PER_QUESTION = 3
QUESTION_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f\s]")

# Verification statuses.
VERIFY_CORRECT = "correct"
VERIFY_DUPLICATE = "duplicate"
VERIFY_WRONG = "wrong"
VERIFY_INVALID = "invalid"
VERIFY_PLATFORM_ERROR = "platform_error"
VERIFY_TASK_FINISHED = "task_finished"

ACCEPTED_STATUSES = frozenset({VERIFY_CORRECT, VERIFY_DUPLICATE})


@dataclass(frozen=True)
class VerificationResult:
    """Outcome of one flag submission attempt."""

    status: str
    challenge_code: str
    reason: str = ""
    flag: str = ""
    question_id: str = ""
    correct_flags: int = 0
    flag_count: int = 0
    solved: bool = False
    retryable: bool = False
    receipt: Mapping[str, Any] = field(default_factory=dict)

    @property
    def accepted(self) -> bool:
        return self.status in ACCEPTED_STATUSES


class FlagVerifier:
    """Validate candidates against evidence and the platform receipt."""

    def __init__(self, board: RouterBoard, platform: Any, *,
                 flag_max_length: int = FLAG_MAX_LENGTH):
        self.board = board
        self.platform = platform
        self.flag_max_length = int(flag_max_length)

    # ------------------------------------------------------------------
    # submission
    # ------------------------------------------------------------------
    def submit(self, challenge_code: str, candidate: FlagCandidate, *,
               worker_artifacts: Iterable[str] = (),
               worker_id: str = "") -> VerificationResult:
        """Submit at most one new value per attempted question.

        Workers can repeat a decoy after every restart. The board records
        terminal outcomes so the same value is never sent twice and a
        question cannot burn more than a small number of wrong guesses.
        """
        code = str(challenge_code or "").strip()
        challenge = self.board.get_challenge(code)
        source = candidate if isinstance(candidate, Mapping) else {}
        raw_value = (source.get("value") if source
                     else getattr(candidate, "value", ""))
        raw_question = (source.get("question_id") if source
                        else getattr(candidate, "question_id", ""))
        value = str(raw_value or "").strip()
        question_id = str(raw_question or "flag").strip() or "flag"
        previous = self.board.flag_attempt_status(code, question_id, value)
        if previous in {"wrong", "invalid", "duplicate"}:
            self.board.emit_event("flag_attempt_skipped", {
                "challenge_code": code, "question_id": question_id,
                "reason": f"already_{previous}"})
            status = (VERIFY_DUPLICATE if previous == "duplicate"
                      else VERIFY_INVALID)
            return self._result(
                status, code, f"flag was already attempted ({previous})",
                flag=value, question_id=question_id, candidate=candidate,
                challenge=challenge)
        if (previous not in {"correct"}
                and self.board.rejected_flag_count(code, question_id)
                >= MAX_REJECTED_FLAGS_PER_QUESTION):
            self.board.emit_event("flag_attempt_skipped", {
                "challenge_code": code, "question_id": question_id,
                "reason": "attempt_budget_exhausted"})
            return self._result(
                VERIFY_INVALID, code, "flag attempt budget exhausted",
                flag=value, question_id=question_id, candidate=candidate,
                challenge=challenge)
        result = self._submit(
            challenge_code, candidate, worker_artifacts=worker_artifacts,
            worker_id=worker_id)
        status = {
            VERIFY_CORRECT: "correct",
            VERIFY_DUPLICATE: "duplicate",
            VERIFY_WRONG: "wrong",
            VERIFY_INVALID: "invalid",
            VERIFY_PLATFORM_ERROR: "error",
        }.get(result.status)
        if status is not None:
            self.board.record_flag_attempt(
                code, question_id, value or result.flag, status)
        return result

    def _submit(self, challenge_code: str, candidate: FlagCandidate, *,
                worker_artifacts: Iterable[str] = (),
                worker_id: str = "") -> VerificationResult:
        code = str(challenge_code or "").strip()
        challenge = self.board.get_challenge(code)
        if challenge is None:
            return self._result(VERIFY_INVALID, code, "unknown challenge",
                                candidate=candidate)
        if challenge.status == CHALLENGE_SOLVED:
            return self._result(VERIFY_DUPLICATE, code,
                                "challenge already solved", candidate=candidate,
                                challenge=challenge, solved=True)
        if challenge.status == CHALLENGE_CLOSED:
            return self._result(VERIFY_INVALID, code, "challenge is closed",
                                candidate=candidate, challenge=challenge)
        if not isinstance(candidate, FlagCandidate):
            if isinstance(candidate, Mapping):
                candidate = FlagCandidate(**dict(candidate))
            else:
                return self._result(VERIFY_INVALID, code,
                                    "candidate is not a FlagCandidate",
                                    challenge=challenge)

        flag = str(candidate.value or "").strip()
        shape_error = self._shape_error(flag)
        if shape_error:
            return self._result(VERIFY_INVALID, code, shape_error,
                                flag=flag, candidate=candidate,
                                challenge=challenge)
        question_id, question_error = self._question_id(challenge, candidate)
        if question_error:
            return self._result(VERIFY_INVALID, code, question_error,
                                flag=flag, candidate=candidate,
                                challenge=challenge)
        evidence_error = self._evidence_error(
            code, str(candidate.evidence_ref or ""), worker_artifacts)
        if evidence_error:
            return self._result(VERIFY_INVALID, code, evidence_error,
                                flag=flag, question_id=question_id,
                                candidate=candidate, challenge=challenge)

        facts = self._flag_facts(code)
        if any(fact.statement == flag for fact in facts):
            return self._result(VERIFY_DUPLICATE, code, "flag already accepted",
                                flag=flag, question_id=question_id,
                                candidate=candidate, challenge=challenge)
        if any(fact.fact_id == _fact_id(code, question_id) for fact in facts):
            return self._result(VERIFY_INVALID, code,
                                "question already has a correct flag",
                                flag=flag, question_id=question_id,
                                candidate=candidate, challenge=challenge)

        try:
            receipt = self.platform.submit(code, flag, question_id=question_id)
        except PlatformError as exc:
            return self._platform_failure(code, flag, question_id, exc,
                                         candidate, challenge)
        if str(receipt.get("code") or "").strip().lower() == "duplicate":
            return self._duplicate_result(
                code, challenge, candidate, flag, question_id, receipt)
        correct = (receipt.get("correct") is True
                   or receipt.get("status") in {"correct", "already_solved"})
        if not correct:
            self.board.emit_event("flag_rejected", {
                "challenge_code": code, "question_id": question_id,
                "reason": "platform_rejected",
                "matched_flag_index": receipt.get("matched_flag_index"),
            })
            return self._result(VERIFY_WRONG, code, "platform rejected the flag",
                                flag=flag, question_id=question_id,
                                candidate=candidate, challenge=challenge,
                                receipt=receipt)

        updated, solved = self._record_correct(
            challenge, fact_id=_fact_id(code, question_id), flag=flag,
            question_id=question_id, evidence_ref=str(candidate.evidence_ref or ""),
            worker_id=worker_id or candidate.source_call_id or "router",
            receipt=receipt)
        return self._result(VERIFY_CORRECT, code, "platform confirmed the flag",
                            flag=flag, question_id=question_id,
                            candidate=candidate, challenge=updated,
                            solved=solved, receipt=receipt)

    # ------------------------------------------------------------------
    # validation
    # ------------------------------------------------------------------
    def _shape_error(self, flag: str) -> str:
        if not flag:
            return "flag must be non-empty text"
        if len(flag) > self.flag_max_length:
            return f"flag exceeds {self.flag_max_length} characters"
        if _CONTROL_RE.search(flag):
            return "flag must not contain whitespace or control characters"
        if is_placeholder_flag(flag):
            return "placeholder flag rejected"
        return ""

    def _question_id(self, challenge, candidate: FlagCandidate):
        question_id = str(candidate.question_id or "").strip()
        if not question_id:
            if challenge.flag_count > 1:
                return "", "question_id is required for a multi-flag challenge"
            return "flag", ""
        if not QUESTION_ID_RE.fullmatch(question_id):
            return "", f"invalid question_id {question_id!r}"
        return question_id, ""

    def _evidence_error(self, challenge_code: str, evidence_ref: str,
                        artifacts: Iterable[str]) -> str:
        reference = _normalize_ref(evidence_ref)
        if not reference:
            return "evidence_ref is required"
        known: set[str] = set()
        for fact in self.board.facts(challenge_code):
            if fact.evidence_ref:
                known.add(_normalize_ref(fact.evidence_ref))
            if fact.fact_id:
                known.add(_normalize_ref(fact.fact_id))
        for artifact in artifacts or ():
            if artifact:
                known.add(_normalize_ref(artifact))
        if reference not in known:
            return f"evidence_ref {evidence_ref!r} is not on the board or in worker artifacts"
        return ""

    def _flag_facts(self, challenge_code: str) -> list[Fact]:
        return [fact for fact in self.board.facts(challenge_code)
                if fact.kind == FLAG_CORRECT_KIND]

    # ------------------------------------------------------------------
    # board updates
    # ------------------------------------------------------------------
    def _record_correct(self, challenge, *, fact_id: str, flag: str,
                        question_id: str, evidence_ref: str, worker_id: str,
                        receipt: Mapping[str, Any]) -> tuple[Any, bool]:
        existing = self._flag_facts(challenge.code)
        already = any(fact.statement == flag for fact in existing)
        if not already:
            self.board.add_fact(Fact(
                fact_id=fact_id, challenge_code=challenge.code,
                kind=FLAG_CORRECT_KIND, statement=flag,
                evidence_ref=evidence_ref, source_worker=worker_id,
                confidence=1.0))
            existing = self._flag_facts(challenge.code)

        receipt_correct = _count(receipt.get("correct_flag_count"))
        receipt_total = _count(receipt.get("total_flag_count"))
        total = max(int(challenge.flag_count), receipt_total)
        target = max(int(challenge.correct_flags), len(existing), receipt_correct)
        target = min(target, total) if total > 0 else target
        updated = challenge
        if target != challenge.correct_flags or receipt_total != challenge.flag_count:
            updated = replace(challenge, correct_flags=target,
                              flag_count=total or challenge.flag_count)
            self.board.upsert_challenges([updated])
        solved = total > 0 and target >= total
        if solved and updated.status != CHALLENGE_SOLVED:
            updated = self.board.set_challenge_status(
                challenge.code, CHALLENGE_SOLVED,
                reason="platform_receipt")
        self.board.emit_event("flag_verified", {
            "challenge_code": challenge.code, "question_id": question_id,
            "correct_flags": target, "flag_count": total,
            "duplicate": already, "solved": solved,
            # The platform receipt is the completion evidence; keep it queryable.
            "receipt": dict(receipt or {}),
        })
        return updated, solved

    def _duplicate_result(self, code: str, challenge, candidate: FlagCandidate,
                          flag: str, question_id: str,
                          receipt: Mapping[str, Any]) -> VerificationResult:
        """A duplicate receipt never proves this flag was correct.

        It only says the platform saw the value before. Do not write a flag
        fact or increment the local count from that response alone. Re-read
        the platform challenge state instead; if its authoritative count is
        higher than ours, reconcile the count without inventing a fact.
        """
        updated, solved, reconciled = self._reconcile_duplicate(
            challenge, question_id)
        self.board.emit_event("flag_duplicate", {
            "challenge_code": code, "question_id": question_id,
            "local_correct_flags": int(challenge.correct_flags),
            "correct_flags": int(updated.correct_flags),
            "reconciled": reconciled, "solved": solved,
            "fact_written": False,
        })
        return self._result(
            VERIFY_DUPLICATE, code,
            "platform reported a duplicate; no local flag fact was written",
            flag=flag, question_id=question_id, candidate=candidate,
            challenge=updated, solved=solved, receipt=receipt)

    def _reconcile_duplicate(self, challenge, question_id: str):
        """Adopt a higher platform count after a duplicate receipt."""
        try:
            remote_items = self.platform.list_challenges()
        except PlatformError as exc:
            self.board.emit_event("flag_duplicate_reconcile_failed", {
                "challenge_code": challenge.code,
                "category": exc.category, "reason": str(exc)[:300]})
            return challenge, False, False
        remote = next(
            (item for item in remote_items
             if str(getattr(item, "code", "")) == challenge.code), None)
        if remote is None or int(remote.correct_flags) <= int(
                challenge.correct_flags):
            return challenge, False, False
        total = max(int(challenge.flag_count), int(remote.flag_count))
        updated = replace(challenge, flag_count=total,
                          correct_flags=min(int(remote.correct_flags), total))
        self.board.upsert_challenges([updated])
        solved = total > 0 and updated.correct_flags >= total
        if solved and updated.status != CHALLENGE_SOLVED:
            updated = self.board.set_challenge_status(
                challenge.code, CHALLENGE_SOLVED,
                reason="platform_duplicate_reconciliation")
        self.board.emit_event("flag_duplicate_reconciled", {
            "challenge_code": challenge.code, "question_id": question_id,
            "local_before": int(challenge.correct_flags),
            "platform_correct_flags": int(remote.correct_flags),
            "correct_flags": int(updated.correct_flags), "flag_count": total,
            "solved": solved, "fact_written": False,
        })
        return updated, solved, True

    def _platform_failure(self, code: str, flag: str, question_id: str,
                          exc: PlatformError, candidate: FlagCandidate,
                          challenge) -> VerificationResult:
        if exc.category == ERROR_DUPLICATE:
            return self._duplicate_result(
                code, challenge, candidate, flag, question_id, {})
        self.board.emit_event("flag_submit_failed", {
            "challenge_code": code, "question_id": question_id,
            "category": exc.category, "retryable": exc.retryable,
            "reason": str(exc)[:300],
        })
        if exc.category == ERROR_TASK_FINISHED:
            return self._result(VERIFY_TASK_FINISHED, code,
                                "platform task has finished",
                                flag=flag, question_id=question_id,
                                candidate=candidate, challenge=challenge)
        return self._result(VERIFY_PLATFORM_ERROR, code, str(exc),
                            flag=flag, question_id=question_id,
                            candidate=candidate, challenge=challenge,
                            retryable=exc.retryable)

    @staticmethod
    def _result(status: str, code: str, reason: str, *,
                candidate: FlagCandidate | None = None,
                challenge=None, flag: str = "", question_id: str = "",
                solved: bool = False, retryable: bool = False,
                receipt: Mapping[str, Any] | None = None) -> VerificationResult:
        if candidate is not None:
            flag = flag or str(candidate.value or "").strip()
            question_id = question_id or str(candidate.question_id or "").strip()
        return VerificationResult(
            status=status, challenge_code=code, reason=reason, flag=flag,
            question_id=question_id,
            correct_flags=int(getattr(challenge, "correct_flags", 0) or 0),
            flag_count=int(getattr(challenge, "flag_count", 0) or 0),
            solved=bool(solved), retryable=bool(retryable),
            receipt=dict(receipt or {}))


def _fact_id(challenge_code: str, question_id: str) -> str:
    digest = hashlib.sha256(question_id.encode("utf-8", "replace")).hexdigest()[:10]
    return f"flag:{challenge_code}:{digest}"


def _normalize_ref(value: Any) -> str:
    text = str(value or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _count(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


__all__ = [
    "ACCEPTED_STATUSES", "FLAG_CORRECT_KIND", "FlagVerifier",
    "VERIFY_CORRECT", "VERIFY_DUPLICATE", "VERIFY_INVALID",
    "VERIFY_PLATFORM_ERROR", "VERIFY_TASK_FINISHED", "VERIFY_WRONG",
    "VerificationResult",
]
