"""Benchmark platform client for the CTF router.

The router is the only control plane that may list, start, close, or submit.
Workers never receive the platform token. The client speaks the
``/openapi/v1/challenges`` contract:

- ``GET  /openapi/v1/challenges``
- ``POST /openapi/v1/challenges/start?unique_code=...``
- ``POST /openapi/v1/challenges/close?unique_code=...``
- ``POST /openapi/v1/challenges/submit`` with a JSON body.

The token travels only in the ``BENCHMARK_TOKEN`` request header. It is never
placed in a URL, an exception message, an event payload, or ``repr``.

Challenge listings are bare JSON arrays, so the client uses the public
``http_support.request_json_any`` transport rather than ``request_json``,
which only accepts JSON objects.
"""
from __future__ import annotations

import http.client
import json
import re
import time
from typing import Any, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit

from http_support import request_json_any

from .contracts import Challenge

# Error categories shared with the supervisor and verifier.
ERROR_CAPACITY = "capacity"
ERROR_INVALID_STATE = "invalid_state"
ERROR_DUPLICATE = "duplicate"
ERROR_TASK_FINISHED = "task_finished"
ERROR_AUTH = "auth"
ERROR_RATE_LIMIT = "rate_limit"
ERROR_NETWORK = "network"
ERROR_PAUSED = "paused"
ERROR_UNKNOWN = "unknown"

ERROR_CATEGORIES = frozenset({
    ERROR_CAPACITY, ERROR_INVALID_STATE, ERROR_DUPLICATE,
    ERROR_TASK_FINISHED, ERROR_AUTH, ERROR_RATE_LIMIT, ERROR_NETWORK,
    ERROR_PAUSED, ERROR_UNKNOWN,
})

_TOKEN_HEADER = "BENCHMARK_TOKEN"
_MAX_ERROR_BODY = 64 * 1024

_TASK_FINISHED_RE = re.compile(
    r"\btask\b[^\"}\n]{0,160}?\b(?:already\s+)?"
    r"(?:finished|ended|expired|closed|terminated|"
    r"not\s+(?:running|active|found))\b",
    re.IGNORECASE | re.DOTALL)
_CAPACITY_RE = re.compile(
    r"\bmax(?:imum)?\b[^\"}\n]{0,80}?\b(?:active|running)\b"
    r"|\bactive\b[^\"}\n]{0,80}?\b(?:reached|limit|full)\b"
    r"|\bcapacity\b|\btoo many\b[^\"}\n]{0,40}?\b(?:containers?|instances?)\b",
    re.IGNORECASE)
_INVALID_STATE_RE = re.compile(r"\binvalid_state\b", re.IGNORECASE)


class PlatformError(RuntimeError):
    """A classified platform failure. ``message`` never contains the token."""

    def __init__(self, message: str, *, category: str = ERROR_UNKNOWN,
                 status_code: int | None = None, retryable: bool = False,
                 retry_after: float | None = None, code: str = ""):
        self.message = str(message or "")
        self.category = category if category in ERROR_CATEGORIES else ERROR_UNKNOWN
        self.status_code = status_code
        self.retryable = bool(retryable)
        self.retry_after = retry_after
        self.code = str(code or "")
        super().__init__(self.message)

    def __str__(self) -> str:
        detail = f"[{self.category}]"
        if self.status_code is not None:
            detail += f" HTTP {self.status_code}"
        if self.code:
            detail += f" {self.code}"
        return f"{detail}: {self.message}" if self.message else detail

    @property
    def terminal(self) -> bool:
        """Only a finished task or bad credentials end the router."""
        return self.category in {ERROR_TASK_FINISHED, ERROR_AUTH}


