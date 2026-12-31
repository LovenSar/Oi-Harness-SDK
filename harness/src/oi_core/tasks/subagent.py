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
    role: str = ""
    metadata: Mapping[str, Any] | None = None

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
        if not isinstance(self.role, str):
            raise ValueError("role must be text")
        if self.metadata is not None and not isinstance(self.metadata, Mapping):
            raise ValueError("metadata must be a mapping or None")
        if self.metadata is not None:
            object.__setattr__(self, "metadata", dict(self.metadata))


@dataclass(frozen=True)
class ChildRuntime:
    """子运行时，以及它自己拥有的会话。"""

    runtime: Any
    session_id: str


#: Journal methods that write. Every one of them is re-declared below so a
#: sealed journal stops writing instead of forwarding; reads (for example
#: ``message_max_ordinal``) fall through ``__getattr__`` untouched.
class SealedJournal:
    """A child's journal that stops writing once the parent run closes.

    A child shares its parent's store, so a child that outlives the parent run
    would otherwise keep appending events, messages and checkpoints to a
    session that already reported a final status. Sealing is the structural
    half of parent/child isolation: after ``seal()`` every write is a no-op and
    reads still work, so the abandoned child cannot corrupt or extend parent
    state while it winds down.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._sealed = False
        self._condition = threading.Condition(threading.RLock())
        self._write_lock = threading.RLock()
        self._active_writes = 0

    def __getattr__(self, name: str) -> Any:
        # Only reads reach here: every write method is declared explicitly.
        if name == "_inner":
            raise AttributeError(name)
        return getattr(self._inner, name)

    @property
    def sealed(self) -> bool:
        with self._condition:
            return self._sealed

    @property
    def pending_writes(self) -> int:
        with self._condition:
            return self._active_writes

    def seal(self) -> bool:
        """Stop new writes and wait for writes already inside the store."""
        with self._condition:
            if self._sealed:
                return False
            self._sealed = True
            while self._active_writes:
                self._condition.wait()
            return True

    def seal_bounded(self, timeout: float) -> bool:
        """Stop new writes and bound the wait for an in-flight store call."""
        timeout = max(0.0, float(timeout))
        deadline = time.monotonic() + timeout
        with self._condition:
            self._sealed = True
            while self._active_writes:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(remaining)
            return True

    def _write(self, name: str, *args: Any, sealed_return: Any = None,
               **kwargs: Any) -> Any:
        with self._condition:
            if self._sealed:
                return sealed_return
            self._active_writes += 1
        try:
            with self._write_lock:
                with self._condition:
                    if self._sealed:
                        return sealed_return
                return getattr(self._inner, name)(*args, **kwargs)
        finally:
            with self._condition:
                self._active_writes -= 1
                self._condition.notify_all()

    def begin_run(self, *args: Any, **kwargs: Any) -> None:
        self._write("begin_run", *args, **kwargs)

    def commit_model_response(self, *args: Any, **kwargs: Any) -> None:
        self._write("commit_model_response", *args, **kwargs)

    def start_tool_calls(self, *args: Any, **kwargs: Any) -> None:
        self._write("start_tool_calls", *args, **kwargs)

    def record_approval_request(self, *args: Any, **kwargs: Any) -> None:
        self._write("record_approval_request", *args, **kwargs)

    def finish_tool_call(self, *args: Any, **kwargs: Any) -> None:
        self._write("finish_tool_call", *args, **kwargs)

    def commit_tool_results(self, *args: Any, **kwargs: Any) -> None:
        self._write("commit_tool_results", *args, **kwargs)

    def append_messages(self, *args: Any, **kwargs: Any) -> None:
        self._write("append_messages", *args, **kwargs)

    def append_event(self, event: Any = None, *args: Any, **kwargs: Any) -> Any:
        return self._write("append_event", event, *args,
                           sealed_return=event, **kwargs)

    def append_events(self, events: Any = (), *args: Any, **kwargs: Any) -> list:
        return self._write("append_events", events, *args,
                           sealed_return=[], **kwargs)

    def save_checkpoint(self, *args: Any, **kwargs: Any) -> int:
        return self._write("save_checkpoint", *args, sealed_return=0, **kwargs)

    def finish_run(self, *args: Any, **kwargs: Any) -> None:
        self._write("finish_run", *args, **kwargs)

    def create_session(self, *args: Any, **kwargs: Any) -> None:
        self._write("create_session", *args, **kwargs)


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
    error_kind: str = ""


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
        self._abandoned = threading.Event()
        self._seals: list[Any] = []
        self._forced = False
        self._resources: Any = None
        self._claimed = False
        self._parent_won = False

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

    def force_cancel(self) -> bool:
        """Cancel and report that the cooperative rung did not work.

        The provider abort itself lives outside the future (the child's adapter
        or transport owns the socket), so this only makes the escalation
        observable: ``forced`` is True once the parent stopped relying on
        checkpoints. Returns False when the child already finished.
        """
        with self._lock:
            if self._done.is_set():
                return False
            self._cancel_event.set()
            self._forced = True
            return True

    @property
    def forced(self) -> bool:
        """True once the parent escalated past cooperative cancellation."""
        return self._forced

    @property
    def cancelled(self) -> bool:
        """True once cancellation was requested, however the child reacted."""
        return self._cancel_event.is_set()

    @property
    def abandoned(self) -> bool:
        """True once the parent stopped waiting and isolated this child."""
        return self._abandoned.is_set()

    def _track_seal(self, seal: Any) -> None:
        with self._lock:
            self._seals.append(seal)

    def _bind_resources(self, resources: Any) -> None:
        with self._lock:
            self._resources = resources

    def claim_terminal(self) -> bool:
        """Atomically claim the right to record this child's one terminal outcome.

        A close race is real: the parent can abandon a child in the same instant
        the child thread finishes on its own. Both want to write the single
        child record the kernel allows, so exactly one must win.
        """
        resources = self._resources
        if resources is None:
            with self._lock:
                if self._claimed:
                    return False
                self._claimed = True
                return True
        return resources.claim_terminal()

    @property
    def terminal_claimed(self) -> bool:
        resources = self._resources
        if resources is None:
            with self._lock:
                return self._claimed
        return resources.terminal_claimed

    def abandon(self) -> bool:
        """Isolate the child from parent resources and stop waiting for it.

        职责：置「已抛弃」标记并封住所有已登记的父资源（子预算、子日志）。
        前置：调用方已经请求过取消。易误解点：本方法**不**等子线程退出，也
        不中止已经在飞的 provider 读——那是 ``cancel`` 加供应商强制中断的职责。
        它能保证的是：父 run 收尾后，这个子线程再也不能花钱、写日志或改父
        会话，所以父可以安全地不等它。

        返回 True 仅当父**赢下**终态归属并因此封住了资源；返回 False 有两种
        情况，调用方必须区分：已经抛弃过，或者 child 抢在父前面记了自己的终态
        （此时不能封预算——那会结算一笔从未预留过的额度，也不能改写成 killed）。
        """
        if self._abandoned.is_set():
            return False
        if not self.claim_terminal():
            # The child recorded its own terminal outcome; keep it.
            self._abandoned.set()
            return False
        with self._lock:
            seals = tuple(self._seals)
        for seal in seals:
            try:
                seal()
            except Exception:
                pass
        self._abandoned.set()
        self._parent_won = True
        return True

    @property
    def abandoned_by_parent(self) -> bool:
        """True when the parent, not the child, wrote this child's terminal outcome."""
        return self._parent_won

    @property
    def side_effect_unknown(self) -> bool:
        resources = self._resources
        return bool(getattr(resources, "side_effect_unknown", False))

    def result(self, timeout: float | None = None) -> SubagentReceipt:
        """Block until the child finishes and return its receipt.

        Raises the child's own exception when it failed, and ``TimeoutError``
        when the wait expires first. An abandoned child never produces a
        receipt, so it raises ``TimeoutError`` instead of blocking forever.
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


_RESOURCE_CLOSE_GRACE_SECONDS = 0.25


class ParentResources:
    """What one child borrows from its parent run, and how to take it back.

    The child runtime borrows a parent-owned budget and journal store. Cancellation
    alone is a request, so ``revoke`` closes admission and seals registered
    journals. Seal waits are bounded; if a write is already inside the store when
    the wait expires, the outcome remains unknown and its quota stays reserved.
    No new write can start after sealing. Registration is idempotent and
    revocation is one-way.
    """

    def __init__(self, budget: RequestAttemptBudget) -> None:
        if not isinstance(budget, RequestAttemptBudget):
            raise TypeError("budget must be a RequestAttemptBudget")
        self._budget = budget
        self._lock = threading.Lock()
        self._journals: list[SealedJournal] = []
        self._revoked = False
        self._revoked_reason = ""
        self._side_effect_unknown = False
        self._terminal_claimed = False

    @property
    def budget(self) -> RequestAttemptBudget:
        return self._budget

    @property
    def revoked(self) -> bool:
        return self._revoked

    @property
    def revoked_reason(self) -> str:
        return self._revoked_reason

    @property
    def side_effect_unknown(self) -> bool:
        with self._lock:
            return self._side_effect_unknown

    def claim_terminal(self) -> bool:
        """Claim the right to write this child's single terminal outcome.

        The parent may abandon a child in the same instant the child thread
        finishes by itself. The kernel allows exactly one child record, so both
        sides funnel through this claim instead of racing each other into a
        "child outcome was already recorded" error.
        """
        with self._lock:
            if self._terminal_claimed:
                return False
            self._terminal_claimed = True
            return True

    @property
    def terminal_claimed(self) -> bool:
        return self._terminal_claimed

    def seal_journal(self, journal: Any) -> SealedJournal | None:
        """Wrap a shared journal so it stops writing when this child is revoked.

        Returns the wrapper to hand to the child runtime, or ``None`` when there
        is no journal to seal. A journal that is already sealed is reused, so
        nested children cannot stack wrappers.
        """
        if journal is None:
            return None
        if isinstance(journal, SealedJournal):
            sealed = journal
        else:
            sealed = SealedJournal(journal)
        with self._lock:
            if not any(existing is sealed for existing in self._journals):
                self._journals.append(sealed)
            revoked = self._revoked
            reason = self._revoked_reason
        if revoked and not sealed.seal_bounded(_RESOURCE_CLOSE_GRACE_SECONDS):
            with self._lock:
                self._side_effect_unknown = True
        return sealed

    def revoke(self, reason: str = "parent_closed") -> int:
        """Fence child resources with bounded waits; return tokens charged."""
        with self._lock:
            if self._revoked:
                return 0
            self._revoked = True
            self._revoked_reason = reason
            journals = tuple(self._journals)
        deadline = time.monotonic() + _RESOURCE_CLOSE_GRACE_SECONDS
        for sealed in journals:
            remaining = max(0.0, deadline - time.monotonic())
            if not sealed.seal_bounded(remaining):
                with self._lock:
                    self._side_effect_unknown = True
        try:
            bounded_revoke = getattr(self._budget, "revoke_bounded", None)
            if callable(bounded_revoke):
                charged, settled = bounded_revoke(
                    reason, timeout=_RESOURCE_CLOSE_GRACE_SECONDS)
                if not settled:
                    with self._lock:
                        self._side_effect_unknown = True
                return charged
            return self._budget.revoke(reason)
        except Exception:
            with self._lock:
                self._side_effect_unknown = True
            return 0


@dataclass(frozen=True)
class _PreparedChild:
    """Budget, cancel event and runtime for one child, ready to run."""

    child_id: str
    started: float
    request: SubagentRequest
    child: ChildRuntime
    cancel_event: threading.Event
    resources: ParentResources


#: How long a child gets to wind down at each rung of the close ladder, in
#: seconds. Cooperative shutdown is the common path, so it gets the longer
#: grace period; the second rung only has to outlast a socket-cancel wakeup.
_COOPERATIVE_GRACE_SECONDS = 2.0
_FORCED_GRACE_SECONDS = 1.0


class SubagentDispatcher:
    """在父预算内运行同进程子会话。"""

    def __init__(self, parent_budget: RequestAttemptBudget, *,
                 build_child: ChildBuilder,
                 parent_session_id: str = "", parent_run_id: str = "",
                 max_children: int = 4,
                 emit: Callable[[str, Mapping[str, Any]], None] | None = None,
                 interrupt_child: Callable[[str], Any] | None = None):
        if not isinstance(parent_budget, RequestAttemptBudget):
            raise TypeError("parent_budget must be a RequestAttemptBudget")
        if not callable(build_child):
            raise TypeError("build_child must be callable")
        if emit is not None and not callable(emit):
            raise TypeError("emit must be callable or None")
        if interrupt_child is not None and not callable(interrupt_child):
            raise TypeError("interrupt_child must be callable or None")
        self._parent_budget = parent_budget
        self._build_child = build_child
        self._interrupt_hook = interrupt_child
        self._parent_session_id = parent_session_id
        self._parent_run_id = parent_run_id
        self._emit_fn = emit
        self._child_cancels: dict[str, Any] = {}
        self._child_runtimes: dict[str, Any] = {}
        # Futures by child_id, so the close ladder can reach a handle the
        # bridge did not keep (dispatch_many failure paths drop theirs).
        self._registry: dict[str, SubagentFuture] = {}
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

    def child_status(self, child_id: str) -> str:
        """父账本为该子运行记录的终态，没有记录时返回空串。"""
        for record in self._kernel.records:
            if record.child_id == child_id:
                return str(record.status or "")
        return ""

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

    def interrupt(self, child_id: str) -> bool:
        """Force-abort a child's in-flight provider read.

        Cooperative cancellation only lands at a turn or request checkpoint, so
        a child blocked inside one provider read can ignore it indefinitely.
        Two things happen here, because either alone is insufficient: the future
        records that the parent escalated (``forced``), and the bridge-supplied
        hook — the only code that can reach a child's transport — aborts the
        socket if it can. Returns True when a provider abort was actually
        attempted and succeeded; False means only the escalation was recorded.
        """
        future = self._registry.get(child_id)
        if future is not None:
            future.force_cancel()
        hook = self._interrupt_hook
        if hook is None:
            return False
        with self._cancel_lock:
            if child_id not in self._active_children:
                return False
        try:
            interrupted = bool(hook(child_id))
        except Exception:
            return False
        if interrupted:
            self._emit("subagent_interrupted", child_id=child_id)
        return interrupted

    def abandon(self, child_id: str, reason: str = "parent_closed") -> bool:
        """Give up on one child and isolate it from parent resources.

        This is the last rung: after cancellation and forced interruption fail,
        the parent stops waiting. A cleanly fenced child is ``killed``; an
        unresolved parent-side effect becomes ``needs_reconciliation`` and keeps
        its parent quota reservation occupied. See ``SubagentFuture.abandon``.
        """
        with self._cancel_lock:
            future = self._registry.get(child_id)
            runtime = self._child_runtimes.get(child_id)
        if future is None or future.done() or not future.abandon():
            return False
        tree_unreaped = bool(
            getattr(runtime, "process_supervised", False)
            and not getattr(runtime, "reaped", False))
        side_effect_unknown = bool(
            getattr(runtime, "side_effect_unknown", False)
            or future.side_effect_unknown or tree_unreaped)
        detail = f"abandoned at parent close: {reason}"
        if tree_unreaped:
            detail += "; worker process tree was not confirmed reaped"
        if side_effect_unknown:
            detail += "; parent-side effect outcome is unknown"
        try:
            if side_effect_unknown:
                self._kernel.record_needs_reconciliation(
                    child_id, detail[:300], settle_budget=False,
                    capture_usage=False)
            else:
                self._kernel.record_killed(child_id, detail[:300])
        except Exception:
            pass
        with self._cancel_lock:
            self._active_children.discard(child_id)
            self._registry.pop(child_id, None)
        self._emit("subagent_abandoned", child_id=child_id, reason=reason)
        return True

    def close_children(self, futures: list[SubagentFuture] | tuple[SubagentFuture, ...],
                       *, cooperative_grace: float = _COOPERATIVE_GRACE_SECONDS,
                       forced_grace: float = _FORCED_GRACE_SECONDS,
                       scoped_cancel: bool = False) -> None:
        """Close a run's children on an escalating ladder, then return.

        职责：请求取消 → 有界等协作退出 → 强制中断并回收 OS worker → 有界再等 →
        抛弃并隔离。前置：``futures`` 来自本 dispatcher。若 parent-owned handler
        或在途 journal 写入无法取消，worker 仍先回收，回执进入
        ``needs_reconciliation``，并保留未结算 quota；父不会把它记作干净完成。
        ``abandon()`` 单独调用也会封住新预算和新 journal 写入。
        """
        pending = [future for future in futures if not future.done()]
        if not pending:
            return
        if scoped_cancel:
            for future in pending:
                self.cancel(future.child_id)
        else:
            self.cancel_all()
        pending = [future for future in pending
                   if not self._wait_future(future, cooperative_grace)]
        if not pending:
            return
        for future in pending:
            self.interrupt(future.child_id)
        pending = [future for future in pending
                   if not self._wait_future(future, forced_grace)]
        for future in pending:
            self.abandon(future.child_id)

    def _wait_future(self, future: SubagentFuture, timeout: float) -> bool:
        """Wait up to ``timeout``; True when the child reached a terminal state."""
        try:
            future.result(timeout=timeout)
        except TimeoutError:
            return future.done()
        except BaseException:
            return True
        return True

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
        # Isolation is registered before the thread exists: the child borrows the
        # parent budget and journal, so abandoning it must seal both even if the
        # parent gives up before the thread is ever scheduled.
        future._track_seal(prepared.resources.revoke)
        future._bind_resources(prepared.resources)
        with self._cancel_lock:
            self._registry[prepared.child_id] = future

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
                    f"child thread could not start: {type(exc).__name__}: {exc}"[:300],
                    usage={"attempts": 0, "tokens": 0})
            except Exception:
                pass
            finally:
                with self._cancel_lock:
                    self._active_children.discard(prepared.child_id)
                    self._child_cancels.pop(prepared.child_id, None)
                    self._child_runtimes.pop(prepared.child_id, None)
                    self._registry.pop(prepared.child_id, None)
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
        resources = ParentResources(budget)
        try:
            child = self._build_child(budget, child_id, request)
        except Exception as exc:
            # The child never started, so its reservation must go back to the
            # parent instead of staying reserved for a run that will not happen.
            try:
                self._kernel.record_failure(
                    child_id,
                    f"child could not start: {type(exc).__name__}: {exc}"[:300],
                    usage={"attempts": 0, "tokens": 0})
            finally:
                with self._cancel_lock:
                    self._active_children.discard(child_id)
            raise
        with self._cancel_lock:
            self._child_runtimes[child_id] = child.runtime
        # Isolation is enforced here, not in the bridge: whatever journal the
        # builder installed becomes sealed, so an abandoned child cannot keep
        # appending to the parent store after the parent reported its status.
        journal = getattr(child.runtime, "journal", None)
        sealed = resources.seal_journal(journal)
        if sealed is not None and sealed is not journal:
            try:
                child.runtime.journal = sealed
            except Exception:
                pass
        return _PreparedChild(child_id=child_id, started=started,
                              request=request, child=child,
                              cancel_event=cancel_event, resources=resources)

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
                if not prepared.resources.claim_terminal():
                    self._emit("subagent_late_result", child_id=child_id,
                               status="killed")
                    return self._abandoned_receipt(prepared, "killed", "")
                side_effect_unknown = bool(
                    getattr(exc, "side_effect_unknown", False))
                detail = f"child run raised {type(exc).__name__}: {exc}"
                if side_effect_unknown:
                    detail += "; side effect outcome is unknown"
                if getattr(exc, "terminated", False):
                    try:
                        if side_effect_unknown:
                            record = self._kernel.record_needs_reconciliation(
                                child_id, detail[:300], settle_budget=False,
                                capture_usage=False)
                        elif prepared.cancel_event.is_set():
                            record = self._kernel.record_parent_cancel(
                                child_id, detail[:300])
                        else:
                            record = self._kernel.record_killed(child_id, detail[:300])
                    except Exception:
                        raise
                    summary = ("child worker terminated; side effect outcome is unknown"
                               if side_effect_unknown else
                               "child worker terminated by its parent")
                    receipt = SubagentReceipt(
                        child_id=child_id,
                        session_id=prepared.child.session_id,
                        run_id="",
                        status=record.status or "killed",
                        summary=summary,
                        turns=0,
                        usage=dict(record.usage or {}),
                        payload=completion_payload(record),
                        record=record,
                    )
                    self._emit(
                        "subagent_receipt", child_id=child_id, run_id="",
                        status=receipt.status, turns=0, usage=receipt.usage,
                        duration_seconds=round(time.monotonic() - prepared.started, 3))
                    return receipt
                usage_hint = ({"attempts": 0, "tokens": 0}
                              if getattr(exc, "not_started", False) else None)
                try:
                    if side_effect_unknown:
                        self._kernel.record_needs_reconciliation(
                            child_id, detail[:300], usage=usage_hint,
                            settle_budget=False, capture_usage=False)
                    else:
                        self._kernel.record_failure(
                            child_id, detail[:300], usage=usage_hint)
                except Exception:
                    pass
                raise
            status = getattr(result, "status", None)
            status_value = str(getattr(status, "value", status))
            raw_error_kind = getattr(result, "error_kind", "")
            error_kind = str(
                getattr(raw_error_kind, "value", raw_error_kind) or ""
            ).strip()
            summary = answer_text(result)
            if not prepared.resources.claim_terminal():
                # The parent already closed this child and recorded its terminal
                # outcome. Its late result must not overwrite that record or
                # publish a receipt for a run the parent no longer owns.
                self._emit("subagent_late_result", child_id=child_id,
                           status=status_value)
                return self._abandoned_receipt(prepared, status_value, summary)
            # canonical outcome 只决定记账口径；receipt.status 仍保留原始 RunStatus。
            tool_uses = getattr(result, "tool_uses", None)
            if tool_uses is None:
                tool_uses = len(getattr(result, "tool_calls", ()) or ())
            token_usage = getattr(result, "accounted_model_tokens", None)
            if token_usage is None:
                input_tokens = getattr(result, "input_tokens", None)
                output_tokens = getattr(result, "output_tokens", None)
                if (type(input_tokens) is int and type(output_tokens) is int):
                    token_usage = input_tokens + output_tokens
            usage_hint = {
                "attempts": getattr(result, "request_attempts", None),
                "tokens": token_usage,
                "tool_uses": tool_uses,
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
            elif outcome == "blocked":
                record = self._kernel.record_blocked(child_id, detail, usage=usage_hint)
            elif outcome == "needs_reconciliation":
                record = self._kernel.record_needs_reconciliation(
                    child_id, detail, usage=usage_hint)
            else:
                record = self._kernel.record_failure(child_id, detail, usage=usage_hint)
            usage = dict(record.usage or {})
            receipt_status = (record.status or "failed"
                              if status_value == "completed"
                              and record.status != "completed" else status_value)
            receipt = SubagentReceipt(
                child_id=child_id,
                session_id=prepared.child.session_id,
                run_id=str(getattr(result, "run_id", "") or ""),
                status=receipt_status,
                summary=summary,
                turns=int(getattr(result, "turns", 0) or 0),
                usage=usage,
                payload=completion_payload(record),
                record=record,
                error_kind=error_kind,
            )
            self._emit("subagent_receipt", child_id=child_id, run_id=receipt.run_id,
                       status=receipt_status, turns=receipt.turns, usage=usage,
                       duration_seconds=round(time.monotonic() - prepared.started, 3))
            return receipt
        finally:
            with self._cancel_lock:
                self._active_children.discard(child_id)

    def _abandoned_receipt(self, prepared: _PreparedChild, status_value: str,
                           summary: str) -> SubagentReceipt:
        """Receipt for a child whose parent already recorded it as abandoned.

        The status is ``killed`` on purpose: the run finished after the parent
        stopped owning it, so reporting the child's own status would let a
        closed run look successful in the parent's ledger.
        """
        record = next((item for item in self._kernel.records
                       if item.child_id == prepared.child_id), None)
        if record is None:
            record = ChildRecord(prepared.child_id, "killed",
                                 "abandoned at parent close", status="killed")
        return SubagentReceipt(
            child_id=prepared.child_id,
            session_id=prepared.child.session_id,
            run_id="",
            status=record.status or "killed",
            summary=summary,
            turns=0,
            usage=dict(record.usage or {}),
            payload=completion_payload(record),
            record=record,
        )
