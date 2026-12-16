"""Flag candidate gate between worker proposals and Router submission.

A worker reports candidates with an ``evidence_ref``. The Router validates
shape, question identity, evidence, and duplicate state before handing a
candidate to the durable submission coordinator. Without a configured
transport, it records the candidate without claiming platform acceptance.

A candidate reaches a platform adapter only when all of the following hold:

- the value has a valid flag shape;
- the question id is usable for the challenge's flag count;
- the evidence reference exists in the board facts or worker artifacts;
- the value was not terminally attempted for this question;
- the question does not already carry an accepted flag.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from adapters.ctf.verifier import is_placeholder_flag
from adapters.ctf.ctf_router.board import RouterBoard
from adapters.ctf.ctf_router.contracts import (
    CHALLENGE_CLOSED, FLAG_CORRECT_KIND, Fact, FlagCandidate,
    TERMINAL_CHALLENGE_STATUSES,
)
from adapters.ctf.ctf_router.submission import (
    CoordinatedSubmission, SubmissionCoordinator,
)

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
VERIFY_UNCONFIRMED = "unconfirmed"
VERIFY_RETRYABLE = "retryable"
VERIFY_UNKNOWN = "unknown"
VERIFY_AUTH_ERROR = "auth_error"
VERIFY_PROTOCOL_ERROR = "protocol_error"
VERIFY_RETRY_EXHAUSTED = "retry_exhausted"
VERIFY_UNATTRIBUTED = "unattributed"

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
    error_category: str = ""
    request_fingerprint: str = ""
    submission_id: str = ""
    source_worker: str = ""
    terminal: bool = False

    @property
    def accepted(self) -> bool:
        return self.status in ACCEPTED_STATUSES


class FlagVerifier:
    """Validate candidates against local evidence before recording them."""

    def __init__(self, board: RouterBoard, platform: Any, *,
                 flag_max_length: int = FLAG_MAX_LENGTH,
                 submission_adapter: Any = None,
                 coordinator: SubmissionCoordinator | None = None):
        self.board = board
        self.platform = platform
        self.flag_max_length = int(flag_max_length)
        native = (platform if callable(getattr(platform, "submit_normalized", None))
                  else None)
        self.coordinator = coordinator or SubmissionCoordinator(
            board, submission_adapter or native, platform=platform)

    # ------------------------------------------------------------------
    # submission
    # ------------------------------------------------------------------
    def submit(self, challenge_code: str, candidate: FlagCandidate, *,
               worker_artifacts: Iterable[str] = (),
               worker_id: str = "", defer: bool = False,
               before_submit=None
               ) -> VerificationResult:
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
        recorded_can_upgrade = (
            previous == "recorded" and self.coordinator.adapter is not None)
        if (previous in {"wrong", "invalid", "duplicate", "correct", "recorded",
                        "accepted", "auth_error", "task_finished", "protocol_error",
                        "configuration_error", "exhausted", "unattributed"}
                and not recorded_can_upgrade):
            self.board.emit_event("flag_attempt_skipped", {
                "challenge_code": code, "question_id": question_id,
                "reason": f"already_{previous}"})
            status = (VERIFY_DUPLICATE if previous in {"duplicate", "correct", "accepted"}
                      else VERIFY_WRONG if previous == "wrong"
                      else VERIFY_TASK_FINISHED if previous == "task_finished"
                      else VERIFY_AUTH_ERROR if previous == "auth_error"
                      else VERIFY_RETRY_EXHAUSTED if previous == "exhausted"
                      else VERIFY_UNATTRIBUTED if previous == "unattributed"
                      else VERIFY_PROTOCOL_ERROR if previous in {
                          "protocol_error", "configuration_error"}
                      else VERIFY_UNCONFIRMED if previous == "recorded"
                      else VERIFY_INVALID)
            return self._result(
                status, code, f"flag was already attempted ({previous})",
                flag=value, question_id=question_id, candidate=candidate,
                challenge=challenge, retryable=False,
                terminal=status not in {VERIFY_UNCONFIRMED})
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
            worker_id=worker_id, defer=defer, before_submit=before_submit)
        if (result.status in {VERIFY_WRONG, VERIFY_INVALID}
                and result.error_category != "terminal_challenge"):
            self.board.record_flag_attempt(
                code, question_id, value or result.flag, result.status)
        return result

    def recover(self, challenge_codes: Iterable[str] | None = None, *,
                exclude_submission_ids: Iterable[str] = (), before_submit=None
                ) -> list[VerificationResult]:
        """Resume durable retry and unknown submissions after any restart."""
        active_codes = {
            item.code for item in self.board.list_challenges()
            if item.status not in TERMINAL_CHALLENGE_STATUSES}
        allowed = (active_codes if challenge_codes is None else
                   active_codes.intersection(map(str, challenge_codes)))
        outcomes = self.coordinator.recover(
            allowed, exclude_submission_ids=set(map(str, exclude_submission_ids)),
            before_submit=before_submit)
        return [self._coordinated_result(outcome) for outcome in outcomes]

    def _submit(self, challenge_code: str, candidate: FlagCandidate, *,
                worker_artifacts: Iterable[str] = (),
                worker_id: str = "", defer: bool = False,
                before_submit=None
                ) -> VerificationResult:
        code = str(challenge_code or "").strip()
        challenge = self.board.get_challenge(code)
        if challenge is None:
            return self._result(VERIFY_INVALID, code, "unknown challenge",
                                candidate=candidate)
        if challenge.status in TERMINAL_CHALLENGE_STATUSES:
            return self._result(
                VERIFY_INVALID, code, "challenge is terminal and cannot accept flags",
                candidate=candidate, challenge=challenge,
                error_category="terminal_challenge", terminal=True)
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

        worker_note = worker_id or candidate.source_call_id or "router"
        outcome = self.coordinator.submit_candidate(
            code, question_id, flag, evidence_ref=str(candidate.evidence_ref or ""),
            source_worker=worker_note, dispatch=not defer,
            before_submit=before_submit)
        return self._coordinated_result(outcome, candidate=candidate, flag=flag)

    def _coordinated_result(self, outcome: CoordinatedSubmission,
                            candidate: FlagCandidate | None = None,
                            flag: str = "") -> VerificationResult:
        status = {
            "accepted": VERIFY_CORRECT,
            "duplicate": VERIFY_DUPLICATE,
            "wrong": VERIFY_WRONG,
            "invalid": VERIFY_INVALID,
            "retryable": VERIFY_RETRYABLE,
            "unknown": VERIFY_UNKNOWN,
            "not_configured": VERIFY_UNCONFIRMED,
            "auth_error": VERIFY_AUTH_ERROR,
            "task_finished": VERIFY_TASK_FINISHED,
            "protocol_error": VERIFY_PROTOCOL_ERROR,
            "configuration_error": VERIFY_PROTOCOL_ERROR,
            "retry_exhausted": VERIFY_RETRY_EXHAUSTED,
            "unattributed": VERIFY_UNATTRIBUTED,
            "terminal_challenge": VERIFY_PLATFORM_ERROR,
        }.get(outcome.status, VERIFY_PLATFORM_ERROR)
        challenge = self.board.get_challenge(outcome.challenge_code)
        return self._result(
            status, outcome.challenge_code, outcome.reason, flag=flag,
            question_id=outcome.question_id, candidate=candidate,
            challenge=challenge, solved=outcome.solved,
            retryable=outcome.retryable, receipt=outcome.receipt,
            error_category=outcome.error_category,
            request_fingerprint=outcome.request_fingerprint,
            submission_id=outcome.submission_id,
            source_worker=outcome.source_worker,
            terminal=status not in {VERIFY_RETRYABLE, VERIFY_UNKNOWN,
                                    VERIFY_UNCONFIRMED})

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

    @staticmethod
    def _result(status: str, code: str, reason: str, *,
                candidate: FlagCandidate | None = None,
                challenge=None, flag: str = "", question_id: str = "",
                solved: bool = False, retryable: bool = False,
                receipt: Mapping[str, Any] | None = None,
                error_category: str = "", request_fingerprint: str = "",
                submission_id: str = "", source_worker: str = "",
                terminal: bool = False) -> VerificationResult:
        if candidate is not None:
            flag = flag or str(candidate.value or "").strip()
            question_id = question_id or str(candidate.question_id or "").strip()
        return VerificationResult(
            status=status, challenge_code=code, reason=reason, flag=flag,
            question_id=question_id,
            correct_flags=int(getattr(challenge, "correct_flags", 0) or 0),
            flag_count=int(getattr(challenge, "flag_count", 0) or 0),
            solved=bool(solved), retryable=bool(retryable),
            receipt=dict(receipt or {}), error_category=error_category,
            request_fingerprint=request_fingerprint,
            submission_id=submission_id, source_worker=source_worker,
            terminal=bool(terminal))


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
    "VERIFY_RETRYABLE", "VERIFY_UNKNOWN", "VERIFY_AUTH_ERROR",
    "VERIFY_PROTOCOL_ERROR", "VERIFY_RETRY_EXHAUSTED", "VerificationResult",
    "VERIFY_UNATTRIBUTED",
]