class PlatformClient:
    """Minimal, retry-aware client for the benchmark open API."""

    def __init__(self, base_url: str, token: str, *, timeout: float = 30.0,
                 retry_attempts: int = 3, backoff_seconds: float = 0.5,
                 max_backoff_seconds: float = 8.0, sleep=time.sleep):
        base = str(base_url or "").strip().rstrip("/")
        parsed = urlsplit(base)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("platform base URL must be http(s) with a host")
        if parsed.username or parsed.password or parsed.fragment:
            raise ValueError("platform base URL must not carry credentials or a fragment")
        if not isinstance(token, str) or not token.strip():
            raise ValueError("platform token is required")
        if retry_attempts < 1:
            raise ValueError("retry_attempts must be positive")
        self.base_url = base
        self._token = token
        self.timeout = float(timeout)
        self.retry_attempts = int(retry_attempts)
        self.backoff_seconds = float(backoff_seconds)
        self.max_backoff_seconds = float(max_backoff_seconds)
        self._sleep = sleep
        self._rows: dict[str, Mapping[str, Any]] = {}

    def __repr__(self) -> str:
        return f"PlatformClient(base_url={self.base_url!r})"

    # ------------------------------------------------------------------
    # public operations
    # ------------------------------------------------------------------
    def list_challenges(self) -> list[Challenge]:
        value = self._call("GET", "/openapi/v1/challenges", timeout=self.timeout)
        items = value.get("items") if isinstance(value, Mapping) else value
        if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
            raise PlatformError("challenge list is not an array",
                                category=ERROR_UNKNOWN)
        challenges = []
        rows: dict[str, Mapping[str, Any]] = {}
        for item in items:
            if isinstance(item, Mapping):
                challenge = challenge_from_platform(item)
                if challenge is not None:
                    challenges.append(challenge)
                    rows[challenge.code] = dict(item)
        self._rows = rows
        return challenges

    def challenge_metadata(self, challenge_code: str) -> Mapping[str, Any]:
        """Return the last raw platform row for one challenge, if known."""
        return dict(self._rows.get(str(challenge_code), {}))

    def start(self, challenge_code: str) -> Mapping[str, Any]:
        query = urlencode({"unique_code": _code(challenge_code)})
        value = self._call("POST", "/openapi/v1/challenges/start?" + query,
                           timeout=max(self.timeout, 60.0))
        return value if isinstance(value, Mapping) else {}

    def close(self, challenge_code: str) -> Mapping[str, Any]:
        query = urlencode({"unique_code": _code(challenge_code)})
        value = self._call("POST", "/openapi/v1/challenges/close?" + query,
                           timeout=max(self.timeout, 60.0))
        return value if isinstance(value, Mapping) else {}

    def submit(self, challenge_code: str, flag: str,
               question_id: str = "") -> Mapping[str, Any]:
        body = {"unique_code": _code(challenge_code), "flag": str(flag)}
        value = self._call("POST", "/openapi/v1/challenges/submit",
                           body=body, timeout=self.timeout)
        return value if isinstance(value, Mapping) else {}

    # ------------------------------------------------------------------
    # transport
    # ------------------------------------------------------------------
    def _call(self, method: str, path: str, *, body: Mapping[str, Any] | None = None,
              timeout: float) -> Any:
        url = self.base_url + path
        last: PlatformError | None = None
        for attempt in range(1, self.retry_attempts + 1):
            try:
                return self._once(method, url, body, timeout)
            except PlatformError as exc:
                last = exc
                if not exc.retryable or attempt >= self.retry_attempts:
                    raise
                delay = (exc.retry_after if exc.retry_after is not None
                         else self.backoff_seconds * (2 ** (attempt - 1)))
                delay = max(0.0, min(float(delay), self.max_backoff_seconds))
                if delay:
                    self._sleep(delay)
        raise last or PlatformError("platform request failed", category=ERROR_UNKNOWN)

    def _once(self, method: str, url: str, body: Mapping[str, Any] | None,
              timeout: float) -> Any:
        try:
            return request_json_any(
                url, self._token, method=method,
                body=dict(body) if body is not None else None,
                timeout=float(timeout), maximum=8 * 1024 * 1024,
                headers={_TOKEN_HEADER: self._token})
        except HTTPError as exc:
            error = _http_error(exc)
            if self._token and self._token in error.message:
                raise PlatformError(
                    _redact(error.message, self._token),
                    category=error.category, status_code=error.status_code,
                    retryable=error.retryable, retry_after=error.retry_after,
                    code=error.code) from None
            raise error from None
        except (URLError, TimeoutError, OSError,
                http.client.HTTPException) as exc:
            raise PlatformError(_redact(str(exc), self._token),
                                category=ERROR_NETWORK, retryable=True) from None
        except ValueError as exc:
            raise PlatformError(_redact(str(exc), self._token),
                                category=ERROR_UNKNOWN) from None


# ----------------------------------------------------------------------
# module helpers
# ----------------------------------------------------------------------
def challenge_from_platform(item: Mapping[str, Any]) -> Challenge | None:
    """Map one platform row onto the router challenge contract."""
    code = str(item.get("unique_code") or item.get("code") or "").strip()
    if not code:
        return None
    flag_count = max(1, _positive_int(item.get("flag_count"), 1))
    correct = _positive_int(item.get("correct_flag_count"), 0)
    if item.get("is_completed") is True:
        correct = max(correct, flag_count)
    correct = min(max(0, correct), flag_count)
    difficulty = _difficulty(item.get("difficulty"), item.get("level"))
    points = _positive_int(item.get("total_score", item.get("points")), 0)
    container_addr = _container_addr(item.get("container_addr"))
    container_status = str(item.get("container_status") or "stopped").strip().lower()
    description = str(item.get("description") or item.get("name") or "")
    return Challenge(
        code=code, difficulty=difficulty, points=points,
        flag_count=flag_count, correct_flags=correct,
        container_status=container_status or "stopped",
        container_addr=container_addr, description=description)


