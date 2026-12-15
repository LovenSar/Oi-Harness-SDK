"""Spawn-safe process supervision for one isolated subagent run.

The child receives a versioned JSON launch payload. Parent-only authority such
as the run budget and tool executor stays behind the RPC handler; private
runtime configuration is passed only through process memory and is never
written to a task file or included in logs.
"""
from __future__ import annotations

from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
import importlib
import json
import multiprocessing
import os
import signal
import subprocess
import threading
import time
from typing import Any, Callable, Mapping
from uuid import uuid4

from ..process_lifetime import WindowsProcessJob

WORKER_CONTRACT_VERSION = 1
MAX_WORKER_FRAME_BYTES = 8 * 1024 * 1024
_WORKER_POLL_SECONDS = 0.05
_WORKER_REAP_GRACE_SECONDS = 1.0
_WORKER_THREAD_JOIN_SECONDS = 1.0


class ProcessWorkerError(RuntimeError):
    """A process worker failed without exposing its launch configuration."""

    def __init__(self, message: str, *, not_started: bool = False,
                 terminated: bool = False,
                 side_effect_unknown: bool = False) -> None:
        super().__init__(message)
        self.not_started = not_started
        self.terminated = terminated
        self.side_effect_unknown = side_effect_unknown


class WorkerNotStartedError(ProcessWorkerError):
    """The worker was not released to execute its factory."""

    def __init__(self, message: str) -> None:
        super().__init__(message, not_started=True)


class WorkerCrashedError(ProcessWorkerError):
    """The worker exited without a valid terminal result."""

    def __init__(self, message: str, *, side_effect_unknown: bool = False) -> None:
        super().__init__(message, side_effect_unknown=side_effect_unknown)


class WorkerTerminatedError(ProcessWorkerError):
    """The parent force-terminated the worker and reaped its process tree."""

    def __init__(self, message: str, *, side_effect_unknown: bool = False) -> None:
        super().__init__(message, terminated=True,
                         side_effect_unknown=side_effect_unknown)


class WorkerProtocolError(ProcessWorkerError):
    """A worker sent an invalid or out-of-sequence IPC frame."""


class WorkerBrokerError(ProcessWorkerError):
    """A parent-owned budget, policy, journal or tool operation was rejected."""


@dataclass(frozen=True)
class ProcessWorkerSpec:
    """JSON-safe launch descriptor; secret values belong in private_config."""

    factory: str
    child_id: str
    parent_run_id: str
    generation: str
    payload: Mapping[str, Any]
    launch_nonce: str = field(default_factory=lambda: uuid4().hex)

    def to_json(self) -> str:
        for name in ("factory", "child_id", "parent_run_id", "generation",
                     "launch_nonce"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be non-empty text")
        if ":" not in self.factory or any(char.isspace() for char in self.factory):
            raise ValueError("factory must use the module:callable form")
        if not isinstance(self.payload, Mapping):
            raise TypeError("payload must be a JSON object")
        body = {
            "contract_version": WORKER_CONTRACT_VERSION,
            "factory": self.factory,
            "child_id": self.child_id,
            "parent_run_id": self.parent_run_id,
            "generation": self.generation,
            "launch_nonce": self.launch_nonce,
            "payload": dict(self.payload),
        }
        encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":"),
                             allow_nan=False)
        if len(encoded.encode("utf-8")) > MAX_WORKER_FRAME_BYTES:
            raise ValueError("worker launch payload exceeds the size limit")
        return encoded


@dataclass(frozen=True)
class ProcessRunResult:
    """Small result returned to the parent; the child journal stores full history."""

    status: str
    summary: str
    turns: int
    tool_uses: int
    run_id: str
    request_attempts: int
    max_request_attempts: int | None
    max_model_tokens: int | None
    accounted_model_tokens: int | None
    input_tokens: int | None
    output_tokens: int | None
    usage_complete: bool
    error: str = ""
    error_kind: str = ""
    retryable: bool | None = None

    @property
    def messages(self) -> list[dict[str, str]]:
        return ([{"role": "assistant", "content": self.summary}]
                if self.summary else [])


@dataclass(frozen=True)
class WorkerProduct:
    """Runtime plus optional child-owned cleanup, returned by a spawn factory."""

    runtime: Any
    cleanup: Callable[[], None] | None = None


