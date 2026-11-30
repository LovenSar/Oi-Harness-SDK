"""同进程子会话派发。

父运行时把一个范围明确的任务交给子运行时：子运行时在本进程内运行，拥有
自己的消息历史、自己的会话记录和从父剩余额度派生的预算。父运行时拿到的
是结构化回执，并且可以在自己的检查点里引用这次子运行。

子运行的实际消耗会回冲父账本，所以父的额度反映的是整棵树，而不是只有
它自己发起的请求。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import threading
import time
from typing import Any, Callable, Mapping
from uuid import uuid4

from ..budget import RequestAttemptBudget
from .kernel import ChildRecord, SubtaskKernel, completion_payload
from .protocol import outcome_for_run_status


@dataclass(frozen=True)
class SubagentRequest:
    """交给子运行时的一个范围明确的任务。"""

    task: str
    label: str = ""
    max_turns: int = 0
    max_request_attempts: int | None = None
    max_model_tokens: int | None = None
    # Set by the dispatcher before building the child.  A child builder that
    # passes this to ``AgentRuntime(cancel_event=...)`` makes one child
    # cancellable without stopping its parent.
    cancel_event: Any = None

    def __post_init__(self) -> None:
        if not str(self.task).strip():
            raise ValueError("a subagent request needs a task")
        if type(self.max_turns) is not int or self.max_turns < 0:
            raise ValueError("max_turns must be a non-negative integer")
        if self.max_request_attempts is not None and (
                type(self.max_request_attempts) is not int
                or self.max_request_attempts < 0):
            raise ValueError("max_request_attempts must be a non-negative integer or None")
        if self.max_model_tokens is not None and (
                type(self.max_model_tokens) is not int or self.max_model_tokens < 0):
            raise ValueError("max_model_tokens must be a non-negative integer or None")
        if self.cancel_event is not None and not callable(
                getattr(self.cancel_event, "is_set", None)):
            raise ValueError("cancel_event must expose is_set() or be None")


@dataclass(frozen=True)
class ChildRuntime:
    """子运行时，以及它自己拥有的会话。"""

    runtime: Any
    session_id: str


@dataclass(frozen=True)
class SubagentReceipt:
    """父从一次子运行里得到的东西。"""

    child_id: str
    session_id: str
    run_id: str
    status: str
    summary: str
    turns: int
    usage: Mapping[str, Any]
    payload: Mapping[str, Any]
    record: ChildRecord


def answer_text(result: Any) -> str:
    """Read the final assistant text out of a run result."""
    messages = getattr(result, "messages", None) or []
    for message in reversed(messages):
        if isinstance(message, Mapping) and message.get("role") == "assistant":
            return str(message.get("content") or "").strip()
    return ""


ChildBuilder = Callable[[RequestAttemptBudget, str, SubagentRequest], ChildRuntime]


class SubagentDispatcher:
    """在父预算内运行同进程子会话。"""

    def __init__(self, parent_budget: RequestAttemptBudget, *,
                 build_child: ChildBuilder,
                 parent_session_id: str = "", parent_run_id: str = "",
                 max_children: int = 4,
                 emit: Callable[[str, Mapping[str, Any]], None] | None = None):
        if not isinstance(parent_budget, RequestAttemptBudget):
            raise TypeError("parent_budget must be a RequestAttemptBudget")
        if not callable(build_child):
            raise TypeError("build_child must be callable")
        if emit is not None and not callable(emit):
            raise TypeError("emit must be callable or None")
        self._parent_budget = parent_budget
        self._build_child = build_child
        self._parent_session_id = parent_session_id
        self._parent_run_id = parent_run_id
        self._emit_fn = emit
        self._child_cancels: dict[str, Any] = {}
        self._cancel_lock = threading.Lock()
        self._kernel = SubtaskKernel(parent_budget,
                                     parent_id=parent_session_id,
                                     max_children=max_children)

    def _emit(self, kind: str, **payload: Any) -> None:
        """Tracing is an observer: its failures never change dispatch."""
        if self._emit_fn is None:
            return
        try:
            self._emit_fn(kind, dict(payload))
        except Exception:
            pass

    @property
    def refs(self) -> tuple[str, ...]:
        """父检查点可以引用的子运行引用。"""
        return tuple(f"subtask:{record.child_id}:{record.status}"
                     for record in self._kernel.records)

    def child_ids(self) -> tuple[str, ...]:
        """Every child this dispatcher has started, in start order."""
        with self._cancel_lock:
            return tuple(self._child_cancels)

    def cancel(self, child_id: str) -> bool:
        """Ask one child to stop at its next cooperative checkpoint.

        The parent keeps running; the child runtime observes its own event at
        turn boundaries and request checkpoints.  Returns False for an unknown
        child id.
        """
        with self._cancel_lock:
            event = self._child_cancels.get(child_id)
        if event is None:
            return False
        event.set()
        self._emit("subagent_cancelled", child_id=child_id)
        return True

    def cancel_all(self) -> int:
        """Cancel every child started by this dispatcher; returns how many."""
        with self._cancel_lock:
            events = list(self._child_cancels.values())
        for event in events:
            event.set()
        if events:
            self._emit("subagent_cancelled", child_id="*", count=len(events))
        return len(events)

    def dispatch(self, request: SubagentRequest) -> SubagentReceipt:
        """跑一个子会话并返回回执。"""
        child_id = request.label or f"child-{uuid4().hex[:8]}"
        started = time.monotonic()
        cancel_event = threading.Event()
        with self._cancel_lock:
            self._child_cancels[child_id] = cancel_event
        request = replace(request, cancel_event=cancel_event)
        self._emit("subagent_dispatched", child_id=child_id,
                   parent_run_id=self._parent_run_id,
                   max_request_attempts=request.max_request_attempts,
                   max_model_tokens=request.max_model_tokens)
        spec = self._kernel.reserve_child(
            child_id,
            requested_attempts=request.max_request_attempts,
            requested_tokens=request.max_model_tokens)
        budget = spec.budget
        self._emit("subagent_granted", child_id=child_id,
                   attempts=budget.max_attempts, tokens=budget.max_tokens)
        try:
            child = self._build_child(budget, child_id, request)
        except Exception as exc:
            # The child never started, so its reservation must go back to the
            # parent instead of staying reserved for a run that will not happen.
            self._kernel.record_failure(
                child_id, f"child could not start: {type(exc).__name__}: {exc}"[:300])
            raise
        result = child.runtime.run()
        status = getattr(result, "status", None)
        status_value = str(getattr(status, "value", status))
        summary = answer_text(result)
        # canonical outcome 只决定记账口径；receipt.status 仍保留原始 RunStatus。
        usage_hint = {
            "attempts": getattr(result, "request_attempts", None),
            "tokens": getattr(result, "accounted_model_tokens", None),
            "tool_uses": len(getattr(result, "tool_calls", ()) or ()),
        }
        detail = f"child run ended with {status_value}"
        outcome = outcome_for_run_status(status_value)
        if outcome == "completed":
            record = self._kernel.record_success(
                child_id, summary=summary, usage=usage_hint)
        elif outcome == "cancelled":
            record = self._kernel.record_parent_cancel(
                child_id, detail, usage=usage_hint)
        elif outcome == "timed_out":
            record = self._kernel.record_timeout(child_id, detail, usage=usage_hint)
        elif outcome == "killed":
            record = self._kernel.record_killed(child_id, detail, usage=usage_hint)
        else:
            record = self._kernel.record_failure(child_id, detail, usage=usage_hint)
        usage = dict(record.usage or {})
        receipt = SubagentReceipt(
            child_id=child_id,
            session_id=child.session_id,
            run_id=str(getattr(result, "run_id", "") or ""),
            status=status_value,
            summary=summary,
            turns=int(getattr(result, "turns", 0) or 0),
            usage=usage,
            payload=completion_payload(record),
            record=record,
        )
        self._emit("subagent_receipt", child_id=child_id, run_id=receipt.run_id,
                   status=status_value, turns=receipt.turns, usage=usage,
                   duration_seconds=round(time.monotonic() - started, 3))
        return receipt
