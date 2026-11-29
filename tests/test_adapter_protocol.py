from __future__ import annotations

import unittest
from typing import Any, Mapping

from oi_core.adapter_protocol import AdapterProtocol
from oi_core.task_driver import TaskAdapter, TurnDecision


class _MinimalAdapter:
    """Implements every protocol member without subclassing TaskAdapter."""

    def task_budget(self) -> Mapping[str, Any]:
        return {"max_attempts": 1}

    def task_deadline(self) -> float | None:
        return None

    def build_runtime(self, *, cancel_event: Any = None,
                      resume_plan: Any = None) -> Any:
        return None

    def handle_result(self, result: Any) -> TurnDecision:
        return TurnDecision(stop=True, task_status="completed")

    def handle_skip(self) -> TurnDecision:
        return TurnDecision(stop=True, task_status="completed")

    def on_cancelled(self) -> None:
        pass

    def on_stale_generation(self) -> None:
        pass

    @property
    def subtask_refs(self) -> tuple[str, ...]:
        return ()


class _MissingHandleSkip:
    """Satisfies every protocol member except handle_skip."""

    def task_budget(self) -> Mapping[str, Any]:
        return {}

    def task_deadline(self) -> float | None:
        return None

    def build_runtime(self, *, cancel_event: Any = None,
                      resume_plan: Any = None) -> Any:
        return None

    def handle_result(self, result: Any) -> TurnDecision:
        return TurnDecision(stop=True, task_status="completed")

    def on_cancelled(self) -> None:
        pass

    def on_stale_generation(self) -> None:
        pass

    @property
    def subtask_refs(self) -> tuple[str, ...]:
        return ()


class _TaskAdapterImpl(TaskAdapter):
    """Subclasses the documented base class and overrides its members."""

    session_id = "session"
    task_id = "task"
    request_id = "request"

    def task_budget(self) -> Mapping[str, Any]:
        return {"max_attempts": 1}

    def task_deadline(self) -> float | None:
        return None

    def build_runtime(self, *, cancel_event: Any = None,
                      resume_plan: Any = None) -> Any:
        return None

    def handle_result(self, result: Any) -> TurnDecision:
        return TurnDecision(stop=True, task_status="completed")

    def handle_skip(self) -> TurnDecision:
        return TurnDecision(stop=False, task_status="running")

    def on_cancelled(self) -> None:
        pass

    def on_stale_generation(self) -> None:
        pass

    @property
    def subtask_refs(self) -> tuple[str, ...]:
        return ("child-1",)


class AdapterProtocolTests(unittest.TestCase):
    def test_minimal_adapter_satisfies_protocol(self):
        self.assertIsInstance(_MinimalAdapter(), AdapterProtocol)

    def test_class_missing_method_fails_protocol(self):
        self.assertNotIsInstance(_MissingHandleSkip(), AdapterProtocol)

    def test_task_adapter_subclass_satisfies_protocol(self):
        adapter = _TaskAdapterImpl()
        self.assertIsInstance(adapter, TaskAdapter)
        self.assertIsInstance(adapter, AdapterProtocol)
        self.assertEqual(adapter.subtask_refs, ("child-1",))


if __name__ == "__main__":
    unittest.main()
