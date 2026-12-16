"""Router-owned, durable coordination for CTF flag submissions.

Adapters translate platform behavior into this module's small status contract.
The coordinator never interprets platform response fields and never logs raw
adapter output or exception text.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import hashlib
import json
import math
import os
import re
import subprocess
import threading
import time
import unicodedata
from types import MappingProxyType
from typing import Any, Callable, Mapping, Protocol, Sequence
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from adapters.ctf.ctf_router.board import RouterBoard
from adapters.ctf.ctf_router.contracts import (
    BoardError, TERMINAL_CHALLENGE_STATUSES,
)

PROTOCOL_VERSION = 1
MAX_ATTEMPTS = 4
RETRY_BASE_SECONDS = 5.0
MAX_BACKOFF_SECONDS = 300.0
MAX_RETRY_AFTER_SECONDS = 3600.0
UNKNOWN_RECONCILE_SECONDS = 30.0
AUTHORITATIVE_QID_RECONCILE_GRACE_SECONDS = 10.0
MIN_AUTHORITATIVE_QID_RECONCILE_CHECKS = 2
CLAIM_LEASE_SECONDS = 90.0
EXTERNAL_COMMAND_TIMEOUT_SECONDS = 30.0
EXTERNAL_OUTPUT_LIMIT_BYTES = 64 * 1024


class SubmissionStatus(str, Enum):
    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"
    WRONG = "wrong"
    INVALID = "invalid"
    RETRYABLE = "retryable"
    UNKNOWN = "unknown"
    AUTH_ERROR = "auth_error"
    TASK_FINISHED = "task_finished"
    PROTOCOL_ERROR = "protocol_error"
    CONFIGURATION_ERROR = "configuration_error"
    UNATTRIBUTED = "unattributed"


class QuestionBaselineState(str, Enum):
    PRESENT = "present"
    ABSENT = "absent"
    UNKNOWN = "unknown"


def _valid_baseline_question_state(value: Any) -> bool:
    return (isinstance(value, QuestionBaselineState)
            or (isinstance(value, str)
                and value in {item.value for item in QuestionBaselineState}))


def _valid_baseline_fields(question_state: Any, correct_flags: Any) -> bool:
    return (_valid_baseline_question_state(question_state)
            and isinstance(correct_flags, int)
            and not isinstance(correct_flags, bool)
            and correct_flags >= 0)


class ReconciliationStatus(str, Enum):
    ACCEPTED = "accepted"
    NOT_ACCEPTED = "not_accepted"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class SubmissionRequest:
    challenge_code: str
    question_id: str
    flag: str
    request_fingerprint: str
    baseline_question_state: str = QuestionBaselineState.UNKNOWN.value
    baseline_correct_flags: int = 0


@dataclass(frozen=True)
class SubmissionBaseline:
    question_state: QuestionBaselineState = QuestionBaselineState.UNKNOWN
    correct_flags: int = 0
    _fields_valid: bool = field(default=True, init=False, repr=False,
                                 compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "_fields_valid",
            _valid_baseline_fields(self.question_state, self.correct_flags))
        if not isinstance(self.question_state, QuestionBaselineState):
            try:
                state = QuestionBaselineState(str(self.question_state))
            except (TypeError, ValueError):
                state = QuestionBaselineState.UNKNOWN
            object.__setattr__(self, "question_state", state)
        object.__setattr__(self, "correct_flags", _safe_int(self.correct_flags))


@dataclass(frozen=True)
class SubmissionResult:
    status: SubmissionStatus
    error_category: str = ""
    retry_after: float | None = None
    receipt: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        status = self.status
        if not isinstance(status, SubmissionStatus):
            object.__setattr__(self, "status", SubmissionStatus(str(status)))
        category = str(self.error_category or "")
        if category not in _ERROR_CATEGORIES:
            category = "adapter_error" if category else ""
        object.__setattr__(self, "error_category", category)
        object.__setattr__(self, "retry_after", _finite_delay(self.retry_after))
        object.__setattr__(self, "receipt", MappingProxyType(_safe_receipt(self.receipt)))


@dataclass(frozen=True)
class ReconciliationResult:
    status: ReconciliationStatus
    error_category: str = ""
    receipt: Mapping[str, Any] = field(default_factory=dict)
    question_state: QuestionBaselineState = QuestionBaselineState.UNKNOWN

    def __post_init__(self) -> None:
        if not isinstance(self.status, ReconciliationStatus):
            object.__setattr__(
                self, "status", ReconciliationStatus(str(self.status)))
        category = str(self.error_category or "")
        if category not in _ERROR_CATEGORIES:
            category = "adapter_error" if category else ""
        object.__setattr__(self, "error_category", category)
        object.__setattr__(self, "receipt", MappingProxyType(_safe_receipt(self.receipt)))
        if not isinstance(self.question_state, QuestionBaselineState):
            try:
                state = QuestionBaselineState(str(self.question_state))
            except ValueError:
                state = QuestionBaselineState.UNKNOWN
            object.__setattr__(self, "question_state", state)


class SubmissionAdapter(Protocol):
    def submit(self, request: SubmissionRequest) -> SubmissionResult: ...

    def reconcile(self, request: SubmissionRequest,
                  baseline_correct_flags: int) -> ReconciliationResult: ...

    def submission_baseline(self,
                            request: SubmissionRequest) -> SubmissionBaseline: ...


@dataclass(frozen=True)
class CoordinatedSubmission:
    status: str
    challenge_code: str
    question_id: str
    request_fingerprint: str
    submission_id: str = ""
    error_category: str = ""
    retryable: bool = False
    reason: str = ""
    receipt: Mapping[str, Any] = field(default_factory=dict)
    correct_flags: int = 0
    flag_count: int = 0
    solved: bool = False
    source_worker: str = ""

    @property
    def accepted(self) -> bool:
        return self.status in {SubmissionStatus.ACCEPTED.value,
                               SubmissionStatus.DUPLICATE.value,
                               "accepted"}


class CallbackSubmissionAdapter:
    """Small programmatic adapter for an application-owned callback."""

    def __init__(self, submit: Callable[[SubmissionRequest], SubmissionResult],
                 reconcile: Callable[[SubmissionRequest, int], ReconciliationResult]
                 | None = None,
                 baseline: Callable[[SubmissionRequest], SubmissionBaseline]
                 | None = None):
        self._submit = submit
        self._reconcile = reconcile
        self._baseline = baseline

    def submit(self, request: SubmissionRequest) -> SubmissionResult:
        try:
            result = self._submit(request)
            return result if isinstance(result, SubmissionResult) else SubmissionResult(
                SubmissionStatus.UNKNOWN, "invalid_adapter_result")
        except Exception:
            return SubmissionResult(SubmissionStatus.UNKNOWN, "adapter_error")

    def reconcile(self, request: SubmissionRequest,
                  baseline_correct_flags: int) -> ReconciliationResult:
        if self._reconcile is None:
            return ReconciliationResult(ReconciliationStatus.UNKNOWN,
                                        "reconcile_unavailable")
        try:
            result = self._reconcile(request, baseline_correct_flags)
            return (result if isinstance(result, ReconciliationResult)
                    else ReconciliationResult(ReconciliationStatus.UNKNOWN,
                                              "invalid_reconcile_result"))
        except Exception:
            return ReconciliationResult(ReconciliationStatus.UNKNOWN,
                                        "adapter_error")

    def submission_baseline(self,
                            request: SubmissionRequest) -> SubmissionBaseline:
        if self._baseline is None:
            return SubmissionBaseline()
        try:
            result = self._baseline(request)
        except Exception:
            return SubmissionBaseline()
        if (isinstance(result, SubmissionBaseline)
                and result._fields_valid
                and _valid_baseline_fields(
                    result.question_state, result.correct_flags)):
            return result
        return SubmissionBaseline()


class ExternalCommandSubmissionAdapter:
    """Run a configured JSON protocol adapter without a shell or secret argv."""

    def __init__(self, argv: Sequence[str], *,
                 env: Mapping[str, str] | None = None,
                 timeout_seconds: float = EXTERNAL_COMMAND_TIMEOUT_SECONDS,
                 output_limit_bytes: int = EXTERNAL_OUTPUT_LIMIT_BYTES,
                 popen_factory=subprocess.Popen):
        command = tuple(str(part) for part in argv)
        if not command or any(not part for part in command):
            raise ValueError("submission command must be a non-empty argv")
        validate_submission_command_argv(command)
        if os.name == "nt" and _path_suffix(command[0]) in {".bat", ".cmd"}:
            raise ValueError("submission command must not be a batch file")
        self.argv = command
        self.env = dict(_command_environment() if env is None else env)
        self.timeout_seconds = max(0.1, float(timeout_seconds))
        self.output_limit_bytes = max(1, int(output_limit_bytes))
        self._popen = popen_factory

    def submit(self, request: SubmissionRequest) -> SubmissionResult:
        parsed, failure = self._invoke("submit", request, None)
        if failure is not None:
            return failure
        return _parse_submission_result(parsed)

    def submission_baseline(
            self, request: SubmissionRequest) -> SubmissionBaseline:
        try:
            parsed, failure = self._invoke("baseline", request, None)
            if (failure is not None or not isinstance(parsed, Mapping)
                    or type(parsed.get("protocol_version")) is not int
                    or parsed.get("protocol_version") != PROTOCOL_VERSION):
                return SubmissionBaseline()
            question_state = parsed.get("question_state")
            correct_flags = parsed.get("correct_flags")
            if (not isinstance(question_state, str)
                    or not _valid_baseline_fields(
                        question_state, correct_flags)):
                return SubmissionBaseline()
            return SubmissionBaseline(
                QuestionBaselineState(question_state), correct_flags)
        except Exception:
            return SubmissionBaseline()

    def reconcile(self, request: SubmissionRequest,
                  baseline_correct_flags: int) -> ReconciliationResult:
        parsed, failure = self._invoke(
            "reconcile", request, max(0, int(baseline_correct_flags)))
        if failure is not None:
            return ReconciliationResult(ReconciliationStatus.UNKNOWN,
                                        failure.error_category)
        if not isinstance(parsed, Mapping) or parsed.get("protocol_version") != PROTOCOL_VERSION:
            return ReconciliationResult(ReconciliationStatus.UNKNOWN,
                                        "invalid_adapter_output")
        try:
            status = ReconciliationStatus(str(parsed.get("status") or "unknown"))
        except ValueError:
            status = ReconciliationStatus.UNKNOWN
        return ReconciliationResult(
            status, _safe_category(parsed.get("error_category")),
            _safe_receipt(parsed.get("receipt")),
            QuestionBaselineState(str(
                parsed.get("question_state") or "unknown"))
            if str(parsed.get("question_state") or "unknown") in {
                item.value for item in QuestionBaselineState}
            else QuestionBaselineState.UNKNOWN)

    def _invoke(self, action: str, request: SubmissionRequest,
                baseline: int | None) -> tuple[Any, SubmissionResult | None]:
        payload: dict[str, Any] = {
            "protocol_version": PROTOCOL_VERSION,
            "action": action,
            "challenge_code": request.challenge_code,
            "question_id": request.question_id,
            "flag": request.flag,
            "baseline_question_state": request.baseline_question_state,
            "baseline_correct_flags": request.baseline_correct_flags,
        }
        if baseline is not None:
            payload["baseline_correct_flags"] = baseline
        try:
            process = self._popen(
                self.argv, shell=False, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=dict(self.env), bufsize=0)
        except OSError:
            return None, SubmissionResult(
                SubmissionStatus.RETRYABLE, "command_start_failed")
        output = bytearray()
        output_lock = threading.Lock()
        overflow = threading.Event()
        write_failed = threading.Event()

        input_bytes = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        def drain_stdout() -> None:
            stream = process.stdout
            if stream is None:
                return
            while True:
                try:
                    chunk = stream.read(4096)
                except (OSError, ValueError):
                    return
                if not chunk:
                    return
                with output_lock:
                    remaining = self.output_limit_bytes + 1 - len(output)
                    if remaining > 0:
                        output.extend(chunk[:remaining])
                    if len(chunk) > remaining or len(output) > self.output_limit_bytes:
                        overflow.set()

        def write_stdin() -> None:
            stream = process.stdin
            if stream is None:
                write_failed.set()
                return
            try:
                view = memoryview(input_bytes)
                while view:
                    written = stream.write(view[:8192])
                    if not written:
                        raise BrokenPipeError
                    view = view[written:]
            except (BrokenPipeError, OSError):
                write_failed.set()
            finally:
                try:
                    stream.close()
                except (OSError, ValueError):
                    write_failed.set()

        reader = threading.Thread(target=drain_stdout, daemon=True)
        writer = threading.Thread(target=write_stdin, daemon=True)
        deadline = time.monotonic() + self.timeout_seconds
        reader.start()
        writer.start()
        timed_out = False
        try:
            while True:
                if overflow.is_set():
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    process.wait(timeout=min(remaining, 0.05))
                    break
                except subprocess.TimeoutExpired:
                    continue
        except (OSError, ValueError):
            write_failed.set()
        if timed_out or overflow.is_set() or process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.wait()
            except OSError:
                pass
        if timed_out or overflow.is_set() or write_failed.is_set():
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except (OSError, ValueError):
                        pass
        remaining = max(0.0, deadline - time.monotonic())
        writer.join(timeout=remaining)
        reader.join(timeout=max(0.0, deadline - time.monotonic()))
        if writer.is_alive() or reader.is_alive():
            timed_out = True
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.wait()
            except OSError:
                pass
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except (OSError, ValueError):
                        pass
            writer.join(timeout=1.0)
            reader.join(timeout=1.0)
        if timed_out:
            return None, SubmissionResult(SubmissionStatus.UNKNOWN,
                                          "command_timeout")
        if overflow.is_set():
            return None, SubmissionResult(SubmissionStatus.UNKNOWN,
                                          "output_too_large")
        if write_failed.is_set():
            return None, SubmissionResult(SubmissionStatus.UNKNOWN,
                                          "command_interrupted")
        if process.returncode != 0:
            return None, SubmissionResult(SubmissionStatus.UNKNOWN,
                                          "command_failed")
        try:
            return json.loads(bytes(output).decode("utf-8")), None
        except (UnicodeDecodeError, ValueError):
            return None, SubmissionResult(SubmissionStatus.UNKNOWN,
                                          "invalid_adapter_output")


class SubmissionCoordinator:
    """Durable claim, submit, reconcile, backoff and audit state machine."""

    def __init__(self, board: RouterBoard, adapter: SubmissionAdapter | Any = None,
                 *, platform: Any = None, owner: str | None = None,
                 clock: Callable[[], float] = time.time,
                 max_attempts: int = MAX_ATTEMPTS,
                 retry_base_seconds: float = RETRY_BASE_SECONDS,
                 max_backoff_seconds: float = MAX_BACKOFF_SECONDS,
                 max_retry_after_seconds: float = MAX_RETRY_AFTER_SECONDS,
                 unknown_reconcile_seconds: float = UNKNOWN_RECONCILE_SECONDS,
                 authoritative_qid_grace_seconds: float =
                 AUTHORITATIVE_QID_RECONCILE_GRACE_SECONDS,
                 minimum_qid_reconcile_checks: int =
                 MIN_AUTHORITATIVE_QID_RECONCILE_CHECKS,
                 claim_lease_seconds: float = CLAIM_LEASE_SECONDS):
        self.board = board
        self.adapter = adapter
        self.platform = platform
        self.owner = str(owner or f"router-{uuid4().hex[:12]}")[:120]
        self.clock = clock
        self.max_attempts = max(1, int(max_attempts))
        self.retry_base_seconds = max(0.0, float(retry_base_seconds))
        self.max_backoff_seconds = max(0.0, float(max_backoff_seconds))
        self.max_retry_after_seconds = max(0.0, float(max_retry_after_seconds))
        self.unknown_reconcile_seconds = max(0.0, float(unknown_reconcile_seconds))
        self.authoritative_qid_grace_seconds = max(
            0.0, float(authoritative_qid_grace_seconds))
        self.minimum_qid_reconcile_checks = max(
            1, int(minimum_qid_reconcile_checks))
        self.claim_lease_seconds = max(1.0, float(claim_lease_seconds))

    def submit_candidate(self, challenge_code: str, question_id: str,
                         value: str, *, evidence_ref: str = "",
                         source_worker: str = "",
                         dispatch: bool = True,
                         before_submit: Callable[[SubmissionRequest],
                                                 tuple[bool, Callable[[], Any] | None]]
                         | None = None) -> CoordinatedSubmission:
        code, qid, flag = str(challenge_code).strip(), str(question_id or "flag").strip(), str(value).strip()
        fingerprint = request_fingerprint(code, qid, flag)
        challenge = self.board.get_challenge(code)
        baseline = int(challenge.correct_flags) if challenge is not None else 0
        row = self.board.create_flag_submission(
            code, qid, flag, fingerprint, evidence_ref=evidence_ref,
            source_worker=source_worker, baseline_correct_flags=baseline,
            status="ready" if self.adapter is not None else "recorded",
            now=self.clock())
        if self.adapter is None:
            if row["status"] == "recorded":
                return self._outcome(row, "not_configured", "",
                                     "submission transport is not configured")
            return self._outcome(row)
        if not dispatch:
            if row["status"] in {"accepted", "wrong", "invalid", "auth_error",
                                  "task_finished", "protocol_error",
                                  "configuration_error", "exhausted",
                                  "unattributed"}:
                return self._outcome(row)
            return self._outcome(
                row, "retryable", "submission_slot_busy",
                "candidate is queued until a submission slot is available")
        return self._advance(row["submission_id"], before_submit=before_submit)

    def recover(self, challenge_codes: set[str] | None = None, *,
                exclude_submission_ids: set[str] | None = None,
                before_submit: Callable[[SubmissionRequest],
                                        tuple[bool, Callable[[], Any] | None]]
                | None = None
                ) -> list[CoordinatedSubmission]:
        rows = self.board.pending_flag_submissions(
            challenge_codes, now=self.clock())
        results = []
        excluded = exclude_submission_ids or set()
        for row in rows:
            if str(row["submission_id"]) in excluded:
                continue
            if self.adapter is None:
                continue
            try:
                outcome = self._advance(
                    row["submission_id"], before_submit=before_submit)
                results.append(outcome)
                if outcome.status == SubmissionStatus.TASK_FINISHED.value:
                    break
            except Exception:
                # A failed row remains claimed or unchanged. In particular, a
                # board error is never rewritten as a retryable submission.
                continue
        return results

    def _advance(self, submission_id: str, *,
                 before_submit: Callable[[SubmissionRequest],
                                         tuple[bool, Callable[[], Any] | None]]
                 | None = None) -> CoordinatedSubmission:
        now = float(self.clock())
        existing = self.board.flag_submission(submission_id)
        if (existing is not None and self._challenge_is_terminal(
                str(existing.get("challenge_code") or ""))):
            return self._outcome(
                existing, "unattributed", "terminal_challenge",
                "challenge became terminal before the submission claim")
        try:
            claim = self.board.claim_flag_submission(
                submission_id, self.owner, now=now,
                lease_seconds=self.claim_lease_seconds,
                max_attempts=self.max_attempts,
                unknown_wait=self.unknown_reconcile_seconds,
                activate_recorded=self.adapter is not None)
        except BoardError:
            row = self.board.flag_submission(submission_id) or {}
            if (row and self._challenge_is_terminal(
                    str(row.get("challenge_code") or ""))):
                return self._outcome(
                    row, "unattributed", "terminal_challenge",
                    "challenge became terminal before the submission claim")
            raise
        row = claim.get("submission") or self.board.flag_submission(submission_id)
        if row is None:
            return self._outcome({}, "configuration_error", "ledger_missing",
                                 "submission ledger entry is missing")
        if claim.get("claimed") and self._challenge_is_terminal(
                str(row.get("challenge_code") or "")):
            return self._finish_submit(
                claim, row, SubmissionResult(
                    SubmissionStatus.UNATTRIBUTED, "terminal_challenge"))
        if not claim.get("claimed"):
            reason = str(claim.get("reason") or "")
            if reason == "exhausted":
                return self._outcome(row, "retry_exhausted", "max_attempts",
                                     "submission retry limit reached")
            if reason == "backoff":
                return self._outcome(
                    row,
                    "unknown" if row.get("status") == "unknown" else "retryable",
                    str(row.get("error_category") or ""),
                    "submission is waiting for its retry time")
            if reason == "challenge_uncertain":
                return self._outcome(
                    row, "retryable", "challenge_uncertain",
                    "another question on this challenge has an uncertain outcome")
            if reason in {"claimed", "in_flight"}:
                return self._outcome(
                    row, "unknown", "submission_claimed",
                    "another Router owns the submission claim")
            return self._outcome(row)
        request = SubmissionRequest(
            str(row["challenge_code"]), str(row["question_id"]),
            str(row["value"]), str(row["request_fingerprint"]),
            str(row.get("baseline_question_state") or "unknown"),
            _safe_int(row.get("baseline_correct_flags")))
        action = str(claim["action"])
        if action == "submit":
            baseline = self._submission_baseline(request, row)
            request = SubmissionRequest(
                request.challenge_code, request.question_id, request.flag,
                request.request_fingerprint, baseline.question_state.value,
                baseline.correct_flags)
            saved_baseline = self.board.update_flag_submission_baseline(
                row["submission_id"], claim["claim_token"], claim["attempt_id"],
                question_state=baseline.question_state.value,
                correct_flags=baseline.correct_flags, now=float(self.clock()))
            if not saved_baseline:
                saved = self.board.flag_submission(row["submission_id"]) or row
                return self._outcome(saved, "unknown", "submission_claimed",
                                     "submission claim changed before dispatch")
            if self._challenge_is_terminal(request.challenge_code):
                return self._finish_submit(
                    claim, row, SubmissionResult(
                        SubmissionStatus.UNATTRIBUTED,
                        "terminal_challenge"))
            if baseline.question_state == QuestionBaselineState.PRESENT:
                return self._finish_submit(
                    claim, row, SubmissionResult(
                        SubmissionStatus.UNATTRIBUTED,
                        "question_previously_solved"))
            cleanup = None
            ready = True
            if before_submit is not None:
                ready, cleanup = before_submit(request)
            try:
                if self._challenge_is_terminal(request.challenge_code):
                    result = SubmissionResult(
                        SubmissionStatus.UNATTRIBUTED,
                        "terminal_challenge")
                elif ready:
                    result = self._submit(request)
                else:
                    result = SubmissionResult(
                        SubmissionStatus.RETRYABLE,
                        "submission_instance_unavailable")
            finally:
                if callable(cleanup):
                    try:
                        cleanup()
                    except Exception:
                        pass
            return self._finish_submit(claim, row, result)
        request = SubmissionRequest(
            request.challenge_code, request.question_id, request.flag,
            request.request_fingerprint,
            str(row.get("baseline_question_state") or "unknown"),
            _safe_int(row.get("baseline_correct_flags")))
        if self._challenge_is_terminal(request.challenge_code):
            return self._finish_submit(
                claim, row, SubmissionResult(
                    SubmissionStatus.UNATTRIBUTED, "terminal_challenge"))
        reconciliation = self._reconcile(
            request, int(row.get("baseline_correct_flags") or 0))
        return self._finish_reconcile(claim, row, reconciliation)

    def _challenge_is_terminal(self, challenge_code: str) -> bool:
        """Treat only a missing or terminal challenge as unavailable."""
        challenge = self.board.get_challenge(challenge_code)
        return (challenge is None
                or challenge.status in TERMINAL_CHALLENGE_STATUSES)

    def _submission_baseline(self, request: SubmissionRequest,
                             row: Mapping[str, Any]) -> SubmissionBaseline:
        def unknown() -> SubmissionBaseline:
            return SubmissionBaseline(
                QuestionBaselineState.UNKNOWN,
                _safe_int(row.get("baseline_correct_flags")))

        method = getattr(self.adapter, "submission_baseline", None)
        if not callable(method):
            method = getattr(self.platform, "submission_baseline", None)
        if not callable(method):
            return unknown()
        try:
            value = method(request)
        except Exception:
            return unknown()
        if isinstance(value, SubmissionBaseline):
            if (value._fields_valid and _valid_baseline_fields(
                    value.question_state, value.correct_flags)):
                return value
            return unknown()
        if isinstance(value, Mapping):
            try:
                question_state = value["question_state"]
                correct_flags = value["correct_flags"]
            except Exception:
                return unknown()
            if not _valid_baseline_fields(question_state, correct_flags):
                return unknown()
            return SubmissionBaseline(question_state, correct_flags)
        return unknown()

    def _submit(self, request: SubmissionRequest) -> SubmissionResult:
        try:
            method = getattr(self.adapter, "submit_normalized", None)
            if not callable(method):
                method = getattr(self.adapter, "submit", None)
            raw = method(request) if callable(method) else self.adapter(request)
            if isinstance(raw, SubmissionResult):
                return raw
            return SubmissionResult(SubmissionStatus.UNKNOWN,
                                    "invalid_adapter_result")
        except Exception:
            return SubmissionResult(SubmissionStatus.UNKNOWN, "adapter_error")

    def _reconcile(self, request: SubmissionRequest,
                   baseline: int) -> ReconciliationResult:
        method = getattr(self.adapter, "reconcile", None)
        if callable(method):
            try:
                result = method(request, baseline)
                if isinstance(result, ReconciliationResult):
                    return result
                return ReconciliationResult(ReconciliationStatus.UNKNOWN,
                                            "invalid_reconcile_result")
            except Exception:
                return ReconciliationResult(ReconciliationStatus.UNKNOWN,
                                            "adapter_error")
        list_challenges = getattr(self.platform, "list_challenges", None)
        if not callable(list_challenges):
            return ReconciliationResult(ReconciliationStatus.UNKNOWN,
                                        "reconcile_unavailable")
        try:
            challenges = list_challenges()
        except Exception:
            return ReconciliationResult(ReconciliationStatus.UNKNOWN,
                                        "platform_list_failed")
        challenge = next((item for item in challenges
                          if str(getattr(item, "code", "")) == request.challenge_code), None)
        if challenge is None:
            return ReconciliationResult(ReconciliationStatus.UNKNOWN,
                                        "challenge_missing")
        current = _safe_int(getattr(challenge, "correct_flags", 0))
        flag_count = _safe_int(getattr(challenge, "flag_count", 0))
        receipt = {"status": "unknown", "accepted": False,
                   "correct_flags": current, "flag_count": flag_count}
        if (flag_count == 1 and current > baseline
                and request.baseline_question_state ==
                QuestionBaselineState.ABSENT.value):
            return ReconciliationResult(
                ReconciliationStatus.ACCEPTED,
                receipt={"status": "accepted", "accepted": True,
                         "correct_flags": current,
                         "flag_count": flag_count},
                question_state=QuestionBaselineState.PRESENT)
        if flag_count == 1 and request.baseline_question_state == "absent":
            return ReconciliationResult(
                ReconciliationStatus.UNKNOWN, "question_unattributed", receipt,
                QuestionBaselineState.ABSENT)
        return ReconciliationResult(
            ReconciliationStatus.UNKNOWN, "question_unattributed", receipt)

    def _finish_submit(self, claim: Mapping[str, Any], row: Mapping[str, Any],
                       result: SubmissionResult) -> CoordinatedSubmission:
        now = float(self.clock())
        status = result.status.value
        next_retry = None
        if result.status == SubmissionStatus.DUPLICATE:
            ledger_status, result_status = "accepted", "duplicate"
        elif result.status == SubmissionStatus.ACCEPTED:
            ledger_status, result_status = "accepted", "correct"
        elif result.status in {SubmissionStatus.WRONG, SubmissionStatus.INVALID,
                              SubmissionStatus.AUTH_ERROR, SubmissionStatus.TASK_FINISHED,
                              SubmissionStatus.PROTOCOL_ERROR,
                              SubmissionStatus.CONFIGURATION_ERROR}:
            ledger_status, result_status = status, status
        elif result.status == SubmissionStatus.UNATTRIBUTED:
            ledger_status, result_status = "unattributed", "unattributed"
        elif result.status == SubmissionStatus.RETRYABLE:
            ledger_status, result_status = "retryable", "retryable"
            attempts = int(row.get("attempt_count") or 0)
            if (attempts >= self.max_attempts
                    and result.error_category not in {
                        "submission_instance_unavailable",
                        "question_previously_solved",
                        "command_start_failed"}):
                ledger_status = "exhausted"
                result_status = "retryable"
            else:
                delay = self._backoff(attempts, result.retry_after)
                next_retry = now + delay
        else:
            ledger_status, result_status = "unknown", "unknown"
            next_retry = now + self.unknown_reconcile_seconds
        self.board.finish_flag_submission(
            row["submission_id"], claim["claim_token"], claim["attempt_id"],
            status=ledger_status, result_status=result_status,
            error_category=("max_attempts" if ledger_status == "exhausted"
                            else result.error_category),
            receipt=result.receipt,
            retry_after=result.retry_after, next_retry_at=next_retry, now=now)
        saved = self.board.flag_submission(row["submission_id"]) or dict(row)
        return self._outcome(saved)

    def _finish_reconcile(self, claim: Mapping[str, Any], row: Mapping[str, Any],
                          result: ReconciliationResult) -> CoordinatedSubmission:
        now = float(self.clock())
        checks = _safe_int(row.get("reconcile_checks"))
        started_at = row.get("reconcile_started_at")
        question_state = result.question_state
        baseline_absent = (row.get("baseline_question_state") ==
                           QuestionBaselineState.ABSENT.value)
        attributed_acceptance = (
            baseline_absent
            and result.status == ReconciliationStatus.ACCEPTED
            and question_state == QuestionBaselineState.PRESENT)
        fail_closed = (
            not baseline_absent
            or ((result.status == ReconciliationStatus.ACCEPTED
                 or question_state == QuestionBaselineState.PRESENT)
                and not attributed_acceptance))
        receipt = result.receipt
        if fail_closed:
            status, result_status = "unknown", "unknown"
            next_retry = now + self.unknown_reconcile_seconds
            checks = 0
            started_at = None
            question_state = QuestionBaselineState.UNKNOWN
            error_category = "question_unattributed"
            receipt = {"status": "unknown", "accepted": False}
        elif attributed_acceptance:
            status, result_status, next_retry = "accepted", "correct", None
        elif question_state == QuestionBaselineState.ABSENT:
            checks += 1
            if started_at is None:
                started_at = now
            enough_checks = checks >= self.minimum_qid_reconcile_checks
            enough_time = (now - float(started_at)
                           >= self.authoritative_qid_grace_seconds)
            if enough_checks and enough_time:
                attempts = int(row.get("attempt_count") or 0)
                if attempts >= self.max_attempts:
                    status, result_status, next_retry = "exhausted", "retryable", None
                else:
                    status, result_status = "retryable", "retryable"
                    next_retry = now + self._backoff(attempts, None)
            else:
                status, result_status = "unknown", "unknown"
                next_retry = max(
                    now + max(1.0, self.unknown_reconcile_seconds),
                    float(started_at) + self.authoritative_qid_grace_seconds)
        elif result.status == ReconciliationStatus.NOT_ACCEPTED:
            attempts = int(row.get("attempt_count") or 0)
            if attempts >= self.max_attempts:
                status, result_status, next_retry = "exhausted", "retryable", None
            else:
                status, result_status = "retryable", "retryable"
                next_retry = now + self._backoff(attempts, None)
        else:
            status, result_status = "unknown", "unknown"
            next_retry = now + self.unknown_reconcile_seconds
            checks = 0
            started_at = None
        if not fail_closed:
            error_category = (
                result.error_category or
                ("confirmed_not_accepted"
                 if (result.status == ReconciliationStatus.NOT_ACCEPTED
                     or (question_state == QuestionBaselineState.ABSENT
                         and status == "retryable"))
                 else ""))
        self.board.finish_flag_submission(
            row["submission_id"], claim["claim_token"], claim["attempt_id"],
            status=status, result_status=result_status,
            error_category=error_category,
            receipt=receipt, next_retry_at=next_retry, now=now,
            reconcile_question_state=question_state.value,
            reconcile_checks=checks, reconcile_started_at=started_at,
            last_reconcile_at=now)
        saved = self.board.flag_submission(row["submission_id"]) or dict(row)
        return self._outcome(saved)

    def _backoff(self, attempt_count: int, retry_after: float | None) -> float:
        exponent = max(0, min(int(attempt_count) - 1, 16))
        delay = min(self.max_backoff_seconds,
                    self.retry_base_seconds * (2 ** exponent))
        if retry_after is not None:
            delay = max(delay, min(float(retry_after), self.max_retry_after_seconds))
        return max(0.0, delay)

    def _outcome(self, row: Mapping[str, Any], status: str = "",
                 error_category: str = "", reason: str = "") -> CoordinatedSubmission:
        ledger_status = str(row.get("status") or "")
        result_status = str(row.get("result_status") or "")
        resolved = status or ledger_status
        if resolved == "accepted":
            resolved = (SubmissionStatus.DUPLICATE.value
                        if result_status == "duplicate"
                        else SubmissionStatus.ACCEPTED.value)
        if resolved == "recorded":
            resolved = "not_configured"
        if resolved == "exhausted":
            resolved = "retry_exhausted"
        if resolved == "in_flight":
            resolved = "unknown"
        if not error_category:
            error_category = str(row.get("error_category") or "")
        if not reason:
            reason = _reason_for(resolved, error_category)
        code = str(row.get("challenge_code") or "")
        challenge = self.board.get_challenge(code) if code else None
        return CoordinatedSubmission(
            status=resolved, challenge_code=code,
            question_id=str(row.get("question_id") or ""),
            request_fingerprint=str(row.get("request_fingerprint") or ""),
            submission_id=str(row.get("submission_id") or ""),
            error_category=_safe_category(error_category),
            retryable=resolved in {"retryable", "unknown"},
            reason=reason,
            receipt=MappingProxyType(_safe_receipt(row.get("receipt"))),
            correct_flags=(challenge.correct_flags if challenge else 0),
            flag_count=(challenge.flag_count if challenge else 0),
            solved=bool(challenge and challenge.status == "solved"),
            source_worker=str(row.get("source_worker") or ""))


def request_fingerprint(challenge_code: str, question_id: str, value: str) -> str:
    payload = json.dumps(
        [str(challenge_code).strip(), str(question_id or "flag").strip(),
         str(value).strip()], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8", "replace")).hexdigest()


_CREDENTIAL_VALUE_RE = re.compile(
    r"(?i)(?:bearer\s+\S+|(?:proxy-)?authorization\s*[:=]|cookie\s*[:=]|"
    r"(?:access[_-]?token|refresh[_-]?token|token|password|secret|"
    r"api[_-]?key|access[_-]?key|credential|username|client[_-]?secret)"
    r"\s*[\"']?\s*[:=]\s*[\"']?\S+)")
_CREDENTIAL_LONG_OPTIONS = frozenset({
    "--token", "--access-token", "--api-token", "--password",
    "--secret", "--client-secret", "--api-key", "--api_key",
    "--access-key", "--authorization", "--cookie", "--cookie-jar",
    "--auth", "--bearer", "--user", "--username", "--proxy-user",
    "--oauth2-bearer", "--pass", "--proxy-pass", "--proxy-password",
    "--netrc", "--netrc-optional", "--netrc-file", "--config",
})
_HEADER_OPTIONS = frozenset({"--header", "--proxy-header"})
_SENSITIVE_HEADER_NAMES = frozenset({
    "authorization", "proxy-authorization", "cookie", "set-cookie",
    "api-key", "x-api-key", "x-auth-token", "x-access-token",
})
_SENSITIVE_HEADER_RE = re.compile(
    r"(?i)^\s*(authorization|proxy-authorization|cookie|set-cookie|"
    r"api-key|x-api-key|x-auth-token|x-access-token)\s*(?::|$)")
_NO_VALUE_SHORT_OPTIONS = frozenset("#-012346fgiIkLsvS")
_ABSOLUTE_URI_RE = re.compile(r"(?i)[a-z][a-z0-9+.-]*://[^\s\"'<>]*")
_RELATIVE_URI_RE = re.compile(r"(?<!:)//[^\s\"'<>]*")
_MALFORMED_HTTP_URI_RE = re.compile(
    r"(?i)\b(?:https?|ftp|ftps|ws|wss):(?!(?://))")


def _decoded_argv_variants(value: str) -> tuple[str, ...]:
    """Inspect normalized and repeatedly percent-decoded argv spellings."""
    current = unicodedata.normalize("NFKC", value)
    variants = [current]
    for _ in range(16):
        try:
            decoded = unicodedata.normalize(
                "NFKC", unquote(current, errors="strict"))
        except (UnicodeError, ValueError):
            raise ValueError(
                "submission command argv contains malformed encoding") from None
        if decoded == current:
            break
        current = decoded
        if current not in variants:
            variants.append(current)
    else:
        raise ValueError("submission command argv contains excessive encoding")
    return tuple(variants)


def _short_credential_option(value: str) -> tuple[str, str] | None:
    """Find credential short options and inspect attached curl -H headers."""
    if not value.startswith("-") or value.startswith("--") or len(value) < 2:
        return None
    body = value[1:]
    for index, option in enumerate(body):
        if option not in _NO_VALUE_SHORT_OPTIONS:
            if option in {"u", "U", "b", "n", "K"}:
                return "credential", ""
            if option == "H":
                return "header", body[index + 1:]
            return None
    return None


def _header_contains_credentials(value: str) -> bool:
    header = value.strip()
    if header.lstrip("= ").startswith("@"):
        return True
    if (_SENSITIVE_HEADER_RE.match(header)
            or _CREDENTIAL_VALUE_RE.search(header)):
        return True
    name = header.split(":", 1)[0].strip().casefold()
    return name in _SENSITIVE_HEADER_NAMES


def _validate_submission_uri_text(value: str) -> None:
    if _MALFORMED_HTTP_URI_RE.search(value):
        raise ValueError("submission command argv contains a malformed URI")
    absolute = tuple(_ABSOLUTE_URI_RE.finditer(value))
    if "://" in value and not absolute:
        raise ValueError("submission command argv contains a malformed URI")
    matches = [(match.group(0), True) for match in absolute]
    matches.extend((match.group(0), False)
                   for match in _RELATIVE_URI_RE.finditer(value))
    for uri, is_absolute in matches:
        try:
            parsed = urlsplit(uri)
            # These properties can raise ValueError for malformed hosts/ports.
            _ = parsed.port
            host = parsed.hostname
            username = parsed.username
            password = parsed.password
        except Exception:
            raise ValueError(
                "submission command argv contains a malformed URI") from None
        if (not parsed.netloc or not host
                or any(char in parsed.netloc for char in "\\|{}^`")):
            raise ValueError("submission command argv contains a malformed URI")
        if is_absolute and not parsed.scheme:
            raise ValueError("submission command argv contains a malformed URI")
        if ("@" in parsed.netloc or username is not None or password is not None):
            raise ValueError(
                "submission command argv must not contain URL userinfo")


def validate_submission_command_argv(argv: Sequence[str]) -> None:
    """Fail closed on credential options, obfuscated secrets, and bad URIs."""
    for index, argument in enumerate(argv):
        variants = _decoded_argv_variants(str(argument))
        for scanned in variants:
            option = unicodedata.normalize("NFKC", scanned).strip().casefold()
            if option.startswith("--"):
                long_option, separator, attached = option.partition("=")
            else:
                long_option, separator, attached = "", "", ""
            if _CREDENTIAL_VALUE_RE.search(scanned):
                raise ValueError(
                    "submission command argv must not contain credentials")
            if long_option in _CREDENTIAL_LONG_OPTIONS:
                raise ValueError(
                    "submission command argv must not contain credentials")
            short_scanned = unicodedata.normalize("NFKC", scanned).strip()
            short_option = _short_credential_option(short_scanned)
            if short_option is not None:
                kind, attached = short_option
                if kind == "credential":
                    raise ValueError(
                        "submission command argv must not contain credentials")
                if attached and _header_contains_credentials(attached):
                    raise ValueError(
                        "submission command argv must not contain credentials")
            if long_option in _HEADER_OPTIONS and separator:
                if _header_contains_credentials(attached):
                    raise ValueError(
                        "submission command argv must not contain credentials")
            elif long_option in _HEADER_OPTIONS or short_scanned == "-H":
                next_values = (() if index + 1 >= len(argv) else
                               _decoded_argv_variants(str(argv[index + 1])))
                if any(_header_contains_credentials(value)
                       for value in next_values):
                    raise ValueError(
                        "submission command argv must not contain credentials")
            _validate_submission_uri_text(scanned)


def _parse_submission_result(value: Any) -> SubmissionResult:
    if not isinstance(value, Mapping) or value.get("protocol_version") != PROTOCOL_VERSION:
        return SubmissionResult(SubmissionStatus.UNKNOWN, "invalid_adapter_output")
    try:
        status = SubmissionStatus(str(value.get("status") or ""))
    except ValueError:
        return SubmissionResult(SubmissionStatus.UNKNOWN, "invalid_adapter_output")
    return SubmissionResult(status, _safe_category(value.get("error_category")),
                           _finite_delay(value.get("retry_after")),
                           _safe_receipt(value.get("receipt")))


_ERROR_CATEGORIES = frozenset({
    "", "rate_limited", "platform_busy", "network_error", "timeout",
    "connection_lost", "interrupted", "command_start_failed", "command_timeout",
    "command_interrupted", "command_failed", "output_too_large",
    "invalid_adapter_output", "invalid_adapter_result", "invalid_reconcile_result",
    "reconcile_unavailable", "platform_list_failed", "challenge_missing",
    "question_unattributed", "stable_fact_conflict", "submission_slot_busy",
    "submission_instance_unavailable", "question_previously_solved",
    "challenge_uncertain", "submission_claimed", "terminal_challenge",
    "ledger_missing", "command_start_failed",
    "confirmed_not_accepted", "authentication", "task_finished", "wrong_answer",
    "invalid_answer", "protocol_error", "configuration_error", "adapter_error",
    "max_attempts",
})
_RECEIPT_KEYS = frozenset({
    "status", "accepted", "duplicate", "correct_flags", "flag_count",
})


def _safe_receipt(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    result: dict[str, Any] = {}
    for key in _RECEIPT_KEYS:
        item = value.get(key)
        if key == "status" and str(item or "") in {
                "correct", "duplicate", "wrong", "invalid", "accepted",
                "retryable", "unknown"}:
            result[key] = str(item)
        elif key in {"accepted", "duplicate"} and isinstance(item, bool):
            result[key] = item
        elif key in {"correct_flags", "flag_count"} and isinstance(item, int) and not isinstance(item, bool):
            result[key] = max(0, min(item, 1_000_000))
    return result


def _safe_category(value: Any) -> str:
    category = str(value or "")
    return category if category in _ERROR_CATEGORIES else "adapter_error"


def _finite_delay(value: Any) -> float | None:
    if value is None:
        return None
    try:
        delay = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return max(0.0, min(delay, MAX_RETRY_AFTER_SECONDS)) if math.isfinite(delay) else None


def _safe_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _reason_for(status: str, error_category: str) -> str:
    fixed = {
        "not_configured": "candidate recorded locally; no submission transport is configured",
        "accepted": "platform accepted the flag",
        "duplicate": "platform already accepted the flag",
        "wrong": "platform rejected the flag",
        "invalid": "platform reported an invalid submission",
        "retryable": "platform returned a retryable submission result",
        "unknown": "submission outcome is unknown and requires reconciliation",
        "auth_error": "platform authentication failed",
        "task_finished": "platform reports the task is finished",
        "protocol_error": "submission adapter protocol failed",
        "configuration_error": "submission adapter configuration failed",
        "retry_exhausted": "submission retry limit reached",
        "unattributed": "question was already solved before this flag could be submitted",
    }
    return fixed.get(status, "submission is pending")


def _path_suffix(value: str) -> str:
    return os.path.splitext(str(value))[1].lower()


def _command_environment() -> dict[str, str]:
    """Default to process launch variables only; callers pass credentials explicitly."""
    allowed = {
        "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP",
        "HOME", "USERPROFILE", "LANG", "LC_ALL", "PYTHONIOENCODING", "PYTHONUTF8",
    }
    return {key: value for key, value in os.environ.items() if key in allowed}


__all__ = [
    "AUTHORITATIVE_QID_RECONCILE_GRACE_SECONDS",
    "MIN_AUTHORITATIVE_QID_RECONCILE_CHECKS", "QuestionBaselineState",
    "SubmissionBaseline", "CLAIM_LEASE_SECONDS", "CallbackSubmissionAdapter",
    "CoordinatedSubmission",
    "EXTERNAL_COMMAND_TIMEOUT_SECONDS", "EXTERNAL_OUTPUT_LIMIT_BYTES",
    "ExternalCommandSubmissionAdapter", "MAX_ATTEMPTS", "MAX_BACKOFF_SECONDS",
    "MAX_RETRY_AFTER_SECONDS", "PROTOCOL_VERSION", "RETRY_BASE_SECONDS",
    "ReconciliationResult", "ReconciliationStatus", "SubmissionAdapter",
    "SubmissionCoordinator", "SubmissionRequest", "SubmissionResult",
    "SubmissionStatus", "UNKNOWN_RECONCILE_SECONDS", "request_fingerprint",
    "validate_submission_command_argv",
]
