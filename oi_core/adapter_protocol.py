"""Structural contract for task adapters.

:class:`~oi_core.task_driver.TaskAdapter` documents the same contract as an
ordinary base class whose methods raise ``NotImplementedError``. This module
states it as a :class:`typing.Protocol` so adapter authors can type-check and
test an implementation without subclassing the base class.
"""
from __future__ import annotations

from typing import Any, Mapping, Protocol, runtime_checkable

from .task_driver import TurnDecision


@runtime_checkable
class AdapterProtocol(Protocol):
    """Structural counterpart of :class:`TaskAdapter`.

    Concrete adapters may inherit :class:`TaskAdapter` or implement the members
    below directly. Inheriting the base class is not required.
    """

    # Explicit subclasses may bind these identifiers in their constructor.
    session_id: str
    task_id: str
    request_id: str

    def task_budget(self) -> Mapping[str, Any]:
        """Durable budget snapshot written onto the task record."""
        ...

    def task_deadline(self) -> float | None:
        """Epoch deadline, or ``None`` when no hard deadline applies."""
        ...

    def build_runtime(self, *, cancel_event: Any = None,
                      resume_plan: Any = None) -> Any:
        """Return a configured, not-yet-run runtime for one work unit."""
        ...

    def handle_result(self, result: Any) -> TurnDecision:
        """Apply domain side effects and decide whether the driver continues."""
        ...

    def handle_skip(self) -> TurnDecision:
        """Decide the next move when a turn runs no runtime."""
        ...

    def on_cancelled(self) -> None:
        """Optional cleanup after the driver observes an external cancel."""
        ...

    def on_stale_generation(self) -> None:
        """Optional notice when a newer generation has superseded this worker."""
        ...

    @property
    def subtask_refs(self) -> tuple[str, ...]:
        """Child runs this task dispatched, cited by the checkpoint record."""
        ...
