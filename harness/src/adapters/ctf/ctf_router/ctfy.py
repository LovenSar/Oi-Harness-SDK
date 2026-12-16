"""Client for the ctfy.io player API.

The router is the only control plane that lists challenges, starts or stops
instances, and submits answers. Workers never receive the platform token.

``http_support`` injects ``Authorization: Bearer <token>`` on every request.
The token never appears in a URL, an exception message, or ``repr``.

Error classification is shared with :mod:`platform` so the supervisor and
verifier observe the same categories for both platform variants.
"""
from __future__ import annotations

import http.client
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit

from adapters.ctf.http_support import request_bytes as _request_bytes
from adapters.ctf.http_support import request_json as _request_json

from adapters.ctf.ctf_router.contracts import Challenge
from adapters.ctf.ctf_router.platform import (
    ERROR_AUTH, ERROR_CAPACITY, ERROR_DUPLICATE, ERROR_INVALID_STATE,
    ERROR_NETWORK, ERROR_RATE_LIMIT, ERROR_TASK_FINISHED, ERROR_UNKNOWN, PlatformError,
    _http_error, _redact,
)
from adapters.ctf.ctf_router.supervisor_support import safe_float as _float, safe_int as _int
from adapters.ctf.ctf_router.submission import (
    QuestionBaselineState, ReconciliationResult, ReconciliationStatus,
    SubmissionBaseline, SubmissionRequest, SubmissionResult, SubmissionStatus,
)

# The new API gives no point value. These difficulty proxies preserve the
# scheduler's ordering and the board's existing point scale.
DIFFICULTY_POINTS = {"easy": 100, "medium": 250, "hard": 500}
DEFAULT_DIFFICULTY_POINTS = 250

DEFAULT_PAGE_SIZE = 100
INSTANCE_LOOKUP_LIMIT = 100
DEFAULT_POLL_SECONDS = 2.0
MAX_START_SECONDS = 60.0
# Network-free guard for injected sleepers that never advance a clock.
MAX_START_POLLS = 1000
MEDIAN_ATTEMPT_LIMIT = 500
MAX_PAGES = 500
ATTACHMENT_DIRECTORY = "attachments"

_CONTAINER_STATUS = {
    "ready": "available",
    "starting": "pending",
    "stopping": "pending",
    "stopped": "stopped",
    "error": "error",
}
_INSTANCE_RANK = {"ready": 0, "starting": 1, "stopping": 2, "error": 3,
                  "stopped": 4}