class WorkerChannel:
    """Serialized child-to-parent RPC and event channel."""

    def __init__(self, connection: Any, identity: Mapping[str, Any],
                 cancel_event: Any) -> None:
        self._connection = connection
        self._identity = dict(identity)
        self._cancel_event = cancel_event
        self._sequence = 0
        self._lock = threading.Lock()

    def request(self, operation: str, payload: Mapping[str, Any] | None = None) -> Any:
        if not isinstance(operation, str) or not operation:
            raise ValueError("worker RPC operation must be non-empty text")
        with self._lock:
            sequence = self._next_sequence()
            self._send({"type": "rpc", "operation": operation,
                        "sequence": sequence, "payload": dict(payload or {})})
            while True:
                if self._connection.poll(_WORKER_POLL_SECONDS):
                    response = _receive(self._connection)
                    _validate_identity(response, self._identity)
                    if (response.get("type") != "response"
                            or response.get("sequence") != sequence):
                        raise WorkerProtocolError("parent RPC response did not match request")
                    if response.get("ok") is not True:
                        error_type = str(response.get("error_type") or "BrokerRejected")
                        raise WorkerBrokerError(f"parent rejected {operation}: {error_type}")
                    return response.get("payload")
                if self._cancel_event.is_set():
                    # Keep the RPC open for a bounded parent response. The parent
                    # supervisor force-terminates this process after its grace period.
                    continue

    def emit(self, event: Mapping[str, Any]) -> None:
        with self._lock:
            sequence = self._next_sequence()
            self._send({"type": "event", "sequence": sequence,
                        "payload": dict(event)})

    def started(self) -> None:
        with self._lock:
            sequence = self._next_sequence()
            self._send({"type": "started", "sequence": sequence,
                        "payload": {}})

    def complete(self, result: Any) -> None:
        with self._lock:
            sequence = self._next_sequence()
            self._send({"type": "result", "sequence": sequence,
                        "payload": _serialize_result(result)})

    def fail(self, error_type: str) -> None:
        with self._lock:
            sequence = self._next_sequence()
            self._send({"type": "error", "sequence": sequence,
                        "payload": {"error_type": str(error_type)[:120]}})

    def _next_sequence(self) -> int:
        self._sequence += 1
        return self._sequence

    def _send(self, message: Mapping[str, Any]) -> None:
        body = {**self._identity, **dict(message)}
        self._connection.send_bytes(_encode(body))


