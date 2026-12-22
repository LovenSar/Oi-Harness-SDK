"""MCP connection lifecycle shared by the stdio and HTTP clients.

The state machine is domain-neutral. ``call_tool`` must not retry: only
idempotent ``initialize`` / ``tools/list`` go through :meth:`run_idempotent`.
Clocks and sleep are injectable so tests never wait on a real timer.
"""
from __future__ import annotations

import dataclasses
import enum
import re
import threading
import time
from typing import Callable, TypeVar

T = TypeVar("T")

_ERROR_MESSAGE_LIMIT = 300

_AUTH_RE = re.compile(
    r"unauthori[sz]ed|forbidden|invalid credential|invalid token|"
    r"authentication failed|auth failed|credential(?:s)? (?:expired|invalid)|"
    r"凭证|认证失败",
    re.IGNORECASE,
)
_HTTP_RE = re.compile(r"http\s+(\d{3})", re.IGNORECASE)


class ConnectionState(enum.Enum):
    CONNECTED = "CONNECTED"
    FAILED = "FAILED"
    NEEDS_AUTH = "NEEDS_AUTH"
    PENDING = "PENDING"
    DISABLED = "DISABLED"


class ConnectionUnavailable(RuntimeError):
    """The client was disabled and must not accept a call."""


@dataclasses.dataclass(frozen=True)
class LifecycleSnapshot:
    """Immutable point-in-time view of the connection state machine.

    ``delays`` and ``history`` are copied into tuples; mutating the owning
    lifecycle after taking the snapshot does not alter this record.
    """

    state: ConnectionState
    attempts: int
    max_attempts: int
    cap_seconds: float
    delays: tuple[float, ...]
    history: tuple[ConnectionState, ...]
    last_error_kind: str | None
    last_error_message: str
    next_retry_delay: float | None
    retryable: bool
    available: bool


def _http_status(exc: BaseException) -> int | None:
    for attr in ("http_status", "status", "code"):
        value = getattr(exc, attr, None)
        if type(value) is int and 100 <= value <= 599:
            return value
    match = _HTTP_RE.search(str(exc))
    if match:
        return int(match.group(1))
    return None


def classify_error(exc: BaseException) -> str:
    """Return ``auth``, ``transient``, ``fatal``, or ``application``.

    Non-exception inputs and empty / unrecognizable failures fall back to
    ``application`` instead of raising, so a dirty observation cannot take
    the state machine down with it.
    """
    if not isinstance(exc, BaseException):
        return "application"
    text = str(exc)
    if not text.strip():
        return "application"
    status = _http_status(exc)
    if status in (401, 403) or _AUTH_RE.search(text):
        return "auth"
    if status in (404, 410) or getattr(exc, "session_invalid", False):
        return "transient"
    lowered = text.lower()
    if any(token in lowered for token in (
            "timed out", "timeout", "connection reset", "connection refused",
            "temporarily unavailable")):
        return "transient"
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return "transient"
    if isinstance(exc, FileNotFoundError) or "filenotfounderror" in lowered:
        return "fatal"
    if any(token in lowered for token in (
            "protocol", "incompatible", "could not start", "config error")):
        return "fatal"
    return "application"