def _positive_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(0, number)


def _difficulty(difficulty: Any, level: Any) -> str:
    for value in (difficulty, level):
        text = str(value or "").strip().lower()
        if text in {"easy", "medium", "hard"}:
            return text
        if text in {"1", "low", "beginner"}:
            return "easy"
        if text in {"2", "mid", "middle", "normal"}:
            return "medium"
        if text in {"3", "high", "advanced"}:
            return "hard"
    return "easy"


def _container_addr(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        items = [item for item in value if str(item or "").strip()]
        if not items:
            return None
        return items[0] if len(items) == 1 else list(items)
    text = str(value or "").strip()
    return text or None


def _code(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("challenge code must be non-empty")
    return text


def _http_error(exc: HTTPError) -> PlatformError:
    raw = getattr(exc, "response_body", None)
    if raw is None:
        try:
            raw = exc.read(_MAX_ERROR_BODY) or b""
        except Exception:
            raw = b""
    raw = raw or b""
    data: Mapping[str, Any] = {}
    try:
        parsed = json.loads(raw[:_MAX_ERROR_BODY] or b"{}")
        if isinstance(parsed, Mapping):
            data = parsed
    except (UnicodeDecodeError, ValueError):
        data = {}
    code = str(data.get("code") or "")
    message = str(data.get("message") or data.get("error")
                  or exc.reason or "platform request failed")
    category, retryable = classify_error(exc.code, code, message)
    retry_after = _retry_after(exc.headers.get("Retry-After") if exc.headers else None)
    if category in {ERROR_RATE_LIMIT, ERROR_NETWORK}:
        retryable = True
    return PlatformError(message[:500], category=category,
                         status_code=int(exc.code), retryable=retryable,
                         retry_after=retry_after, code=code)


def classify_error(status_code: int | None, code: str = "",
                   message: str = "") -> tuple[str, bool]:
    """Map an HTTP status and platform error code onto one router category."""
    text = f"{code} {message}".strip()
    lowered = code.strip().lower()
    if "competition_paused" in lowered or "competition_paused" in text.lower():
        # Between scheduled sessions the platform rejects new instances with
        # 403 even though the token is valid. Wait for the next session
        # instead of treating this as an auth failure or parking every
        # challenge after a few retries.
        return ERROR_PAUSED, True
    if status_code in {401, 403} or lowered == "task_not_found":
        return ERROR_AUTH, False
    if lowered == "duplicate":
        return ERROR_DUPLICATE, False
    if status_code == 429:
        return ERROR_RATE_LIMIT, True
    if status_code == 409 or _INVALID_STATE_RE.search(text) or lowered == "invalid_state":
        if _TASK_FINISHED_RE.search(text):
            return ERROR_TASK_FINISHED, False
        if _CAPACITY_RE.search(text):
            return ERROR_CAPACITY, False
        return ERROR_INVALID_STATE, False
    if status_code == 503:
        if (lowered in {"resource_unavailable", "platform_busy"}
                or "service unavailable" in lowered
                or _CAPACITY_RE.search(text)):
            return ERROR_CAPACITY, True
        return ERROR_UNKNOWN, True
    if status_code is not None and 500 <= status_code < 600:
        return ERROR_UNKNOWN, True
    return ERROR_UNKNOWN, False


def _retry_after(value: Any) -> float | None:
    if value is None:
        return None
    try:
        seconds = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return max(0.0, seconds)


def _redact(text: str, token: str) -> str:
    if token and token in text:
        text = text.replace(token, "[redacted]")
    return text[:500]


__all__ = [
    "ERROR_AUTH", "ERROR_CAPACITY", "ERROR_CATEGORIES", "ERROR_DUPLICATE",
    "ERROR_INVALID_STATE", "ERROR_NETWORK", "ERROR_PAUSED",
    "ERROR_RATE_LIMIT", "ERROR_TASK_FINISHED", "ERROR_UNKNOWN",
    "PlatformClient", "PlatformError", "challenge_from_platform",
    "classify_error",
]