class ProcessWorkerRuntime:
    """Run one subagent under a spawn process and supervise its descendants."""

    process_supervised = True

    def __init__(self, spec: ProcessWorkerSpec, *, private_config: Any = None,
                 cancel_event: Any, child_budget: Any,
                 on_rpc: Callable[[str, Mapping[str, Any]], Any],
                 on_event: Callable[[Mapping[str, Any]], None] | None = None,
                 on_start: Callable[[], None] | None = None) -> None:
        if not isinstance(spec, ProcessWorkerSpec):
            raise TypeError("spec must be a ProcessWorkerSpec")
        if not callable(getattr(cancel_event, "is_set", None)):
            raise TypeError("cancel_event must expose is_set()")
        if child_budget is None or not callable(on_rpc):
            raise TypeError("a parent budget and RPC handler are required")
        if on_event is not None and not callable(on_event):
            raise TypeError("on_event must be callable or None")
        if on_start is not None and not callable(on_start):
            raise TypeError("on_start must be callable or None")
        self.spec = spec
        self._spec_json = spec.to_json()
        # Deliberately omitted from ProcessWorkerSpec, reprs and log messages.
        self._private_config = private_config
        self._parent_cancel = cancel_event
        self._child_budget = child_budget
        self._on_rpc = on_rpc
        self._on_event = on_event
        self._on_start = on_start
        self._lock = threading.RLock()
        self._reap_lock = threading.RLock()
        self._process: Any = None
        self._connection: Any = None
        self._startup_gate: Any = None
        self._worker_cancel: Any = None
        self._watchdog_send: Any = None
        self._job: WindowsProcessJob | None = None
        self._job_attached = False
        self._job_reap_confirmed = False
        self._fenced = False
        self._forced = False
        self._terminal_claimed = False
        self._active_tool_rpc = False
        self._active_journal_rpc = False
        self._active_budget_rpc = False
        self._active_event_callback = False
        self._side_effect_unknown = False
        self._budget_revoke_started = False
        self._budget_revoke_done = threading.Event()
        self._budget_revoke_failed = False
        self._last_sequence = 0
        self._budget_request_sequence = 0
        self._active_budget_request: int | None = None
        self._run_complete = threading.Event()
        self._run_claimed = False
        self._monitor_thread: threading.Thread | None = None
        self._worker_pid: int | None = None
        self._factory_started = False
        self._process_starting = False
        self._process_reaped = False
        self._process_tree_reaped = False
        self._process_closed = False

    @property
    def worker_pid(self) -> int | None:
        return self._worker_pid

    @property
    def factory_started(self) -> bool:
        with self._lock:
            return self._factory_started

    @property
    def reaped(self) -> bool:
        return (self._process is None
                or (not self._process_starting and self._process_reaped
                    and self._process_tree_reaped))

    @property
    def side_effect_unknown(self) -> bool:
        with self._lock:
            return (self._side_effect_unknown or self._active_tool_rpc
                    or self._active_journal_rpc or self._active_event_callback)

    def run(self) -> ProcessRunResult:
        """Start once behind a gate, broker requests, then wait for OS reaping."""
        with self._lock:
            if self._run_claimed:
                raise ProcessWorkerError("a ProcessWorkerRuntime can run only once")
            self._run_claimed = True
        if self._parent_cancel.is_set():
            raise WorkerNotStartedError("parent cancelled before worker start")
        context = multiprocessing.get_context("spawn")
        parent_connection, child_connection = context.Pipe(duplex=True)
        watchdog_recv, watchdog_send = context.Pipe(duplex=False)
        startup_gate = context.Event()
        worker_cancel = context.Event()
        process = context.Process(
            target=_worker_entry,
            args=(child_connection, watchdog_recv, startup_gate,
                  worker_cancel, self._spec_json, self._private_config),
            name=f"oi-subagent-{self.spec.child_id[:40]}",
            daemon=False)

        try:
            with self._reap_lock:
                with self._lock:
                    cancelled = self._forced or self._fenced
                    if not self._parent_cancel.is_set() and not cancelled:
                        self._process = process
                        self._process_starting = True
                        self._connection = parent_connection
                        self._startup_gate = startup_gate
                        self._worker_cancel = worker_cancel
                        self._watchdog_send = watchdog_send
                        self._monitor_thread = threading.current_thread()
                if self._parent_cancel.is_set() or cancelled:
                    _close_quietly(parent_connection, child_connection,
                                   watchdog_recv, watchdog_send)
                    process.close()
                    raise WorkerNotStartedError(
                        "parent cancelled before worker process start")
                try:
                    process.start()
                except Exception as exc:
                    try:
                        process_pid = process.pid
                    except (AssertionError, OSError, ValueError):
                        process_pid = None
                    with self._lock:
                        self._process_starting = False
                        self._worker_pid = process_pid
                    _close_quietly(child_connection, watchdog_recv)
                    if process_pid is not None:
                        self.terminate_and_reap(timeout=_WORKER_THREAD_JOIN_SECONDS)
                    else:
                        with self._lock:
                            self._process_reaped = True
                            self._process_tree_reaped = True
                        _close_quietly(parent_connection, watchdog_send)
                        try:
                            process.close()
                        except (OSError, ValueError):
                            pass
                        with self._lock:
                            self._process_closed = True
                    raise WorkerNotStartedError(
                        f"worker process could not start: {type(exc).__name__}") from None
                with self._lock:
                    self._worker_pid = process.pid
                    self._process_starting = False
                child_connection.close()
                watchdog_recv.close()

            if os.name == "nt":
                with self._reap_lock:
                    with self._lock:
                        attach_allowed = not (
                            self._forced or self._fenced or self._process_reaped
                            or self._process is not process
                            or self._parent_cancel.is_set())
                    if not attach_allowed:
                        raise WorkerNotStartedError(
                            "worker stopped before Job Object attachment")
                    job = WindowsProcessJob.attach_process(process)
                    with self._lock:
                        self._job = job
                        self._job_attached = job is not None
                if job is None:
                    self.terminate_and_reap()
                    raise WorkerNotStartedError(
                        "worker could not be attached to a kill-on-close job")
            with self._lock:
                cancelled = (self._forced or self._fenced
                             or self._parent_cancel.is_set())
            if cancelled:
                self.fence()
                raise WorkerNotStartedError("parent cancelled before worker preparation")
            if self._on_start is not None:
                try:
                    self._on_start()
                except Exception as exc:
                    self.fence()
                    self.terminate_and_reap()
                    raise WorkerNotStartedError(
                        f"parent could not prepare child: {type(exc).__name__}") from None
            with self._reap_lock:
                with self._lock:
                    cancelled = (self._forced or self._fenced
                                 or self._parent_cancel.is_set())
                    if not cancelled:
                        startup_gate.set()
                if cancelled:
                    self.fence()
                    self.terminate_and_reap()
                    raise WorkerNotStartedError("parent cancelled before worker start")
            return self._monitor()
        except WorkerNotStartedError:
            try:
                self.fence()
            finally:
                self.terminate_and_reap()
            raise
        except BaseException as exc:
            try:
                self.fence()
            finally:
                reaped = self.terminate_and_reap()
            if reaped:
                self._revoke_child_budget_bounded("worker_failed")
            if self.side_effect_unknown:
                if isinstance(exc, ProcessWorkerError):
                    exc.side_effect_unknown = True
                else:
                    raise WorkerCrashedError(
                        "worker failed with an unresolved parent-side effect",
                        side_effect_unknown=True) from exc
            raise
        finally:
            self._close_handles()
            self._run_complete.set()

    def _monitor(self) -> ProcessRunResult:
        result: ProcessRunResult | None = None
        while True:
            if self._parent_cancel.is_set() and self._worker_cancel is not None:
                self._worker_cancel.set()
            connection = self._connection
            process = self._process
            try:
                frame_ready = (connection is not None
                               and connection.poll(_WORKER_POLL_SECONDS))
            except (EOFError, OSError) as exc:
                if self._is_fenced():
                    break
                if process is not None:
                    try:
                        if not process.is_alive():
                            break
                    except (OSError, ValueError):
                        break
                raise WorkerProtocolError("worker IPC pipe closed") from exc
            if frame_ready:
                try:
                    message = _receive(connection)
                except WorkerProtocolError as exc:
                    pipe_closed = isinstance(exc.__cause__, (EOFError, OSError))
                    if pipe_closed:
                        break
                    raise
                self._dispatch_message(message)
                if message["type"] == "result":
                    candidate = _deserialize_result(message["payload"])
                    with self._lock:
                        if (self._forced or self._fenced
                                or self._terminal_claimed):
                            accepted = False
                        else:
                            self._terminal_claimed = True
                            result = candidate
                            accepted = True
                    if not accepted:
                        raise WorkerTerminatedError(
                            "late worker result rejected by parent fence",
                            side_effect_unknown=self.side_effect_unknown)
                    break
                if message["type"] == "error":
                    with self._lock:
                        if (self._forced or self._fenced
                                or self._terminal_claimed):
                            error_claimed = False
                        else:
                            self._terminal_claimed = True
                            error_claimed = True
                    if not error_claimed:
                        raise WorkerTerminatedError(
                            "late worker error rejected by parent fence",
                            side_effect_unknown=self.side_effect_unknown)
                    error_type = str(message["payload"].get("error_type") or "WorkerError")
                    if (not self.factory_started
                            and self._child_budget.attempts_used == 0
                            and not self.side_effect_unknown):
                        raise WorkerNotStartedError(
                            f"worker failed before runtime startup: {error_type}")
                    raise WorkerCrashedError(
                        f"worker failed: {error_type}",
                        side_effect_unknown=self.side_effect_unknown)
                continue
            if process is None:
                break
            try:
                process_alive = process.is_alive()
            except (OSError, ValueError) as exc:
                with self._lock:
                    reaped_by_parent = self._process_reaped
                    fenced = self._forced or self._fenced
                if not reaped_by_parent:
                    raise WorkerProtocolError(
                        "worker process state could not be queried") from exc
                process_alive = False
                if not fenced:
                    with self._lock:
                        self._side_effect_unknown = True
            if not process_alive:
                if connection is not None and connection.poll(0):
                    continue
                break

        if result is None:
            with self._lock:
                if not self._terminal_claimed:
                    self._terminal_claimed = True
                terminated_by_parent = self._forced or self._fenced
            reaped = self._reap_after_exit()
            if not reaped:
                with self._lock:
                    self._side_effect_unknown = True
                raise WorkerCrashedError(
                    "worker process tree could not be confirmed as reaped",
                    side_effect_unknown=True)
            if terminated_by_parent:
                raise WorkerTerminatedError(
                    "worker was terminated or fenced by its parent",
                    side_effect_unknown=self.side_effect_unknown)
            if (not self.factory_started
                    and self._child_budget.attempts_used == 0
                    and not self.side_effect_unknown):
                raise WorkerNotStartedError("worker exited before runtime startup")
            raise WorkerCrashedError(
                "worker exited without a terminal receipt",
                side_effect_unknown=self.side_effect_unknown)

        reaped = self.terminate_and_reap()
        if not reaped:
            with self._lock:
                self._side_effect_unknown = True
            self._revoke_child_budget_bounded("worker_tree_reap_failed")
            raise WorkerCrashedError(
                "worker result arrived but its process tree was not confirmed reaped",
                side_effect_unknown=True)
        if not self._revoke_child_budget_bounded("worker_completed"):
            raise WorkerCrashedError(
                "worker finished but parent budget settlement is unresolved",
                side_effect_unknown=True)
        return result

    def _dispatch_message(self, message: Mapping[str, Any]) -> None:
        _validate_identity(message, self._identity())
        sequence = message.get("sequence")
        if type(sequence) is not int or sequence != self._last_sequence + 1:
            raise WorkerProtocolError("worker IPC sequence was duplicated or out of order")
        self._last_sequence = sequence
        kind = message.get("type")
        payload = message.get("payload")
        if not isinstance(payload, Mapping):
            raise WorkerProtocolError("worker IPC payload must be an object")
        if kind == "started":
            with self._lock:
                if self._factory_started:
                    raise WorkerProtocolError("worker startup frame was duplicated")
                self._factory_started = True
            return
        if kind == "event":
            # Claim the callback under the state lock, then call it without the
            # lock so interrupt can fence and terminate the worker if a consumer stalls.
            with self._lock:
                callback = self._on_event if not self._fenced else None
                if callback is not None:
                    self._active_event_callback = True
            if callback is not None:
                try:
                    callback(payload)
                except Exception:
                    with self._lock:
                        self._side_effect_unknown = True
                finally:
                    with self._lock:
                        self._active_event_callback = False
            return
        if kind in {"result", "error"}:
            return
        if kind != "rpc":
            raise WorkerProtocolError("worker IPC message type is not supported")
        operation = message.get("operation")
        if not isinstance(operation, str) or not operation:
            raise WorkerProtocolError("worker RPC operation is missing")
        request_payload = payload
        with self._lock:
            fenced = self._fenced
            if not fenced and operation == "tool":
                self._active_tool_rpc = True
            elif not fenced and operation == "journal":
                self._active_journal_rpc = True
            elif not fenced and operation.startswith("budget_"):
                self._active_budget_rpc = True
        if fenced:
            self._send_response(sequence, ok=False, error_type="WorkerFenced")
            return
        try:
            value = self._handle_rpc(operation, request_payload)
            side_effect_unknown = False
            if operation in {"tool", "journal"} and isinstance(value, Mapping):
                side_effect_unknown = bool(value.get("side_effect_unknown"))
            with self._lock:
                self._side_effect_unknown |= side_effect_unknown
                fenced_after_handler = self._fenced
            if fenced_after_handler:
                self._send_response(sequence, ok=False, error_type="WorkerFenced")
            else:
                self._send_response(sequence, ok=True, payload=value)
        except Exception as exc:
            if operation in {"tool", "journal", "budget_settle"}:
                with self._lock:
                    self._side_effect_unknown = True
            self._send_response(sequence, ok=False,
                                error_type=type(exc).__name__)
        finally:
            with self._lock:
                if operation == "tool":
                    self._active_tool_rpc = False
                elif operation == "journal":
                    self._active_journal_rpc = False
                elif operation.startswith("budget_"):
                    self._active_budget_rpc = False

    def _handle_rpc(self, operation: str, payload: Mapping[str, Any]) -> Any:
        budget = self._child_budget
        if operation == "budget_begin":
            with self._lock:
                if self._fenced or budget.revoked_reason:
                    return {"accepted": False, "request_id": None}
                if self._active_budget_request is not None:
                    raise WorkerProtocolError("a budget request is already active")
            budget.begin_request()
            accepted = budget.max_tokens is None or budget.request_active
            if not accepted:
                return {"accepted": False, "request_id": None}
            with self._lock:
                if self._fenced:
                    return {"accepted": False, "request_id": None}
                self._budget_request_sequence += 1
                request_id = self._budget_request_sequence
                self._active_budget_request = request_id
            return {"accepted": True, "request_id": request_id}
        if operation == "budget_attempt":
            request_id = self._require_budget_request(payload)
            if budget.max_tokens is not None and not budget.request_active:
                return {"accepted": False, "request_id": request_id}
            token_reservation = payload.get("token_reservation", 0)
            if type(token_reservation) is not int or token_reservation < 0:
                raise WorkerProtocolError("token reservation must be a non-negative integer")
            return {"accepted": budget.reserve_attempt(token_reservation),
                    "request_id": request_id}
        if operation == "budget_settle":
            request_id = self._require_budget_request(payload)
            tokens = payload.get("tokens")
            if type(tokens) is not int or tokens < 0:
                raise WorkerProtocolError("settled tokens must be a non-negative integer")
            charged = budget.settle_request(tokens, 0)
            with self._lock:
                if self._active_budget_request == request_id:
                    self._active_budget_request = None
            return {"charged": charged, "request_id": request_id}
        return self._on_rpc(operation, payload)

    def _require_budget_request(self, payload: Mapping[str, Any]) -> int:
        request_id = payload.get("request_id")
        with self._lock:
            if (self._fenced or type(request_id) is not int
                    or request_id != self._active_budget_request):
                raise WorkerProtocolError("budget RPC request id is stale or missing")
        return request_id

    def _send_response(self, sequence: int, *, ok: bool,
                       payload: Any = None, error_type: str = "") -> None:
        connection = self._connection
        if connection is None:
            return
        message = {
            **self._identity(),
            "type": "response",
            "sequence": sequence,
            "ok": bool(ok),
            "payload": payload if payload is not None else {},
            "error_type": str(error_type)[:120],
        }
        try:
            connection.send_bytes(_encode(message))
        except (BrokenPipeError, EOFError, OSError):
            pass

    def interrupt(self) -> bool:
        """Fence and reap the OS tree before running parent settlement hooks."""
        with self._lock:
            if self._terminal_claimed:
                terminal_won = True
                worker_cancel = None
            else:
                terminal_won = False
                self._forced = True
                self._fenced = True
                self._side_effect_unknown |= (
                    self._active_tool_rpc or self._active_journal_rpc
                    or self._active_budget_rpc or self._active_event_callback
                    or self._active_budget_request is not None)
                self._active_budget_request = None
                worker_cancel = self._worker_cancel
        if terminal_won:
            self._run_complete.wait(_WORKER_THREAD_JOIN_SECONDS)
            return self.reaped
        if worker_cancel is not None:
            worker_cancel.set()
        tree_reaped = self.terminate_and_reap(timeout=_WORKER_THREAD_JOIN_SECONDS)
        budget_reaped = self._revoke_child_budget_bounded(
            "worker_force_terminated")
        if not tree_reaped or not budget_reaped:
            return False
        monitor = self._monitor_thread
        if monitor is None or threading.current_thread() is monitor:
            return True
        return self._run_complete.wait(_WORKER_THREAD_JOIN_SECONDS)

    def fence(self) -> bool:
        with self._lock:
            if self._terminal_claimed:
                return True
            self._fenced = True
            self._side_effect_unknown |= (
                self._active_tool_rpc or self._active_journal_rpc
                or self._active_budget_rpc or self._active_event_callback
                or self._active_budget_request is not None)
            self._active_budget_request = None
            worker_cancel = self._worker_cancel
        if worker_cancel is not None:
            worker_cancel.set()
        tree_reaped = self.terminate_and_reap()
        budget_reaped = self._revoke_child_budget_bounded("worker_fenced")
        return tree_reaped and budget_reaped

    def _revoke_child_budget_bounded(self, reason: str) -> bool:
        budget = self._child_budget
        if budget is None:
            return True
        with self._lock:
            if self._budget_revoke_started:
                owner = False
            else:
                self._budget_revoke_started = True
                owner = True
        if owner:
            try:
                bounded_revoke = getattr(budget, "revoke_bounded", None)
                if callable(bounded_revoke):
                    _charged, settled = bounded_revoke(
                        reason, timeout=_WORKER_THREAD_JOIN_SECONDS)
                else:
                    budget.revoke(reason)
                    settled = True
            except Exception:
                settled = False
            with self._lock:
                self._budget_revoke_failed = not settled
                if not settled:
                    self._side_effect_unknown = True
                self._budget_revoke_done.set()
        else:
            if not self._budget_revoke_done.wait(_WORKER_THREAD_JOIN_SECONDS):
                with self._lock:
                    self._budget_revoke_failed = True
                    self._side_effect_unknown = True
                return False
        with self._lock:
            return not self._budget_revoke_failed

    def terminate_and_reap(self, *, timeout: float | None = None) -> bool:
        """Serialize termination with the monitor and confirm the worker tree."""
        if timeout is None:
            with self._reap_lock:
                return self._terminate_and_reap_locked()
        if not self._reap_lock.acquire(timeout=max(0.0, float(timeout))):
            with self._lock:
                self._forced = True
                self._fenced = True
                self._side_effect_unknown |= (
                    self._active_tool_rpc or self._active_journal_rpc
                    or self._active_budget_rpc or self._active_event_callback
                    or self._active_budget_request is not None
                    or (self._process is not None and not self._process_reaped))
                self._active_budget_request = None
                worker_cancel = self._worker_cancel
            if worker_cancel is not None:
                worker_cancel.set()
            return False
        try:
            return self._terminate_and_reap_locked()
        finally:
            self._reap_lock.release()

    def _terminate_and_reap_locked(self) -> bool:
        """Terminate the worker tree while holding the reap lock."""
        with self._lock:
            self._fenced = True
            self._side_effect_unknown |= (
                self._active_tool_rpc or self._active_journal_rpc
                or self._active_budget_rpc or self._active_event_callback
                or self._active_budget_request is not None)
            self._active_budget_request = None
            process = self._process
            job = self._job
            worker_cancel = self._worker_cancel
            process_starting = self._process_starting
            already_reaped = self._process_reaped
            tree_reaped = self._process_tree_reaped
        if worker_cancel is not None:
            worker_cancel.set()
        if process_starting:
            with self._lock:
                self._side_effect_unknown = True
            return False
        if process is None:
            with self._lock:
                self._process_reaped = True
                self._process_tree_reaped = True
            return True
        if tree_reaped:
            return True

        if os.name == "nt":
            job_reaped = (self._job_reap_confirmed if self._job_attached else True)
            if job is not None:
                try:
                    job_reaped = bool(job.close())
                except Exception:
                    job_reaped = False
                with self._lock:
                    self._job_reap_confirmed = job_reaped
                    if job_reaped and self._job is job:
                        self._job = None
            if not already_reaped:
                try:
                    if process.is_alive():
                        process.terminate()
                    process.join(_WORKER_REAP_GRACE_SECONDS)
                    if process.is_alive():
                        process.kill()
                        process.join(_WORKER_REAP_GRACE_SECONDS)
                    direct_reaped = not process.is_alive()
                except (OSError, ValueError):
                    direct_reaped = self._process_reaped
            else:
                direct_reaped = True
            process_tree_reaped = job_reaped and direct_reaped
        else:
            # Signal while the process-group leader is still our unreaped child.
            # Never send to its numeric PGID after waitpid may free that id.
            if not already_reaped:
                _signal_process_group(process.pid, signal.SIGTERM)
                _signal_process_group(process.pid, signal.SIGKILL)
            process_tree_reaped = _wait_posix_process_group(
                process.pid, _WORKER_REAP_GRACE_SECONDS)
            if not already_reaped:
                try:
                    process.join(_WORKER_REAP_GRACE_SECONDS)
                    if process.is_alive():
                        process.kill()
                        process.join(_WORKER_REAP_GRACE_SECONDS)
                    direct_reaped = not process.is_alive()
                except (OSError, ValueError):
                    direct_reaped = self._process_reaped
            else:
                direct_reaped = True
            process_tree_reaped = process_tree_reaped and direct_reaped

        if direct_reaped:
            with self._lock:
                self._process_reaped = True
            if not self._process_closed:
                try:
                    process.close()
                except (OSError, ValueError, AttributeError):
                    pass
                self._process_closed = True
        if process_tree_reaped:
            with self._lock:
                self._process_tree_reaped = True
        return bool(process_tree_reaped)

    def _reap_after_exit(self) -> bool:
        return self.terminate_and_reap()

    def _identity(self) -> dict[str, Any]:
        return {
            "contract_version": WORKER_CONTRACT_VERSION,
            "child_id": self.spec.child_id,
            "parent_run_id": self.spec.parent_run_id,
            "generation": self.spec.generation,
            "launch_nonce": self.spec.launch_nonce,
        }

    def _is_fenced(self) -> bool:
        with self._lock:
            return self._fenced

    def _close_handles(self) -> None:
        with self._reap_lock:
            _close_quietly(self._connection, self._watchdog_send)
            process = self._process
            if (process is not None and self._process_reaped
                    and not self._process_closed):
                try:
                    process.close()
                except (OSError, ValueError, AttributeError):
                    pass
                self._process_closed = True