class ConnectionLifecycle:
    """Five-state connection with bounded exponential backoff.

    Delay for attempt ``n`` (0-based) is ``min(2 ** n, cap_seconds)`` seconds.
    After ``max_attempts`` transient failures the state becomes ``DISABLED``.
    Auth and fatal errors do not increment the attempt counter and do not sleep.
    """

    def __init__(self, *, max_attempts: int = 3, cap_seconds: float = 30.0,
                 clock: Callable[[], float] | None = None,
                 sleeper: Callable[[float], None] | None = None) -> None:
        if type(max_attempts) is not int or max_attempts < 0:
            raise ValueError("max_attempts must be a non-negative integer")
        self.max_attempts = max_attempts
        self.cap_seconds = float(cap_seconds)
        self._clock = clock or time.monotonic
        self._sleep = sleeper or time.sleep
        self.attempts = 0
        self.delays: list[float] = []
        self._lock = threading.Lock()
        self.state = ConnectionState.PENDING
        self.history: list[ConnectionState] = [ConnectionState.PENDING]
        self._last_error_kind: str | None = None
        self._last_error_message = ""

    def _set(self, state: ConnectionState) -> None:
        self.state = state
        self.history.append(state)

    def mark_connected(self) -> None:
        with self._lock:
            self.attempts = 0
            self._set(ConnectionState.CONNECTED)

    def disable(self) -> None:
        with self._lock:
            if self.state is ConnectionState.DISABLED:
                return
            self._set(ConnectionState.DISABLED)

    def enable(self) -> None:
        with self._lock:
            self.attempts = 0
            self.delays.clear()
            self._last_error_kind = None
            self._last_error_message = ""
            self._set(ConnectionState.PENDING)

    def reset(self) -> None:
        """Return to a factory-fresh ``PENDING`` state and clear the trace.

        Unlike :meth:`enable`, which keeps the existing transition history and
        appends a fresh ``PENDING`` entry, ``reset`` drops the recorded history
        and last error so the lifecycle behaves like a newly built instance.
        """
        with self._lock:
            self.attempts = 0
            self.delays.clear()
            self._last_error_kind = None
            self._last_error_message = ""
            self.state = ConnectionState.PENDING
            self.history = [ConnectionState.PENDING]

    def _record_error(self, kind: str, exc: BaseException) -> None:
        self._last_error_kind = kind
        self._last_error_message = str(exc)[:_ERROR_MESSAGE_LIMIT]

    def _on_error(self, exc: BaseException, *, allow_retry: bool) -> tuple[str, float]:
        kind = classify_error(exc)
        with self._lock:
            self._record_error(kind, exc)
            # DISABLED is a manual shut-off gate: no automatic observation may
            # lift it back to PENDING / CONNECTED (or any other active state).
            if self.state is ConnectionState.DISABLED:
                return "stop", 0.0
            if kind == "auth":
                self._set(ConnectionState.NEEDS_AUTH)
                return "stop", 0.0
            if kind == "fatal":
                self._set(ConnectionState.FAILED)
                return "stop", 0.0
            if kind != "transient":
                return "stop", 0.0
            if not allow_retry:
                self._set(ConnectionState.PENDING)
                return "stop", 0.0
            if self.attempts >= self.max_attempts:
                self._set(ConnectionState.DISABLED)
                return "stop", 0.0
            delay = min(float(2 ** self.attempts), self.cap_seconds)
            self.attempts += 1
            self.delays.append(delay)
            self._set(ConnectionState.PENDING)
            if self.attempts >= self.max_attempts:
                self._set(ConnectionState.DISABLED)
                return "stop", delay
            return "retry", delay

    def _backoff_sleep(self, delay: float) -> None:
        # State migration and retry accounting are already committed inside the
        # lock above. A failing clock/sleep must not roll that back; the
        # exception keeps propagating so the caller still notices, but the
        # state machine never flips back to PENDING/CONNECTED on its own.
        try:
            self._clock()
            self._sleep(delay)
        except Exception:
            raise

    def observe(self, exc: BaseException, *, allow_retry: bool = True) -> str:
        if not isinstance(exc, BaseException):
            raise TypeError(
                f"observe expects a BaseException, got {type(exc).__name__}")
        action, delay = self._on_error(exc, allow_retry=allow_retry)
        if delay > 0:
            self._backoff_sleep(delay)
        return action

    def run_idempotent(self, operation: Callable[[], T]) -> T:
        """Run an idempotent call, backing off on transient errors."""
        while True:
            with self._lock:
                if self.state is ConnectionState.DISABLED:
                    raise ConnectionUnavailable(
                        "MCP client is disabled and unavailable")
            try:
                result = operation()
            except ConnectionUnavailable:
                raise
            except Exception as exc:
                action, delay = self._on_error(exc, allow_retry=True)
                if delay > 0:
                    self._backoff_sleep(delay)
                if action == "retry":
                    continue
                raise
            self.mark_connected()
            return result

    def invoke_once(self, operation: Callable[[], T]) -> T:
        """Run ``call_tool`` exactly once. Failures are not replayed."""
        with self._lock:
            if self.state is ConnectionState.DISABLED:
                raise ConnectionUnavailable(
                    "MCP client is disabled and unavailable")
        try:
            return operation()
        except Exception as exc:
            self.observe(exc, allow_retry=False)
            raise

    def snapshot(self) -> LifecycleSnapshot:
        """Return an immutable, copied snapshot of the current state machine."""
        with self._lock:
            retryable = (self.state in (ConnectionState.PENDING,
                                        ConnectionState.CONNECTED)
                         and self.attempts < self.max_attempts)
            next_delay = (min(float(2 ** self.attempts), self.cap_seconds)
                          if retryable else None)
            return LifecycleSnapshot(
                state=self.state,
                attempts=self.attempts,
                max_attempts=self.max_attempts,
                cap_seconds=self.cap_seconds,
                delays=tuple(self.delays),
                history=tuple(self.history),
                last_error_kind=self._last_error_kind,
                last_error_message=self._last_error_message,
                next_retry_delay=next_delay,
                retryable=retryable,
                available=self.state is not ConnectionState.DISABLED,
            )
