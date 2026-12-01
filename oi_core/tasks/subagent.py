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


class SubagentFuture:
    """A child running in a background thread.

    ``dispatch_async`` returns this handle immediately. ``result`` blocks only
    when the caller actually needs the receipt, while ``done`` and ``cancel``
    never block, so a parent can keep working or stop a child mid-run.
    """

    def __init__(self, *, child_id: str, session_id: str,
                 cancel_event: threading.Event) -> None:
        self.child_id = child_id
        self.session_id = session_id
        self._cancel_event = cancel_event
        self._thread: threading.Thread | None = None
        self._done = threading.Event()
        self._lock = threading.Lock()
        self._receipt: SubagentReceipt | None = None
        self._error: BaseException | None = None

    def _attach(self, thread: threading.Thread) -> None:
        self._thread = thread

    def _resolve(self, *, receipt: SubagentReceipt | None = None,
                 error: BaseException | None = None) -> None:
        with self._lock:
            if self._done.is_set():
                return
            self._receipt = receipt
            self._error = error
            self._done.set()

    def done(self) -> bool:
        """True once the child has finished, successfully or not."""
        return self._done.is_set()

    def cancel(self) -> bool:
        """Ask a still-running child to stop at its next checkpoint."""
        with self._lock:
            if self._done.is_set():
                return False
            self._cancel_event.set()
            return True

    def result(self, timeout: float | None = None) -> SubagentReceipt:
        """Block until the child finishes and return its receipt.

        Raises the child's own exception when it failed, and ``TimeoutError``
        when the wait expires first.
        """
        if not self._done.wait(timeout):
            raise TimeoutError(
                f"subagent {self.child_id} did not finish in {timeout}s")
        with self._lock:
            error = self._error
            receipt = self._receipt
        if error is not None:
            raise error
        if receipt is None:
            raise RuntimeError(f"subagent {self.child_id} produced no receipt")
        return receipt


ChildBuilder = Callable[[RequestAttemptBudget, str, SubagentRequest], ChildRuntime]