def _worker_identity(spec: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "contract_version": WORKER_CONTRACT_VERSION,
        "child_id": spec["child_id"],
        "parent_run_id": spec["parent_run_id"],
        "generation": spec["generation"],
        "launch_nonce": spec["launch_nonce"],
    }


def _parse_spec(spec_json: str) -> dict[str, Any]:
    try:
        spec = json.loads(spec_json)
    except (TypeError, ValueError) as exc:
        raise WorkerProtocolError("launch spec is not valid JSON") from exc
    if not isinstance(spec, dict) or spec.get("contract_version") != WORKER_CONTRACT_VERSION:
        raise WorkerProtocolError("launch contract version is not supported")
    for field_name in ("factory", "child_id", "parent_run_id", "generation", "launch_nonce"):
        if not isinstance(spec.get(field_name), str) or not spec[field_name].strip():
            raise WorkerProtocolError(f"launch spec field {field_name} is invalid")
    if not isinstance(spec.get("payload"), dict):
        raise WorkerProtocolError("launch payload must be a JSON object")
    return spec


def _resolve_factory(name: str) -> Callable[..., Any]:
    module_name, separator, attribute = name.partition(":")
    if not separator or not module_name or not attribute:
        raise WorkerProtocolError("worker factory must use module:callable syntax")
    module = importlib.import_module(module_name)
    factory = getattr(module, attribute, None)
    if not callable(factory):
        raise WorkerProtocolError("worker factory is not callable")
    return factory


