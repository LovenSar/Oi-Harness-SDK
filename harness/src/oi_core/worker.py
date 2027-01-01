"""Worker entry template for out-of-process adapters.

A worker process reads ``task.json``, runs one adapter through the shared
:class:`~oi_core.task_driver.TaskDriver`, and writes ``result.json`` next to
the task file.  ``result.json`` carries a v1
:class:`~oi_core.tasks.protocol.SubtaskReceipt` under the ``receipt`` key so a
parent can account, validate and retry without knowing the domain.

The module owns no scheduling, retries or leases.  It turns one task file into
one receipt and one process exit code.  A worker that wants to keep a durable
task ledger can pass its own store by driving ``TaskDriver`` directly; this
template deliberately keeps that state in memory for the life of the process.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from .task_driver import TaskDriver, TurnDecision
from .tasks.protocol import (
    SUBTASK_CONTRACT_VERSION,
    SubtaskGrant,
    SubtaskReceipt,
    SubtaskUsage,
    outcome_for_run_status,
)

TASK_FILE_CONTRACT_VERSION = 1
RESULT_FILE_NAME = "result.json"

_ERROR_LIMIT = 500

RuntimeFactory = Callable[..., Any]


def _object(payload: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(payload, Mapping):
        raise ValueError(f"{label} must be a JSON object")
    return payload


def _text_field(data: Mapping[str, Any], names: tuple[str, ...],
                default: str = "") -> str:
    for name in names:
        if name in data:
            value = data[name]
            if value is None:
                return default
            if not isinstance(value, str):
                raise ValueError(f"{name} must be a string")
            return value
    return default


def stable_run_id(child_id: str, task_identity: str) -> str:
    """Derive a receipt run id from the child id and the task identity.

    The mapping is deterministic, so replaying the same task after a crash
    yields the same run id and the parent can de-duplicate the receipt.
    """
    if not isinstance(child_id, str) or not child_id.strip():
        raise ValueError("child_id must be a non-empty string")
    if not isinstance(task_identity, str) or not task_identity.strip():
        raise ValueError("task identity must be a non-empty string")
    digest = hashlib.sha256(
        f"{child_id}\x00{task_identity}".encode("utf-8", "replace")
    ).hexdigest()
    return f"worker:{child_id}:{digest[:32]}"


@dataclass(frozen=True)
class WorkerTaskFile:
    """Parsed ``task.json`` for one worker assignment.

    ``grant`` is validated by :meth:`SubtaskGrant.from_dict` before the
    adapter runs.  ``task_id`` is optional.  When it is absent the identity is
    derived from the adapter name and the input text, and the run id is
    derived from that identity plus the grant's child id.
    """

    adapter: str
    grant: SubtaskGrant
    input: str = ""
    task: str = ""
    task_id: str = ""
    request_id: str = ""
    session_id: str = ""
    contract_version: int = TASK_FILE_CONTRACT_VERSION

    def __post_init__(self) -> None:
        if type(self.contract_version) is not int or (
                self.contract_version != TASK_FILE_CONTRACT_VERSION):
            raise ValueError(
                f"task file contract_version must be {TASK_FILE_CONTRACT_VERSION}")
        if not isinstance(self.adapter, str) or not self.adapter.strip():
            raise ValueError("adapter must be a non-empty string")
        if not isinstance(self.grant, SubtaskGrant):
            raise ValueError("grant must be a SubtaskGrant")
        for name in ("input", "task", "task_id", "request_id", "session_id"):
            if not isinstance(getattr(self, name), str):
                raise ValueError(f"{name} must be a string")

    @property
    def adapter_name(self) -> str:
        """Canonical adapter name from the task file."""
        return self.adapter

    @property
    def identity(self) -> str:
        """Stable task identity used for the run id.

        An explicit ``task_id`` wins.  Otherwise the identity hashes the
        adapter name plus the input and task text, so the same task file always
        maps to the same identity.
        """
        if self.task_id.strip():
            return self.task_id
        digest = hashlib.sha256(
            "\x00".join((self.adapter, self.input, self.task))
            .encode("utf-8", "replace")
        ).hexdigest()[:16]
        return f"{self.adapter}:{digest}"

    @property
    def run_id(self) -> str:
        """Deterministic run id for this child and task identity."""
        return stable_run_id(self.grant.child_id, self.identity)

    @property
    def effective_session_id(self) -> str:
        """Session id observed by the parent for this child run."""
        return self.session_id or self.grant.child_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "adapter": self.adapter,
            "grant": self.grant.to_dict(),
            "input": self.input,
            "task": self.task,
            "task_id": self.task_id,
            "request_id": self.request_id,
            "session_id": self.session_id,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "WorkerTaskFile":
        data = _object(payload, "worker task file")
        version = data.get("contract_version", TASK_FILE_CONTRACT_VERSION)
        if type(version) is not int or version != TASK_FILE_CONTRACT_VERSION:
            raise ValueError(
                f"task file contract_version must be {TASK_FILE_CONTRACT_VERSION}")
        if "grant" not in data:
            raise ValueError("missing required field: grant")
        grant = SubtaskGrant.from_dict(data["grant"])
        adapter = _text_field(data, ("adapter", "adapter_name"))
        if not adapter.strip():
            raise ValueError("adapter must be a non-empty string")
        return cls(
            adapter=adapter,
            grant=grant,
            input=_text_field(data, ("input", "input_text")),
            task=_text_field(data, ("task", "task_text")),
            task_id=_text_field(data, ("task_id",)),
            request_id=_text_field(data, ("request_id",)),
            session_id=_text_field(data, ("session_id",)),
            contract_version=version,
        )

    @classmethod
    def load(cls, path: str | Path) -> "WorkerTaskFile":
        task_path = Path(path)
        try:
            payload = json.loads(task_path.read_text(encoding="utf-8"))
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"worker task file is not valid JSON: {task_path}") from exc
        return cls.from_dict(payload)


def _observed_usage(result: Any, duration_ms: int | None) -> SubtaskUsage:
    """Fill only counters the runtime actually reported.

    A missing counter stays ``None``.  ``usage_complete`` is false because the
    worker cannot prove every upstream counter was reported.
    """
    def counter(name: str) -> int | None:
        if result is None:
            return None
        value = getattr(result, name, None)
        return value if type(value) is int else None

    tool_uses: int | None = None
    if result is not None:
        calls = getattr(result, "tool_calls", None)
        if isinstance(calls, (tuple, list)):
            tool_uses = len(calls)
    return SubtaskUsage(
        attempts=counter("request_attempts"),
        tokens=counter("accounted_model_tokens"),
        input_tokens=counter("input_tokens"),
        output_tokens=counter("output_tokens"),
        tool_uses=tool_uses,
        duration_ms=duration_ms,
        usage_complete=False,
    )


def synthesize_receipt(
    task: WorkerTaskFile,
    status: str,
    *,
    result: Any = None,
    run_id: str | None = None,
    session_id: str | None = None,
    reason: str = "",
    summary: str = "",
    duration_ms: int | None = None,
    result_ref: str = "",
    domain: str = "",
    domain_status: str = "",
) -> SubtaskReceipt:
    """Build a v1 receipt from what the worker observed.

    ``status`` is the run status reported by the driver or the adapter.  It is
    mapped through :func:`outcome_for_run_status`; an unknown status degrades
    to ``failed``.  Unknown usage counters stay ``None``.
    """
    retryable: bool | None = None
    if result is not None:
        try:
            observed = getattr(result, "retryable", None)
        except Exception:
            observed = None
        if type(observed) is bool:
            retryable = observed
    return SubtaskReceipt(
        contract_version=SUBTASK_CONTRACT_VERSION,
        child_id=task.grant.child_id,
        parent_id=task.grant.parent_id,
        run_id=task.run_id if run_id is None else run_id,
        session_id=(task.effective_session_id if session_id is None
                    else session_id),
        outcome=outcome_for_run_status(status),
        reason=reason,
        retryable=retryable,
        summary=summary,
        result_ref=result_ref,
        usage=_observed_usage(result, duration_ms),
        limits=task.grant.limits,
        domain=domain,
        domain_status=domain_status,
    )


def write_receipt(path: str | Path,
                  receipt: SubtaskReceipt | Mapping[str, Any]) -> None:
    """Write one receipt as JSON, replacing the target atomically."""
    payload = (receipt.to_dict() if isinstance(receipt, SubtaskReceipt)
               else dict(receipt))
    _write_json(Path(path), payload)


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _status_text(status: Any) -> str:
    value = getattr(status, "value", status)
    return value if isinstance(value, str) else str(value)


def _answer_text(result: Any) -> str:
    """A14：仅在真正需要摘要文本时导入子代理运行时，避免拉高内核启动成本。"""
    from .tasks.subagent import answer_text
    return answer_text(result)


def _accepts_keyword(function: Any, name: str) -> bool:
    try:
        parameters = inspect.signature(function).parameters
    except (TypeError, ValueError):
        return False
    parameter = parameters.get(name)
    if parameter is not None and parameter.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY):
        return True
    return any(item.kind is inspect.Parameter.VAR_KEYWORD
               for item in parameters.values())


def _call_runtime_factory(factory: RuntimeFactory, task: WorkerTaskFile,
                          cancel_event: Any) -> Any:
    """Call a runtime factory with the task file when it declares an argument.

    A zero-argument factory, a one-argument factory and a factory that also
    accepts ``cancel_event`` are all supported.  The first positional argument,
    when present, receives the parsed task file.
    """
    try:
        parameters = inspect.signature(factory).parameters
    except (TypeError, ValueError):
        return factory(task)
    positional = [
        item for item in parameters.values()
        if item.kind in (inspect.Parameter.POSITIONAL_ONLY,
                         inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    varargs = any(item.kind is inspect.Parameter.VAR_POSITIONAL
                  for item in parameters.values())
    kwargs: dict[str, Any] = {}
    if _accepts_keyword(factory, "cancel_event"):
        kwargs["cancel_event"] = cancel_event
    if positional or varargs:
        return factory(task, **kwargs)
    return factory(**kwargs)


class _WorkerAdapter:
    """Adapt a domain adapter to the TaskDriver surface for one worker run.

    The wrapper supplies the task identity, the grant deadline and a default
    ``handle_result`` / ``handle_skip`` so a minimal adapter only has to build a
    runtime.  It does not mutate the domain adapter.
    """

    def __init__(self, adapter: Any, task: WorkerTaskFile,
                 runtime_factory: RuntimeFactory | None):
        self._adapter = adapter
        self._task = task
        self._runtime_factory = runtime_factory
        self.last_result: Any = None
        self.session_id = task.effective_session_id
        self.task_id = task.identity
        self.request_id = task.request_id or (
            "worker-request-"
            + hashlib.sha256(task.identity.encode("utf-8", "replace"))
            .hexdigest()[:24])

    def task_budget(self) -> Mapping[str, Any]:
        source = getattr(self._adapter, "task_budget", None)
        if callable(source):
            budget = source()
            return budget if isinstance(budget, Mapping) else {}
        return {}

    def task_deadline(self) -> float | None:
        source = getattr(self._adapter, "task_deadline", None)
        if callable(source):
            return source()
        return self._task.grant.limits.deadline_epoch

    def build_runtime(self, *, cancel_event: Any = None,
                      resume_plan: Any = None) -> Any:
        if self._runtime_factory is not None:
            return _call_runtime_factory(
                self._runtime_factory, self._task, cancel_event)
        builder = getattr(self._adapter, "build_runtime", None)
        if not callable(builder):
            raise TypeError(
                "adapter does not provide build_runtime and no "
                "runtime_factory was given")
        kwargs: dict[str, Any] = {}
        if _accepts_keyword(builder, "cancel_event"):
            kwargs["cancel_event"] = cancel_event
        if resume_plan is not None and _accepts_keyword(builder, "resume_plan"):
            kwargs["resume_plan"] = resume_plan
        return builder(**kwargs)

    def handle_result(self, result: Any) -> TurnDecision:
        self.last_result = result
        handler = getattr(self._adapter, "handle_result", None)
        if callable(handler):
            return handler(result)
        return TurnDecision(True, _status_text(getattr(result, "status", "failed")),
                            str(getattr(result, "error", "") or ""))

    def handle_skip(self) -> TurnDecision:
        handler = getattr(self._adapter, "handle_skip", None)
        if callable(handler):
            return handler()
        return TurnDecision(True, "failed", "adapter returned no runtime")

    def on_cancelled(self) -> None:
        handler = getattr(self._adapter, "on_cancelled", None)
        if callable(handler):
            handler()

    def on_stale_generation(self) -> None:
        handler = getattr(self._adapter, "on_stale_generation", None)
        if callable(handler):
            handler()

    @property
    def subtask_refs(self) -> tuple[str, ...]:
        refs = getattr(self._adapter, "subtask_refs", ())
        if isinstance(refs, (tuple, list)):
            return tuple(str(item) for item in refs)
        return ()


class _MemoryTaskStore:
    """In-process store exposing only the TaskDriver task-record surface."""

    def __init__(self) -> None:
        self._tasks: dict[str, dict[str, Any]] = {}

    def task_by_request(self, session_id: str,
                        request_id: str) -> dict[str, Any] | None:
        for task in self._tasks.values():
            if (task["session_id"] == session_id
                    and task["request_id"] == request_id):
                return dict(task)
        return None

    def create_task(self, session_id: str, task_id: str, request_id: str,
                    budget: Mapping[str, Any], *,
                    deadline: float | None = None,
                    status: str = "queued",
                    checkpoint_ref: str = "") -> dict[str, Any]:
        existing = self._tasks.get(task_id)
        if existing is not None:
            return dict(existing)
        task = {
            "task_id": task_id,
            "session_id": session_id,
            "request_id": request_id,
            "status": status,
            "generation": 1,
            "budget": dict(budget) if isinstance(budget, Mapping) else {},
            "deadline": deadline,
            "checkpoint_ref": checkpoint_ref,
        }
        self._tasks[task_id] = task
        return dict(task)

    def renew_task_generation(self, task_id: str, *,
                              status: str | None = None,
                              allow_finished: bool = False,
                              budget: Mapping[str, Any] | None = None) -> dict[str, Any]:
        task = self._tasks.get(task_id)
        if task is None:
            raise KeyError(f"unknown task: {task_id}")
        task["generation"] += 1
        if status is not None:
            task["status"] = status
        if budget is not None:
            task["budget"] = dict(budget)
        return dict(task)

    def commit_task_turn(self, task_id: str, expected_generation: int,
                         status: str, checkpoint_ref: str = "") -> bool:
        task = self._tasks.get(task_id)
        if task is None or task["generation"] != expected_generation:
            return False
        task["status"] = status
        task["checkpoint_ref"] = checkpoint_ref
        return True


def _adapter_text(adapter: Any, name: str) -> str:
    value = getattr(adapter, name, "")
    if callable(value):
        try:
            value = value()
        except Exception:
            return ""
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _check_adapter_name(task: WorkerTaskFile, adapter: Any) -> None:
    name = getattr(adapter, "adapter_name", None)
    if callable(name):
        try:
            name = name()
        except Exception:
            name = None
    if isinstance(name, str) and name and name != task.adapter:
        raise ValueError(
            f"adapter name mismatch: task file names {task.adapter!r}, "
            f"adapter reports {name!r}")


def run_worker(task_path: str | Path, adapter: Any, *,
               runtime_factory: RuntimeFactory | None = None,
               clock: Callable[[], float] | None = None) -> int:
    """Run one worker task and write ``result.json`` next to ``task.json``.

    The task file is parsed and its grant validated before any adapter code
    runs; an invalid file raises :class:`ValueError` and writes nothing.  An
    adapter error is contained: the worker still writes a ``failed`` receipt
    and returns a non-zero exit code.  The exit code is 0 only when the
    canonical outcome is ``completed``.
    """
    task = WorkerTaskFile.load(task_path)
    _check_adapter_name(task, adapter)
    if runtime_factory is not None and not callable(runtime_factory):
        raise TypeError("runtime_factory must be callable or None")
    now = time.monotonic if clock is None else clock
    if not callable(now):
        raise TypeError("clock must be callable or None")

    started = now()
    wrapper = _WorkerAdapter(adapter, task, runtime_factory)
    error = ""
    try:
        outcome = TaskDriver(_MemoryTaskStore(), wrapper).run()
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"[:_ERROR_LIMIT]
        outcome = {"status": "failed", "reason": error}
    duration_ms = max(0, int(round((now() - started) * 1000)))

    status = _status_text(outcome.get("status") or "failed")
    result = wrapper.last_result
    summary = _answer_text(result) or error or str(outcome.get("reason") or "")
    receipt = synthesize_receipt(
        task,
        status=status,
        result=result,
        reason=error or str(outcome.get("reason") or ""),
        summary=summary,
        duration_ms=duration_ms,
        result_ref=RESULT_FILE_NAME,
        domain=_adapter_text(adapter, "domain"),
        domain_status=_adapter_text(adapter, "domain_status"),
    )
    document = {
        "contract_version": SUBTASK_CONTRACT_VERSION,
        "adapter": task.adapter,
        "task_id": task.identity,
        "run_id": receipt.run_id,
        "session_id": receipt.session_id,
        "status": status,
        "outcome": receipt.outcome,
        "domain": receipt.domain,
        "domain_status": receipt.domain_status,
        "summary": receipt.summary,
        "error": error,
        "elapsed_seconds": round(duration_ms / 1000.0, 3),
        "receipt": receipt.to_dict(),
    }
    _write_json(Path(task_path).with_name(RESULT_FILE_NAME), document)
    return 0 if receipt.outcome == "completed" else 1


__all__ = [
    "RESULT_FILE_NAME", "TASK_FILE_CONTRACT_VERSION", "WorkerTaskFile",
    "run_worker", "stable_run_id", "synthesize_receipt", "write_receipt",
]