@dataclass(frozen=True)
class _PreparedChild:
    """Budget, cancel event and runtime for one child, ready to run."""

    child_id: str
    started: float
    request: SubagentRequest
    child: ChildRuntime
    cancel_event: threading.Event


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
        # Every child id this dispatcher has accepted. The kernel keys child
        # records and budgets by child_id, so an id stays reserved for the
        # dispatcher's lifetime; finished children remain for tracing.
        self._active_children: set[str] = set()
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
        """Ask one active child to stop at its next cooperative checkpoint.

        The parent keeps running; the child runtime observes its own event at
        turn boundaries and request checkpoints. Returns False for an unknown
        or already-finished child.
        """
        with self._cancel_lock:
            if child_id not in self._active_children:
                return False
            event = self._child_cancels.get(child_id)
            if event is None:
                return False
            event.set()
        self._emit("subagent_cancelled", child_id=child_id)
        return True

    def cancel_all(self) -> int:
        """Cancel every active child; returns how many requests were sent."""
        with self._cancel_lock:
            child_ids = [child_id for child_id in self._active_children
                         if child_id in self._child_cancels]
            events = [self._child_cancels[child_id] for child_id in child_ids]
            for event in events:
                event.set()
        if events:
            self._emit("subagent_cancelled", child_id="*", count=len(events))
        return len(events)

    def dispatch(self, request: SubagentRequest) -> SubagentReceipt:
        """跑一个子会话并返回回执（同步便捷入口）。"""
        return self.dispatch_async(request).result()

    def dispatch_async(self, request: SubagentRequest) -> SubagentFuture:
        """在后台线程启动一个子会话，立即返回句柄。

        预算预留与子运行时的构建仍在调用线程完成，因为这两步不发起模型
        请求；真正的 ``runtime.run()`` 放进后台线程，父可以继续干活或轮询。
        """
        prepared = self._prepare(request)
        future = SubagentFuture(child_id=prepared.child_id,
                                session_id=prepared.child.session_id,
                                cancel_event=prepared.cancel_event)

        def run() -> None:
            try:
                receipt = self._run_prepared(prepared)
            except BaseException as exc:  # surfaced through the future
                future._resolve(error=exc)
            else:
                future._resolve(receipt=receipt)

        thread = threading.Thread(target=run,
                                  name=f"subagent-{prepared.child_id}",
                                  daemon=True)
        future._attach(thread)
        try:
            thread.start()
        except BaseException as exc:
            try:
                self._kernel.record_failure(
                    prepared.child_id,
                    f"child thread could not start: {type(exc).__name__}: {exc}"[:300])
            except Exception:
                pass
            finally:
                with self._cancel_lock:
                    self._active_children.discard(prepared.child_id)
                    self._child_cancels.pop(prepared.child_id, None)
            future._resolve(error=exc)
            raise
        return future

    def dispatch_many(self, requests: list[SubagentRequest]) -> list[SubagentFuture]:
        """并行启动多个子会话，每个输入都对应一个可等待句柄。

        A bad request or a full concurrency limit is stored on that request's
        future instead of aborting the collection and hiding earlier futures.
        """
        futures: list[SubagentFuture] = []
        for request in requests:
            child_id = request.label or f"child-{uuid4().hex[:8]}"
            normalized = replace(request, label=child_id)
            try:
                future = self.dispatch_async(normalized)
            except Exception as exc:
                future = SubagentFuture(
                    child_id=child_id, session_id="",
                    cancel_event=threading.Event())
                future._resolve(error=exc)
            futures.append(future)
        return futures

    def _prepare(self, request: SubagentRequest) -> _PreparedChild:
        """预留预算并构建子运行时，但不执行。"""
        child_id = request.label or f"child-{uuid4().hex[:8]}"
        cancel_event = threading.Event()
        with self._cancel_lock:
            if child_id in self._child_cancels:
                raise ValueError(
                    f"subagent label {child_id!r} has already been used")
            self._active_children.add(child_id)
            self._child_cancels[child_id] = cancel_event
        request = replace(request, cancel_event=cancel_event)
        started = time.monotonic()
        self._emit("subagent_dispatched", child_id=child_id,
                   parent_run_id=self._parent_run_id,
                   max_request_attempts=request.max_request_attempts,
                   max_model_tokens=request.max_model_tokens)
        try:
            spec = self._kernel.reserve_child(
                child_id,
                requested_attempts=request.max_request_attempts,
                requested_tokens=request.max_model_tokens)
        except Exception:
            with self._cancel_lock:
                self._active_children.discard(child_id)
                self._child_cancels.pop(child_id, None)
            raise
        budget = spec.budget
        self._emit("subagent_granted", child_id=child_id,
                   attempts=budget.max_attempts, tokens=budget.max_tokens)
        try:
            child = self._build_child(budget, child_id, request)
        except Exception as exc:
            # The child never started, so its reservation must go back to the
            # parent instead of staying reserved for a run that will not happen.
            try:
                self._kernel.record_failure(
                    child_id,
                    f"child could not start: {type(exc).__name__}: {exc}"[:300])
            finally:
                with self._cancel_lock:
                    self._active_children.discard(child_id)
            raise
        return _PreparedChild(child_id=child_id, started=started,
                              request=request, child=child,
                              cancel_event=cancel_event)

    def _run_prepared(self, prepared: _PreparedChild) -> SubagentReceipt:
        """执行已经准备好的子运行时，并把结果记入父账本。"""
        child_id = prepared.child_id
        try:
            try:
                result = prepared.child.runtime.run()
                with self._cancel_lock:
                    self._active_children.discard(child_id)
            except BaseException as exc:
                with self._cancel_lock:
                    self._active_children.discard(child_id)
                # The run raised before producing a result; release the
                # reservation so the parent can start another child.
                try:
                    self._kernel.record_failure(
                        child_id,
                        f"child run raised {type(exc).__name__}: {exc}"[:300])
                except Exception:
                    pass
                raise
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
                session_id=prepared.child.session_id,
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
                       duration_seconds=round(time.monotonic() - prepared.started, 3))
            return receipt
        finally:
            with self._cancel_lock:
                self._active_children.discard(child_id)