def _serialize_result(result: Any) -> dict[str, Any]:
    status = getattr(result, "status", "runtime_error")
    status = str(getattr(status, "value", status))
    messages = getattr(result, "messages", ()) or ()
    summary = ""
    for message in reversed(messages):
        if isinstance(message, Mapping) and message.get("role") == "assistant":
            content = message.get("content")
            summary = content if isinstance(content, str) else str(content or "")
            break
    tool_uses = getattr(result, "tool_uses", None)
    if tool_uses is None:
        tool_uses = len(getattr(result, "tool_calls", ()) or ())
    body = {
        "status": status,
        "summary": summary[:8000],
        "turns": int(getattr(result, "turns", 0) or 0),
        "tool_uses": int(tool_uses or 0),
        "run_id": str(getattr(result, "run_id", "") or ""),
        "request_attempts": int(getattr(result, "request_attempts", 0) or 0),
        "max_request_attempts": getattr(result, "max_request_attempts", None),
        "max_model_tokens": getattr(result, "max_model_tokens", None),
        "accounted_model_tokens": getattr(result, "accounted_model_tokens", None),
        "input_tokens": getattr(result, "input_tokens", None),
        "output_tokens": getattr(result, "output_tokens", None),
        "usage_complete": bool(getattr(result, "usage_complete", True)),
        "error_kind": str(getattr(result, "error_kind", "") or "")[:120],
        "retryable": getattr(result, "retryable", None),
    }
    # Validate the complete result before sending any bytes over the wire.
    json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return body