class CtfyPlatformClient:
    """Control-plane client with the same surface as ``PlatformClient``.

    Transient 5xx/429 responses get five attempts with 2-30 second backoff;
    duplicate submissions, a missing instance, and task-finished responses are
    classified as non-retryable.
    """

    def __init__(self, base_url: str, token: str, competition_id: str, *,
                 timeout: float = 30.0, retry_attempts: int = 5,
                 backoff_seconds: float = 2.0,
                 max_backoff_seconds: float = 30.0,
                 sleep: Callable[[float], Any] = time.sleep,
                 request_json: Callable[..., Any] | None = None,
                 request_bytes: Callable[..., Any] | None = None):
        base = str(base_url or "").strip().rstrip("/")
        parsed = urlsplit(base)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("platform base URL must be http(s) with a host")
        if parsed.username or parsed.password or parsed.fragment:
            raise ValueError(
                "platform base URL must not carry credentials or a fragment")
        if not isinstance(token, str) or not token.strip():
            raise ValueError("platform token is required")
        competition = str(competition_id or "").strip()
        if not competition:
            raise ValueError("competition_id is required")
        if retry_attempts < 1:
            raise ValueError("retry_attempts must be positive")
        self.base_url = base
        self._token = token
        self.competition_id = competition
        self.timeout = float(timeout)
        self.retry_attempts = int(retry_attempts)
        self.backoff_seconds = float(backoff_seconds)
        self.max_backoff_seconds = float(max_backoff_seconds)
        self._sleep = sleep
        self._request_json = request_json or _request_json
        self._request_bytes = request_bytes or _request_bytes
        self._rows: dict[str, dict[str, Any]] = {}
        self._instances: dict[str, str] = {}
        self._instance_rows: dict[str, dict[str, Any]] = {}
        self._attachments: dict[str, list[Any]] = {}
        self._solved_questions: dict[str, set[str]] = {}
        self._median_cache: dict[str, float | None] = {}

    def __repr__(self) -> str:
        return f"CtfyPlatformClient(base_url={self.base_url!r})"

    # ------------------------------------------------------------------
    # listings
    # ------------------------------------------------------------------
    def list_competitions(self, phase: str = "running") -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        text = str(phase or "").strip()
        if text:
            params["phase"] = text
        return self._paged("/api/v1/competitions", params)

    def list_challenges(self) -> list[Challenge]:
        path = (f"/api/v1/competitions/"
                f"{quote(self.competition_id, safe='')}/challenges")
        rows = self._paged(path, {})
        normalized: dict[str, dict[str, Any]] = {}
        for row in rows:
            code = _text(row.get("id"))
            if code:
                normalized[code] = dict(row)
        self._rows = normalized
        return [self._challenge(row) for row in normalized.values()]

    def challenge_metadata(self, challenge_code: str) -> Mapping[str, Any]:
        """Return the cached catalog row plus live instance context."""
        code = str(challenge_code or "").strip()
        row = dict(self._rows.get(code) or {})
        questions = row.get("questions")
        row["questions"] = list(questions) if isinstance(questions, list) else []
        attachments = row.get("attachments")
        row["attachments"] = (list(attachments)
                              if isinstance(attachments, list) else [])
        instance = self._instance_rows.get(code) or {}
        row["container_addr"] = (
            _service_addresses(_instance_services(instance)) or None)
        row["instance_id"] = (
            _text(instance.get("id")) or self._instances.get(code, ""))
        return row

    # ------------------------------------------------------------------
    # instance lifecycle
    # ------------------------------------------------------------------
    def start(self, challenge_code: str) -> Mapping[str, Any]:
        code = _code(challenge_code)
        cached = self._instance_rows.get(code) or {}
        cached_status = _text(cached.get("status")).lower()
        cached_id = _text(cached.get("id"))
        if cached_status == "ready":
            return self._ready_receipt(code, cached)
        if cached_id and cached_status in {"starting", "pending"}:
            return self._await_instance(code, cached_id)
        deadline = time.monotonic() + MAX_START_SECONDS
        # Instance creation is the one control-plane call with its own total
        # budget. Retrying the POST would multiply the wait and leave the
        # router blind for minutes; a failed attempt releases the lease and
        # the next scheduler pass can retry.
        try:
            value = self._create_instance(code, deadline)
        except PlatformError as exc:
            if exc.category not in {ERROR_CAPACITY, ERROR_RATE_LIMIT,
                                    ERROR_AUTH}:
                raise
            # A restarted router loses its in-memory instance cache. The
            # platform may already hold a starting instance for this
            # challenge and reject a second one as team-capacity-exceeded or
            # forbidden. Adopt that instance instead of hammering the create
            # endpoint.
            value = self._adopt_existing_instance(code, deadline)
            if value is None:
                raise
            return value
        instance_id = _text(value.get("id"))
        if not instance_id:
            raise PlatformError("instance start response has no id",
                                category=ERROR_UNKNOWN)
        self._instances[code] = instance_id
        row = dict(value)
        row["id"] = instance_id
        row["status"] = _text(value.get("status")) or "starting"
        self._instance_rows[code] = row
        return self._await_instance(code, instance_id, deadline=deadline)

    def submission_instance_ready(self, challenge_code: str) -> bool:
        """Refresh the instance state before a Router-managed flag submission."""
        code = _code(challenge_code)
        row = self._rows.get(code) or {}
        if bool(row.get("is_qa_only")):
            return True
        instance = self._instance_row(code, refresh=True)
        return (_text(instance.get("status")).lower() == "ready"
                and bool(_text(instance.get("id"))))

    def submission_baseline(self, request: SubmissionRequest) -> SubmissionBaseline:
        """Capture the fresh qid state and count before a claimed submission."""
        challenges = self.list_challenges()
        challenge = next((item for item in challenges
                          if item.code == request.challenge_code), None)
        row = self._rows.get(request.challenge_code) or {}
        if challenge is None or not row:
            return SubmissionBaseline()
        total = max(1, len(row.get("questions"))) if isinstance(
            row.get("questions"), list) else 1
        state = _question_state(row, request.question_id, total)
        return SubmissionBaseline(state, challenge.correct_flags)

    def _create_instance(self, code: str, deadline: float) -> Mapping[str, Any]:
        body = {"challenge_id": code,
                "competition_id": self.competition_id}
        value = self._call("POST", "/api/v1/instances", body=body,
                           timeout=min(self.timeout, MAX_START_SECONDS),
                           attempts=1)
        return value if isinstance(value, Mapping) else {}

    def _adopt_existing_instance(
            self, code: str, deadline: float) -> Mapping[str, Any] | None:
        existing = self._instance_row(code, refresh=True)
        if not existing:
            return None
        instance_id = _text(existing.get("id"))
        if not instance_id:
            return None
        status = _text(existing.get("status")).lower()
        self._instances[code] = instance_id
        if status == "ready":
            return self._ready_receipt(code, existing)
        if status in {"starting", "pending"}:
            started = _float(existing.get("started_at"), 0.0)
            # A build that has been starting for minutes is abandoned; the
            # platform will keep counting it against the team capacity until
            # the router closes it.
            if (started > 0
                    and time.time() - started > MAX_START_SECONDS * 2):
                self.close(code)
                return self._await_created_instance(code, deadline)
            return self._await_instance(code, instance_id, deadline=deadline)
        if status in {"error", "stopped", "stopping"}:
            self.close(code)
            return self._await_created_instance(code, deadline)
        return None

    def _await_created_instance(
            self, code: str, deadline: float) -> Mapping[str, Any] | None:
        value = self._create_instance(code, deadline)
        instance_id = _text(value.get("id"))
        if not instance_id:
            return None
        self._instances[code] = instance_id
        row = dict(value)
        row["id"] = instance_id
        row["status"] = _text(value.get("status")) or "starting"
        self._instance_rows[code] = row
        return self._await_instance(code, instance_id, deadline=deadline)

    def vpn_config(self, challenge_code: str) -> str:
        """Return the WireGuard config for the challenge's current instance."""
        code = _code(challenge_code)
        instance_id = self._instance_id(code)
        if not instance_id:
            instance_id = _text(
                self._instance_row(code, refresh=True).get("id"))
        if not instance_id:
            raise PlatformError(
                f"no running instance for challenge {code}",
                category=ERROR_INVALID_STATE)
        path = (f"/api/v1/instances/{quote(instance_id, safe='')}/vpn-config")
        data = self._call("GET", path, timeout=self.timeout, raw=True)
        if isinstance(data, (bytes, bytearray)):
            return bytes(data).decode("utf-8", "replace")
        return str(data)

    def close(self, challenge_code: str) -> Mapping[str, Any]:
        code = _code(challenge_code)
        instance_id = self._instance_id(code)
        if not instance_id:
            instance_id = _text(
                self._instance_row(code, refresh=True).get("id"))
        if not instance_id:
            self._forget(code)
            return {"instance_id": "", "container_status": "stopped"}
        path = (f"/api/v1/instances/{quote(instance_id, safe='')}?"
                + urlencode({"competition_id": self.competition_id}))
        try:
            value = self._call("DELETE", path,
                               timeout=max(self.timeout, 60.0))
        except PlatformError as exc:
            if exc.status_code != 404:
                raise
            value = {}
        self._forget(code)
        receipt: dict[str, Any] = {
            "instance_id": instance_id, "container_status": "stopped"}
        if isinstance(value, Mapping):
            if value.get("status"):
                receipt["status"] = _text(value.get("status"))
            if "teardown_pending" in value:
                receipt["teardown_pending"] = bool(
                    value.get("teardown_pending"))
        return receipt

    # ------------------------------------------------------------------
    # submissions
    # ------------------------------------------------------------------
    def submit(self, challenge_code: str, flag: str,
               question_id: str = "") -> Mapping[str, Any]:
        code = _code(challenge_code)
        metadata = self.challenge_metadata(code)
        if bool(metadata.get("is_qa_only")):
            return self._submit_qa(code, flag, question_id)
        instance_id = self._instance_id(code)
        if not instance_id:
            raise PlatformError(
                f"no running instance for challenge {code}",
                category=ERROR_INVALID_STATE, retryable=True)
        qid = _text(question_id) or self._next_question_id(code)
        body = {"instance_id": instance_id,
                "question_id": qid or "flag",
                "answer": str(flag)}
        value = self._call("POST", "/api/v1/submissions", body=body,
                           timeout=self.timeout, attempts=1)
        return self._submission_receipt(code, value, qid)

    def _submit_qa(self, code: str, answer: str,
                   question_id: str) -> Mapping[str, Any]:
        """Submit to the instance-free QA endpoint used by quiz challenges."""
        qid = _text(question_id) or "answer"
        body = {"challenge_id": code,
                "competition_id": self.competition_id,
                "question_id": qid, "answer": str(answer)}
        value = self._call("POST", "/api/v1/qa/submissions", body=body,
                           timeout=self.timeout, attempts=1)
        return self._submission_receipt(code, value, qid)

    def submit_normalized(self, request: SubmissionRequest) -> SubmissionResult:
        """Translate the native response into the Router submission contract."""
        try:
            receipt = self.submit(request.challenge_code, request.flag,
                                  request.question_id)
        except PlatformError as exc:
            if exc.category == ERROR_DUPLICATE:
                return SubmissionResult(
                    SubmissionStatus.DUPLICATE, "",
                    receipt={"status": "duplicate", "duplicate": True,
                             "accepted": True})
            if exc.category == ERROR_AUTH:
                return SubmissionResult(SubmissionStatus.AUTH_ERROR,
                                        "authentication")
            if exc.category == ERROR_TASK_FINISHED:
                return SubmissionResult(SubmissionStatus.TASK_FINISHED,
                                        "task_finished")
            if exc.status_code == 429:
                return SubmissionResult(SubmissionStatus.RETRYABLE,
                                        "rate_limited", exc.retry_after)
            if exc.status_code is not None and 500 <= exc.status_code < 600:
                return SubmissionResult(SubmissionStatus.RETRYABLE,
                                        "platform_busy", exc.retry_after)
            if exc.category == ERROR_INVALID_STATE and exc.retryable:
                return SubmissionResult(
                    SubmissionStatus.RETRYABLE,
                    "submission_instance_unavailable")
            if exc.category == ERROR_NETWORK or exc.status_code is None and exc.retryable:
                return SubmissionResult(SubmissionStatus.UNKNOWN,
                                        "network_error")
            if exc.category in {ERROR_INVALID_STATE, ERROR_CAPACITY}:
                return SubmissionResult(SubmissionStatus.PROTOCOL_ERROR,
                                        "protocol_error")
            if exc.category == ERROR_UNKNOWN:
                return SubmissionResult(SubmissionStatus.UNKNOWN,
                                        "invalid_adapter_output")
            return SubmissionResult(SubmissionStatus.CONFIGURATION_ERROR,
                                    "configuration_error")
        if not isinstance(receipt, Mapping) or not isinstance(receipt.get("correct"), bool):
            return SubmissionResult(SubmissionStatus.UNKNOWN,
                                    "invalid_adapter_output")
        correct = receipt["correct"]
        duplicate = receipt.get("duplicate") is True
        status = (SubmissionStatus.DUPLICATE if duplicate else
                  SubmissionStatus.ACCEPTED if correct else SubmissionStatus.WRONG)
        standard_receipt = {
            "status": "duplicate" if duplicate else "correct" if correct else "wrong",
            "accepted": correct,
            "duplicate": duplicate,
            "correct_flags": _int(receipt.get("correct_flag_count"), 0),
            "flag_count": _int(receipt.get("total_flag_count"), 0),
        }
        return SubmissionResult(status, receipt=standard_receipt)

    def reconcile(self, request: SubmissionRequest,
                  baseline_correct_flags: int) -> ReconciliationResult:
        """Check the fresh challenge listing before deciding a flag outcome."""
        try:
            challenges = self.list_challenges()
        except Exception:
            return ReconciliationResult(ReconciliationStatus.UNKNOWN,
                                        "platform_list_failed")
        challenge = next((item for item in challenges
                          if item.code == request.challenge_code), None)
        row = self._rows.get(request.challenge_code)
        if challenge is None or row is None:
            return ReconciliationResult(ReconciliationStatus.UNKNOWN,
                                        "challenge_missing")
        total = max(1, len(row.get("questions"))) if isinstance(
            row.get("questions"), list) else 1
        solved_ids = self._solved_ids(request.challenge_code, row)
        current = total if (row.get("my_fully_solved") is True
                            or row.get("my_team_fully_solved") is True) else len(solved_ids)
        current = min(current, total)
        question_state = _question_state(row, request.question_id, total)
        baseline_absent = (request.baseline_question_state ==
                           QuestionBaselineState.ABSENT.value)
        if (baseline_absent
                and question_state == QuestionBaselineState.PRESENT):
            return ReconciliationResult(ReconciliationStatus.ACCEPTED,
                                        receipt={
                                            "status": "accepted",
                                            "accepted": True,
                                            "correct_flags": current,
                                            "flag_count": total},
                                        question_state=question_state)
        if (total == 1 and question_state == QuestionBaselineState.UNKNOWN
                and baseline_absent
                and current > max(0, _int(baseline_correct_flags, 0))):
            return ReconciliationResult(ReconciliationStatus.ACCEPTED,
                                        receipt={
                                            "status": "accepted",
                                            "accepted": True,
                                            "correct_flags": current,
                                            "flag_count": total},
                                        question_state=QuestionBaselineState.PRESENT)
        receipt = {"status": "unknown", "accepted": False,
                   "correct_flags": current, "flag_count": total}
        if question_state == QuestionBaselineState.ABSENT:
            return ReconciliationResult(ReconciliationStatus.UNKNOWN,
                                        "question_unattributed",
                                        receipt,
                                        question_state)
        return ReconciliationResult(
            ReconciliationStatus.UNKNOWN,
            "question_unattributed",
            receipt=receipt,
            question_state=question_state)

    def _submission_receipt(self, code: str, value: Mapping[str, Any],
                            qid: str) -> Mapping[str, Any]:
        row = self._rows.get(code) or {}
        questions = row.get("questions")
        total = max(1, len(questions)) if isinstance(questions, list) else 1
        duplicate = (value.get("duplicate") is True
                     or _text(value.get("status")).lower() == "duplicate"
                     or _text(value.get("code")).lower() == "duplicate")
        raw_correct = value.get("correct")
        correct = (True if duplicate else raw_correct
                   if isinstance(raw_correct, bool) else None)
        solved_qid = _text(value.get("question_id")) or qid
        if correct and solved_qid:
            self._remember_solved(code, solved_qid)
        fully = value.get("challenge_fully_solved") is True
        if fully and isinstance(questions, list):
            for question in questions:
                if isinstance(question, Mapping):
                    question_id_value = _text(question.get("id"))
                    if question_id_value:
                        self._remember_solved(code, question_id_value)
        solved = self._solved_ids(code, row)
        return {
            "correct": correct,
            "correct_flag_count": total if fully else min(len(solved), total),
            "total_flag_count": total,
            "question_id": solved_qid,
            "solve_time_s": _float(value.get("solve_time_s"), 0.0),
            "solve_rank": _int(value.get("solve_rank"), 0),
            "challenge_fully_solved": fully,
            "attempts_remaining": value.get("attempts_remaining"),
            "duplicate": duplicate,
            "status": ("duplicate" if duplicate else "correct" if correct is True
                       else "wrong" if correct is False else "unknown"),
        }

    # ------------------------------------------------------------------
    # history
    # ------------------------------------------------------------------
    def median_solve_seconds(self, challenge_code: str) -> float | None:
        code = _code(challenge_code)
        if code in self._median_cache:
            return self._median_cache[code]
        path = (f"/api/v1/challenges/{quote(code, safe='')}/solve-attempts?"
                + urlencode({"competition_id": self.competition_id,
                             "limit": MEDIAN_ATTEMPT_LIMIT}))
        value = self._call("GET", path, timeout=self.timeout)
        durations = _per_team_durations(value.get("per_team"))
        if not durations:
            durations = _attempt_durations(value.get("attempts"))
        if not durations:
            # Catalog/suite challenges often have no per-team launch history,
            # while the submission ledger still carries real solve times.
            submissions = (f"/api/v1/submissions?challenge_id={quote(code, safe='')}&"
                           + urlencode({"competition_id": self.competition_id,
                                        "limit": MEDIAN_ATTEMPT_LIMIT}))
            ledger = self._call("GET", submissions, timeout=self.timeout)
            items = ledger.get("items") if isinstance(ledger, Mapping) else None
            if isinstance(items, Sequence) and not isinstance(items, (str, bytes)):
                durations = [float(item["solve_time_s"]) for item in items
                             if isinstance(item, Mapping)
                             and item.get("correct") is True
                             and isinstance(item.get("solve_time_s"), (int, float))
                             and float(item["solve_time_s"]) > 0]
        result = _median(durations)
        self._median_cache[code] = result
        return result

    # ------------------------------------------------------------------
    # attachments
    # ------------------------------------------------------------------
    def download_attachments(self, challenge_code: str, dest_dir: Any,
                             instance_id: str | None = None) -> list[str]:
        code = _code(challenge_code)
        root = Path(dest_dir) / ATTACHMENT_DIRECTORY
        root.mkdir(parents=True, exist_ok=True)
        resolved_root = root.resolve()
        instance = _text(instance_id) or self._instance_id(code)
        written: list[str] = []
        for entry in self._attachment_rows(code):
            name = (_text(entry.get("name")) if isinstance(entry, Mapping)
                    else _text(entry))
            target = root.joinpath(*_safe_attachment_parts(name)).resolve()
            if not target.is_relative_to(resolved_root):
                raise ValueError(
                    f"attachment path escapes destination: {name!r}")
            data = self._download_one(code, name, instance)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            written.append(str(target))
        return written

    # ------------------------------------------------------------------
    # transport
    # ------------------------------------------------------------------
    def _call(self, method: str, path: str, *,
              body: Mapping[str, Any] | None = None,
              timeout: float | None = None, raw: bool = False,
              attempts: int | None = None) -> Any:
        url = self.base_url + path
        wait = self.timeout if timeout is None else float(timeout)
        total = (self.retry_attempts if attempts is None
                 else max(1, int(attempts)))
        for attempt in range(1, total + 1):
            try:
                return self._perform(method, url, body, wait, raw)
            except HTTPError as exc:
                error = self._normalize_http_error(exc)
            except PlatformError as exc:
                error = self._redacted(exc)
            except (URLError, TimeoutError, OSError,
                    http.client.HTTPException) as exc:
                error = PlatformError(
                    _redact(str(exc), self._token),
                    category=ERROR_NETWORK, retryable=True)
            except ValueError as exc:
                error = PlatformError(
                    _redact(str(exc), self._token), category=ERROR_UNKNOWN)
            if not error.retryable or attempt >= total:
                raise error from None
            delay = (error.retry_after if error.retry_after is not None
                     else self.backoff_seconds * (2 ** (attempt - 1)))
            delay = max(0.0, min(float(delay), self.max_backoff_seconds))
            if delay:
                self._sleep(delay)
        raise PlatformError("platform request failed", category=ERROR_UNKNOWN)

    def _perform(self, method: str, url: str,
                 body: Mapping[str, Any] | None, timeout: float,
                 raw: bool) -> Any:
        if raw:
            return self._request_bytes(url, self._token, method=method,
                                       timeout=timeout)
        value = self._request_json(
            url, self._token, method=method,
            body=dict(body) if body is not None else None, timeout=timeout)
        if not isinstance(value, Mapping):
            raise PlatformError("platform response is not a JSON object",
                                category=ERROR_UNKNOWN)
        return value

    def _normalize_http_error(self, exc: HTTPError) -> PlatformError:
        error = _http_error(exc)
        text = f"{error.code} {error.message}".lower()
        category = error.category
        retryable = error.retryable
        code = error.code
        if error.status_code == 404:
            category, retryable = ERROR_INVALID_STATE, False
        elif error.status_code == 409 and (
                "duplicate" in text
                or code.strip().lower() == "duplicate"):
            category, retryable, code = ERROR_DUPLICATE, False, "duplicate"
        return PlatformError(
            _redact(error.message, self._token), category=category,
            status_code=error.status_code, retryable=retryable,
            retry_after=error.retry_after, code=code)

    def _redacted(self, error: PlatformError) -> PlatformError:
        return PlatformError(
            _redact(error.message, self._token), category=error.category,
            status_code=error.status_code, retryable=error.retryable,
            retry_after=error.retry_after, code=error.code)

    # ------------------------------------------------------------------
    # internal state
    # ------------------------------------------------------------------
    def _challenge(self, row: Mapping[str, Any]) -> Challenge:
        code = _text(row.get("id"))
        questions = row.get("questions")
        flag_count = max(1, len(questions)) if isinstance(questions, list) else 1
        correct = len(self._solved_ids(code, row))
        if (row.get("my_team_fully_solved") is True
                or row.get("my_fully_solved") is True):
            correct = flag_count
        difficulty = _difficulty(row.get("difficulty"))
        instance = self._instance_row(code)
        return Challenge(
            code=code, difficulty=difficulty,
            points=DIFFICULTY_POINTS.get(difficulty, DEFAULT_DIFFICULTY_POINTS),
            flag_count=flag_count,
            correct_flags=max(0, min(correct, flag_count)),
            container_status=_container_status(instance),
            container_addr=_service_addresses(
                _instance_services(instance)) or None,
            description=_text(row.get("description")) or _text(row.get("name")))

    def _paged(self, path: str,
               params: Mapping[str, Any]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        offset = 0
        for _ in range(MAX_PAGES):
            query = dict(params)
            query["limit"] = DEFAULT_PAGE_SIZE
            query["offset"] = offset
            value = self._call("GET", f"{path}?{urlencode(query)}",
                               timeout=self.timeout)
            page = value.get("items")
            if not isinstance(page, list):
                raise PlatformError("platform page has no items array",
                                    category=ERROR_UNKNOWN)
            items.extend(dict(item) for item in page
                         if isinstance(item, Mapping))
            offset += len(page)
            total = _int(value.get("total"), 0)
            if not page:
                return items
            if total > 0:
                if offset >= total:
                    return items
                continue
            if len(page) < DEFAULT_PAGE_SIZE:
                return items
        raise PlatformError("platform pagination did not terminate",
                            category=ERROR_UNKNOWN)

    def _instance_row(self, code: str, *,
                      refresh: bool = False) -> Mapping[str, Any]:
        if not refresh and code in self._instance_rows:
            return self._instance_rows[code]
        query = urlencode({
            "challenge_id": code,
            "competition_id": self.competition_id,
            "limit": INSTANCE_LOOKUP_LIMIT,
            "offset": 0,
        })
        value = self._call("GET", "/api/v1/instances?" + query,
                           timeout=self.timeout)
        page = value.get("items")
        chosen = _pick_instance(page if isinstance(page, list) else [])
        stored = dict(chosen) if chosen else {}
        self._instance_rows[code] = stored
        if stored:
            instance_id = _text(stored.get("id"))
            if instance_id:
                self._instances[code] = instance_id
            else:
                self._instances.pop(code, None)
        else:
            self._instances.pop(code, None)
        return stored

    def _instance_id(self, code: str) -> str:
        instance_id = self._instances.get(code)
        if instance_id:
            return instance_id
        return _text((self._instance_rows.get(code) or {}).get("id"))

    def _forget(self, code: str) -> None:
        self._instances.pop(code, None)
        self._instance_rows[code] = {}

    def _await_instance(self, code: str, instance_id: str,
                        *, deadline: float | None = None) -> Mapping[str, Any]:
        if deadline is None:
            deadline = time.monotonic() + MAX_START_SECONDS
        polls = 0
        while True:
            polls += 1
            if polls > MAX_START_POLLS:
                raise PlatformError(
                    f"instance {instance_id} exceeded {MAX_START_POLLS} polls",
                    category=ERROR_INVALID_STATE, retryable=True)
            path = (f"/api/v1/instances/{quote(instance_id, safe='')}/status?"
                    + urlencode({"competition_id": self.competition_id}))
            row = dict(self._call("GET", path, timeout=self.timeout))
            row["id"] = instance_id
            self._instance_rows[code] = row
            status = _text(row.get("status")).lower()
            if status == "ready":
                return self._ready_receipt(code, row)
            if status == "error":
                message = (_text(row.get("error"))
                           or _text(row.get("error_code"))
                           or "instance failed to start")
                raise PlatformError(message, category=ERROR_INVALID_STATE,
                                    retryable=False)
            if status in {"stopped", "stopping"}:
                raise PlatformError(
                    f"instance {instance_id} became {status} before ready",
                    category=ERROR_INVALID_STATE, retryable=False)
            delay = _poll_delay(row)
            if time.monotonic() + delay > deadline:
                raise PlatformError(
                    f"instance {instance_id} did not become ready within "
                    f"{int(MAX_START_SECONDS)}s",
                    category=ERROR_INVALID_STATE, retryable=True)
            self._sleep(delay)

    def _ready_receipt(self, code: str,
                       row: Mapping[str, Any]) -> dict[str, Any]:
        surface = row.get("attack_surface")
        surface = dict(surface) if isinstance(surface, Mapping) else {}
        services = _instance_services(row)
        if services and not isinstance(surface.get("services"), list):
            surface["services"] = list(services)
        instance_id = _text(row.get("id")) or self._instances.get(code, "")
        cached = dict(row)
        cached["id"] = instance_id
        cached["status"] = "ready"
        self._instance_rows[code] = cached
        if instance_id:
            self._instances[code] = instance_id
        return {
            "instance_id": instance_id,
            "container_status": "available",
            "container_addr": _service_addresses(services),
            "services": list(services),
            "attack_surface": surface,
        }

    def _solved_ids(self, code: str,
                    row: Mapping[str, Any] | None = None) -> set[str]:
        source = self._rows.get(code) if row is None else row
        source = source or {}
        ids = source.get("my_team_solved_question_ids")
        if not isinstance(ids, list) or not ids:
            ids = source.get("my_solved_question_ids")
        solved = ({_text(item) for item in ids if _text(item)}
                  if isinstance(ids, list) else set())
        solved.update(self._solved_questions.get(code, ()))
        return solved

    def _remember_solved(self, code: str, question_id: str) -> None:
        self._solved_questions.setdefault(code, set()).add(question_id)
        row = self._rows.get(code)
        if not isinstance(row, dict):
            return
        for key in ("my_solved_question_ids", "my_team_solved_question_ids"):
            values = row.get(key)
            if isinstance(values, list) and question_id not in values:
                row[key] = list(values) + [question_id]

    def _next_question_id(self, code: str) -> str:
        row = self._rows.get(code) or {}
        questions = row.get("questions")
        solved = self._solved_ids(code, row)
        if isinstance(questions, list):
            for question in questions:
                if not isinstance(question, Mapping):
                    continue
                question_id = _text(question.get("id"))
                if question_id and question_id not in solved:
                    return question_id
        return "flag"

    def _attachment_rows(self, code: str) -> list[Any]:
        row = self._rows.get(code)
        files = row.get("attachments") if isinstance(row, Mapping) else None
        if isinstance(files, list):
            return list(files)
        if code in self._attachments:
            return list(self._attachments[code])
        path = (f"/api/v1/challenges/{quote(code, safe='')}/attachments?"
                + urlencode({"competition_id": self.competition_id}))
        value = self._call("GET", path, timeout=self.timeout)
        files = value.get("files")
        if not isinstance(files, list):
            raise PlatformError("attachment list is not an array",
                                category=ERROR_UNKNOWN)
        self._attachments[code] = list(files)
        return list(files)

    def _download_one(self, code: str, name: str,
                      instance_id: str) -> bytes:
        encoded = quote(name, safe="/")
        path = (f"/api/v1/challenges/{quote(code, safe='')}/attachments/"
                f"{encoded}?"
                + urlencode({"competition_id": self.competition_id}))
        try:
            return self._call("GET", path,
                              timeout=max(self.timeout, 60.0), raw=True)
        except PlatformError as exc:
            per_team = (exc.status_code == 409
                        or "per_team" in f"{exc.code} {exc.message}".lower())
            if not per_team:
                raise
            if not instance_id:
                instance_id = _text(
                    self._instance_row(code, refresh=True).get("id"))
            if not instance_id:
                raise
            path = (f"/api/v1/instances/{quote(instance_id, safe='')}/"
                    f"attachments/{encoded}?"
                    + urlencode({"competition_id": self.competition_id}))
            return self._call("GET", path,
                              timeout=max(self.timeout, 60.0), raw=True)


# ----------------------------------------------------------------------
# module helpers
# ----------------------------------------------------------------------
def _question_state(row: Mapping[str, Any], question_id: str,
                    total_questions: int) -> QuestionBaselineState:
    solved: set[str] = set()
    authoritative = False
    for key in ("my_solved_question_ids", "my_team_solved_question_ids"):
        values = row.get(key)
        if isinstance(values, list):
            authoritative = True
            solved.update(_text(value) for value in values if _text(value))
    if str(question_id or "") in solved:
        return QuestionBaselineState.PRESENT
    if (row.get("my_fully_solved") is True
            or row.get("my_team_fully_solved") is True):
        return QuestionBaselineState.PRESENT
    if authoritative:
        return QuestionBaselineState.ABSENT
    if total_questions == 1:
        for key in ("my_fully_solved", "my_team_fully_solved"):
            if isinstance(row.get(key), bool):
                return (QuestionBaselineState.PRESENT if row[key]
                        else QuestionBaselineState.ABSENT)
    return QuestionBaselineState.UNKNOWN


def _text(value: Any) -> str:
    return str(value or "").strip()


def _difficulty(value: Any) -> str:
    return _text(value).lower() or "easy"


def _poll_delay(row: Mapping[str, Any]) -> float:
    delay = _float(row.get("poll_after_s"), 0.0)
    return delay if delay > 0 else DEFAULT_POLL_SECONDS


def _container_status(row: Mapping[str, Any]) -> str:
    status = _text(row.get("status")).lower()
    return _CONTAINER_STATUS.get(status, "stopped")


def _instance_services(row: Mapping[str, Any]) -> list[Any]:
    services = row.get("services")
    if isinstance(services, list):
        return services
    surface = row.get("attack_surface")
    if isinstance(surface, Mapping):
        services = surface.get("services")
        if isinstance(services, list):
            return services
    return []


def _service_addresses(services: Any) -> list[str]:
    addresses: list[str] = []
    for service in services or ():
        if not isinstance(service, Mapping):
            continue
        host = _text(service.get("host"))
        port = _int(service.get("port"), 0)
        if not host or port <= 0:
            continue
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        address = f"{host}:{port}"
        if address not in addresses:
            addresses.append(address)
    return addresses


def _pick_instance(items: list[Any]) -> Mapping[str, Any] | None:
    best: Mapping[str, Any] | None = None
    best_rank = len(_INSTANCE_RANK) + 1
    for item in items:
        if not isinstance(item, Mapping) or not _text(item.get("id")):
            continue
        rank = _INSTANCE_RANK.get(_text(item.get("status")).lower(),
                                  len(_INSTANCE_RANK))
        if rank < best_rank:
            best, best_rank = item, rank
    return best


def _per_team_durations(entries: Any) -> list[float]:
    durations: list[float] = []
    for entry in entries or ():
        if not isinstance(entry, Mapping):
            continue
        if entry.get("solved") is False:
            continue
        if "solved" not in entry and _int(entry.get("solve_count"), 0) <= 0:
            continue
        duration = entry.get("duration_s")
        if duration is None:
            duration = entry.get("best_duration_s")
        value = _float(duration, 0.0)
        if value > 0:
            durations.append(value)
    return durations


def _attempt_durations(entries: Any) -> list[float]:
    durations: list[float] = []
    for entry in entries or ():
        if not isinstance(entry, Mapping) or entry.get("solved") is not True:
            continue
        value = _float(entry.get("duration_s"), 0.0)
        if value > 0:
            durations.append(value)
    return durations


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[middle])
    return float((ordered[middle - 1] + ordered[middle]) / 2.0)


def _safe_attachment_parts(name: str) -> tuple[str, ...]:
    text = _text(name)
    if not text:
        raise ValueError("attachment name must be non-empty")
    if text.startswith("/") or "\\" in text or "\x00" in text:
        raise ValueError(f"unsafe attachment name: {name!r}")
    parts = tuple(text.split("/"))
    if any(part in {"", ".", ".."} or ":" in part for part in parts):
        raise ValueError(f"unsafe attachment name: {name!r}")
    return parts


def _code(value: str) -> str:
    text = _text(value)
    if not text:
        raise ValueError("challenge code must be non-empty")
    return text


__all__ = [
    "ATTACHMENT_DIRECTORY", "CtfyPlatformClient", "DEFAULT_DIFFICULTY_POINTS",
    "DEFAULT_PAGE_SIZE", "DIFFICULTY_POINTS", "MAX_START_POLLS",
    "MAX_START_SECONDS", "MEDIAN_ATTEMPT_LIMIT",
]
