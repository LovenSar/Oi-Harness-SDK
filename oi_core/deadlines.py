"""Deadline cancellation signals based on absolute monotonic time."""
from __future__ import annotations

import threading
import time
from typing import Any


class DeadlineCancellation:
    """Wake a run at its deadline and stop cleanly when the run finishes first."""

    def __init__(self, cancel_event: threading.Event, deadline: float):
        self._cancel_event = cancel_event
        self._deadline = deadline
        self._finished = threading.Event()
        self._lock = threading.Lock()
        self._timer = threading.Timer(max(0, deadline - time.monotonic()), self._expire)
        self._timer.daemon = True
        self._timer.start()

    def _expire(self) -> None:
        while True:
            with self._lock:
                if self._finished.is_set():
                    return
                remaining = self._deadline - time.monotonic()
                if remaining <= 0:
                    self._finished.set()
                    self._cancel_event.set()
                    return
            if self._finished.wait(remaining):
                return

    def cancel(self) -> None:
        with self._lock:
            self._finished.set()
            self._timer.cancel()


def schedule_deadline_cancellation(cancel_event: threading.Event,
                                   deadline: float) -> DeadlineCancellation:
    """Set the run cancellation event at or after its absolute deadline."""
    return DeadlineCancellation(cancel_event, deadline)


def cap_timeout_for_deadline(timeout: Any,
                             deadline: Any) -> tuple[Any, float | None, str | None]:
    """Clamp ``timeout`` to remaining seconds before ``deadline``."""
    if deadline is None:
        return timeout, None, None
    deadline_ts = float(deadline)
    remaining = deadline_ts - time.monotonic()
    if remaining <= 0:
        return None, None, "Error: [not started] deadline exceeded"
    if type(timeout) in {int, float} and 1 <= timeout <= 300:
        timeout = max(1, min(timeout, remaining))
    return timeout, deadline_ts, None