def _deserialize_result(payload: Mapping[str, Any]) -> ProcessRunResult:
    if not isinstance(payload, Mapping):
        raise WorkerProtocolError("worker result must be an object")
    status = payload.get("status")
    summary = payload.get("summary", "")
    if not isinstance(status, str) or not isinstance(summary, str):
        raise WorkerProtocolError("worker result status and summary must be text")
    for name in ("turns", "tool_uses", "request_attempts"):
        if type(payload.get(name)) is not int or payload[name] < 0:
            raise WorkerProtocolError(f"worker result {name} is invalid")
    for name in ("max_request_attempts", "max_model_tokens", "accounted_model_tokens",
                 "input_tokens", "output_tokens"):
        value = payload.get(name)
        if value is not None and (type(value) is not int or value < 0):
            raise WorkerProtocolError(f"worker result {name} is invalid")
    usage_complete = payload.get("usage_complete", True)
    if type(usage_complete) is not bool:
        raise WorkerProtocolError("worker result usage_complete is invalid")
    return ProcessRunResult(
        status=status, summary=summary, turns=payload["turns"],
        tool_uses=payload["tool_uses"], run_id=str(payload.get("run_id") or ""),
        request_attempts=payload["request_attempts"],
        max_request_attempts=payload.get("max_request_attempts"),
        max_model_tokens=payload.get("max_model_tokens"),
        accounted_model_tokens=payload.get("accounted_model_tokens"),
        input_tokens=payload.get("input_tokens"),
        output_tokens=payload.get("output_tokens"),
        usage_complete=usage_complete,
        error_kind=str(payload.get("error_kind") or "")[:120],
        retryable=payload.get("retryable"),
    )


def _encode(message: Mapping[str, Any]) -> bytes:
    body = json.dumps(dict(message), ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False).encode("utf-8", errors="replace")
    if len(body) > MAX_WORKER_FRAME_BYTES:
        raise WorkerProtocolError("worker IPC frame exceeds the size limit")
    return body


def _receive(connection: Any) -> dict[str, Any]:
    try:
        raw = connection.recv_bytes(MAX_WORKER_FRAME_BYTES)
        message = json.loads(raw.decode("utf-8"))
    except (EOFError, OSError) as exc:
        raise WorkerProtocolError("worker IPC channel closed") from exc
    except (UnicodeDecodeError, ValueError) as exc:
        raise WorkerProtocolError("worker IPC frame is not valid JSON") from exc
    if not isinstance(message, dict):
        raise WorkerProtocolError("worker IPC frame must be an object")
    return message


def _validate_identity(message: Mapping[str, Any], identity: Mapping[str, Any]) -> None:
    for name, expected in identity.items():
        if message.get(name) != expected:
            raise WorkerProtocolError(f"worker IPC {name} does not match its owner")


def _posix_group_has_live_member(pgid: int) -> bool | None:
    """Return whether a process group has a non-zombie member, or None if unknown."""
    try:
        result = subprocess.run(
            ["ps", "-e", "-o", "pgid=,stat="],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=1.0, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        fields = line.split(None, 1)
        if len(fields) != 2:
            continue
        try:
            row_pgid = int(fields[0])
        except ValueError:
            continue
        if row_pgid == pgid and not fields[1].startswith("Z"):
            return True
    return False


def _wait_posix_process_group(pgid: int, timeout: float) -> bool:
    """Wait until every remaining group member is a zombie or has exited."""
    if os.name == "nt":
        return True
    deadline = time.monotonic() + timeout
    while True:
        live = _posix_group_has_live_member(pgid)
        if live is False:
            return True
        if live is None:
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(_WORKER_POLL_SECONDS, remaining))


def _signal_process_group(pid: int, signal_number: int) -> None:
    if os.name == "nt":
        return
    try:
        os.killpg(pid, signal_number)
    except ProcessLookupError:
        pass
    except OSError:
        pass


def _close_quietly(*handles: Any) -> None:
    for handle in handles:
        if handle is None:
            continue
        try:
            handle.close()
        except Exception:
            pass


class _NullStream:
    """Discard child stdout/stderr so secrets and tool output never hit the parent console."""

    encoding = "utf-8"

    def write(self, value: str) -> int:
        return len(value)

    def flush(self) -> None:
        return None


def _worker_entry(connection: Any, watchdog: Any, startup_gate: Any,
                  cancel_event: Any, spec_json: str, private_config: Any) -> None:
    """Top-level spawn target; waits for parent containment before factory import."""
    try:
        spec = _parse_spec(spec_json)
    except Exception:
        _close_quietly(connection, watchdog)
        return
    identity = _worker_identity(spec)
    channel = WorkerChannel(connection, identity, cancel_event)
    if os.name != "nt":
        try:
            os.setsid()
        except OSError:
            channel.fail("ProcessGroupSetupFailed")
            _close_quietly(connection, watchdog)
            return
    if not _wait_for_start(startup_gate, watchdog):
        _close_quietly(connection, watchdog)
        return
    try:
        channel.started()
    except Exception:
        _close_quietly(connection, watchdog)
        return
    watchdog_stop = threading.Event()
    watcher = threading.Thread(target=_watch_parent,
                               args=(watchdog, watchdog_stop),
                               name="oi-worker-parent-watch", daemon=True)
    watcher.start()
    runtime = None
    cleanup = None
    result = None
    error_type = ""
    try:
        factory = _resolve_factory(spec["factory"])
        with _redirect_child_output():
            product = factory(spec["payload"], private_config, channel, cancel_event)
            if isinstance(product, WorkerProduct):
                runtime = product.runtime
                cleanup = product.cleanup
            else:
                runtime = product
            result = runtime.run()
    except BaseException as exc:
        error_type = type(exc).__name__
    finally:
        try:
            if cleanup is not None:
                cleanup()
            elif runtime is not None:
                close = getattr(getattr(runtime, "journal", None), "close", None)
                if callable(close):
                    close()
        except Exception as exc:
            error_type = error_type or type(exc).__name__
        try:
            if error_type:
                channel.fail(error_type)
            elif result is not None:
                channel.complete(result)
            else:
                channel.fail("WorkerReturnedNoResult")
        except Exception:
            # EOF makes the supervisor take its bounded reap path instead of
            # leaving a live worker parked without a terminal receipt.
            _close_quietly(connection)
        # Keep the parent watchdog armed until the supervisor confirms that it
        # has killed and reaped this worker tree. A parent crash in this window
        # must still terminate descendants created by the runtime.
        threading.Event().wait()


@contextmanager
def _redirect_child_output():
    """Keep provider errors and child diagnostics out of the parent console."""
    with redirect_stdout(_NullStream()), redirect_stderr(_NullStream()):
        yield


def _wait_for_start(startup_gate: Any, watchdog: Any) -> bool:
    while not startup_gate.wait(_WORKER_POLL_SECONDS):
        try:
            if watchdog.poll(0):
                try:
                    watchdog.recv_bytes()
                except (EOFError, OSError):
                    _kill_own_process_group()
                    return False
                _kill_own_process_group()
                return False
        except (EOFError, OSError):
            _kill_own_process_group()
            return False
    return True


def _watch_parent(watchdog: Any, stop: threading.Event) -> None:
    while not stop.wait(0.1):
        try:
            if not watchdog.poll(0.1):
                continue
            try:
                watchdog.recv_bytes()
            except (EOFError, OSError):
                _kill_own_process_group()
                os._exit(125)
            _kill_own_process_group()
            os._exit(125)
        except (EOFError, OSError):
            _kill_own_process_group()
            os._exit(125)


def _kill_own_process_group() -> None:
    if os.name == "nt":
        return
    try:
        os.killpg(os.getpid(), signal.SIGKILL)
    except OSError:
        pass


