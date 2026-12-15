"""通用子任务内核：子智能体复用同一执行内核，配额受父剩余额度约束。"""
from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Callable, Iterable, Iterator, Mapping

from ..budget import RequestAttemptBudget

MAX_NESTING_DEPTH = 2
MAX_CONCURRENT_CHILDREN = 2
FORK_WORKER_TAG = "<fork-worker>"
FORK_TOOL_PLACEHOLDER = b"FORK_PLACEHOLDER_RESULT"
_FORK_ORIGIN: ContextVar[bool] = ContextVar("oi_fork_origin", default=False)

# 子代理一律剔除：派生子代理、向用户提问、任务停止、输出取回。
GLOBAL_CHILD_TOOL_DENY = frozenset({
    "spawn_subagent",
    "ask_user",
    "task_stop",
    "task_output",
})


@dataclass(frozen=True)
class ForkOrigin:
    """Runtime fork mark. It is not written into the message list."""

    active: bool = True


@contextmanager
def fork_origin_scope() -> Iterator[None]:
    """Mark the current context as already inside a fork."""
    token = _FORK_ORIGIN.set(True)
    try:
        yield
    finally:
        _FORK_ORIGIN.reset(token)


def messages_have_fork_tag(messages: Iterable | None) -> bool:
    """Scan a restored transcript for the fork-worker tag."""
    if not messages:
        return False
    for message in messages:
        if isinstance(message, str):
            if FORK_WORKER_TAG in message:
                return True
            continue
        if isinstance(message, Mapping):
            rendered = json.dumps(message, ensure_ascii=False, default=str)
            if FORK_WORKER_TAG in rendered:
                return True
    return False


@dataclass(frozen=True)
class ForkPrefix:
    """Five byte strings that must match before a fork can share a cache prefix."""

    system_prompt: bytes
    user_context: bytes
    system_context: bytes
    tool_use_context: bytes
    fork_context_messages: bytes

    def __post_init__(self) -> None:
        for name in (
                "system_prompt", "user_context", "system_context",
                "tool_use_context", "fork_context_messages"):
            value = getattr(self, name)
            if isinstance(value, str):
                value = value.encode("utf-8")
            elif isinstance(value, bytearray):
                value = bytes(value)
            elif not isinstance(value, bytes):
                raise TypeError(f"{name} must be bytes")
            object.__setattr__(self, name, value)

    def shares_cache_with(self, other: "ForkPrefix") -> bool:
        return (
            self.system_prompt == other.system_prompt
            and self.user_context == other.user_context
            and self.system_context == other.system_context
            and self.tool_use_context == other.tool_use_context
            and self.fork_context_messages == other.fork_context_messages)


def fork_origin_active() -> bool:
    return bool(_FORK_ORIGIN.get())


class SubtaskLimitError(RuntimeError):
    """子任务嵌套深度或并发数超过限制。"""


@dataclass(frozen=True)
class RoleProfile:
    """Immutable role boundary for one child. ``max_turns == 0`` inherits the parent."""

    role: str
    allowed_tools: frozenset[str] | None = None
    disallowed_tools: frozenset[str] = frozenset()
    model: str | None = None
    max_turns: int = 0
    background: bool = False
    omit_context: bool = False

    def __post_init__(self) -> None:
        allowed = None if self.allowed_tools is None else frozenset(self.allowed_tools)
        disallowed = frozenset(self.disallowed_tools)
        object.__setattr__(self, "allowed_tools", allowed)
        object.__setattr__(self, "disallowed_tools", disallowed)
        if allowed is not None and (allowed & disallowed):
            raise ValueError("allowed_tools and disallowed_tools overlap")
        if type(self.max_turns) is not int or self.max_turns < 0:
            raise ValueError("max_turns must be a non-negative integer")


def effective_max_turns(profile: RoleProfile | None, parent_turns: int) -> int:
    """``0`` keeps the parent turn cap. A positive value is the child cap."""
    if profile is None or profile.max_turns == 0:
        return parent_turns
    return profile.max_turns


def filter_tools_for_profile(binding_names: Iterable[str],
                             profile: RoleProfile | None) -> list[str]:
    """Hard-filter tool names. Unknown names are left for the registry to reject."""
    names = [str(name) for name in binding_names]
    if profile is None:
        return names
    denied = profile.disallowed_tools | GLOBAL_CHILD_TOOL_DENY
    if profile.allowed_tools is None:
        return [name for name in names if name not in denied]
    allowed = profile.allowed_tools
    return [name for name in names if name in allowed and name not in denied]


def role_profile_payload(profile: RoleProfile) -> dict:
    return {
        "role": profile.role,
        "allowed_tools": (None if profile.allowed_tools is None
                          else sorted(profile.allowed_tools)),
        "disallowed_tools": sorted(profile.disallowed_tools),
        "model": profile.model,
        "max_turns": profile.max_turns,
        "background": profile.background,
        "omit_context": profile.omit_context,
    }


def role_profile_from_payload(payload: Mapping) -> RoleProfile:
    allowed = payload.get("allowed_tools")
    return RoleProfile(
        role=str(payload["role"]),
        allowed_tools=None if allowed is None else frozenset(str(item) for item in allowed),
        disallowed_tools=frozenset(str(item) for item in (payload.get("disallowed_tools") or ())),
        model=payload.get("model"),
        max_turns=int(payload.get("max_turns") or 0),
        background=bool(payload.get("background", False)),
        omit_context=bool(payload.get("omit_context", False)),
    )


@dataclass(frozen=True)
class ChildSpec:
    child_id: str
    parent_id: str
    budget: RequestAttemptBudget
    depth: int
    profile: RoleProfile | None = None


def child_spec_to_json(spec: ChildSpec) -> str:
    payload = {
        "child_id": spec.child_id,
        "parent_id": spec.parent_id,
        "depth": spec.depth,
        "budget": {
            "max_attempts": spec.budget.max_attempts,
            "max_tokens": spec.budget.max_tokens,
        },
        "profile": None if spec.profile is None else role_profile_payload(spec.profile),
    }
    return json.dumps(payload, ensure_ascii=False)


def child_spec_from_json(text: str) -> ChildSpec:
    payload = json.loads(text)
    budget = payload["budget"]
    profile = payload.get("profile")
    return ChildSpec(
        child_id=str(payload["child_id"]),
        parent_id=str(payload["parent_id"]),
        budget=RequestAttemptBudget(budget["max_attempts"], budget["max_tokens"]),
        depth=int(payload["depth"]),
        profile=None if profile is None else role_profile_from_payload(profile),
    )


@dataclass(frozen=True)
class ChildRecord:
    """A terminal note for one child. This kernel does not run the child."""

    child_id: str
    kind: str
    detail: str = ""
    status: str = ""
    summary: str = ""
    result_ref: str = ""
    usage: Mapping | None = None


_KIND_STATUS = {
    "failed": "failed",
    "timed_out": "timed_out",
    "parent_cancelled": "parent_cancelled",
    "completed": "completed",
    "killed": "killed",
    "blocked": "blocked",
    "needs_reconciliation": "needs_reconciliation",
}
_USAGE_FIELDS = ("attempts", "tokens", "tool_uses", "duration_ms")


def partition_completions(records: Iterable[ChildRecord]) -> tuple[list[ChildRecord], list[ChildRecord]]:
    """Split completed records from failed/timed-out retry candidates.

    ``killed`` and ``parent_cancelled`` are omitted from both lists.
    """
    completed: list[ChildRecord] = []
    retry: list[ChildRecord] = []
    for record in records:
        status = record.status or _KIND_STATUS.get(record.kind, record.kind)
        if status == "completed":
            completed.append(record)
        elif status in {"failed", "timed_out"}:
            retry.append(record)
    return completed, retry


def completion_payload(record: ChildRecord) -> dict:
    """Structured receipt. A ``result_ref`` keeps the body out of the text."""
    summary = record.summary
    if record.result_ref:
        summary = summary[:180]
    usage = {key: None for key in _USAGE_FIELDS}
    if record.usage:
        for key in _USAGE_FIELDS:
            if key in record.usage:
                usage[key] = record.usage[key]
    return {
        "status": record.status or record.kind,
        "summary": summary,
        "result_ref": record.result_ref,
        "usage": usage,
    }


class SubtaskKernel:
    """从父预算派生受限子预算，并登记父子关系。"""

    def __init__(self, parent_budget: RequestAttemptBudget, *, parent_id: str = "",
                 max_children: int = MAX_CONCURRENT_CHILDREN,
                 max_depth: int = MAX_NESTING_DEPTH):
        self._parent = parent_budget
        self._parent_id = parent_id
        self._max_children = max_children
        self._max_depth = max_depth
        self._children: list[ChildSpec] = []
        self._records: list[ChildRecord] = []
        # One lock covers the whole parent-child budget bookkeeping, so two
        # children that start at the same time cannot read the same parent
        # remainder.
        self._lock = threading.RLock()
        self._charged: dict[str, int] = {}
        self._settled: set[str] = set()

    @property
    def child_ids(self) -> list[str]:
        return [spec.child_id for spec in self._children]

    def _remaining_attempts(self) -> int | None:
        """Parent budget remaining after its own and active child reservations."""
        return self._parent.attempts_remaining

    def derive_budget(self, *, requested_attempts: int | None = None,
                      requested_tokens: int | None = None,
                      on_settle: Callable[[int], None] | None = None
                      ) -> RequestAttemptBudget:
        """子预算上限取父剩余与请求值中的较小者，子不超父剩余。

        子预算结算时会把实际消耗回冲父账本，所以父的剩余额度同时扣掉
        已经在飞行中的子预留，避免父子各自按同一份额准入。
        """
        with self._lock:
            return self._derive_budget(requested_attempts=requested_attempts,
                                       requested_tokens=requested_tokens,
                                       on_settle=on_settle)

    def _derive_budget(self, *, requested_attempts: int | None = None,
                       requested_tokens: int | None = None,
                       on_settle: Callable[[int], None] | None = None
                       ) -> RequestAttemptBudget:
        remaining_attempts = self._remaining_attempts()
        remaining_tokens = self._parent.tokens_remaining
        if remaining_attempts is None:
            child_attempts = requested_attempts
        else:
            child_attempts = (remaining_attempts if requested_attempts is None
                              else min(requested_attempts, remaining_attempts))
        if remaining_tokens is None:
            child_tokens = requested_tokens
        else:
            child_tokens = (remaining_tokens if requested_tokens is None
                            else min(requested_tokens, remaining_tokens))
        # create_child atomically reserves this tentative ceiling on the parent
        # budget before the child can issue a model request.
        return RequestAttemptBudget(child_attempts, child_tokens, on_settle=on_settle)

    def reserve_child(self, child_id: str, *, requested_attempts: int | None = None,
                      requested_tokens: int | None = None, depth: int = 1,
                      profile: RoleProfile | None = None) -> ChildSpec:
        """派生子预算并登记子任务，这两步是一个不可分割的动作。

        并行派发时，两个子任务可能同时开始。若分开执行，它们会读到同一份
        父余额度，父子合计就会超出父预算。
        """
        with self._lock:
            budget = self._derive_budget(
                requested_attempts=requested_attempts,
                requested_tokens=requested_tokens)
            return self.create_child(child_id, budget, depth=depth, profile=profile)

    def _settle_callback(self, child_id: str) -> Callable[[int], None]:
        """Move settled child tokens onto the parent ledger."""
        def settle(tokens: int) -> None:
            with self._lock:
                self._charged[child_id] = self._charged.get(child_id, 0) + tokens
            self._parent.settle_nested_tokens(child_id, tokens)
        return settle

    def create_child(self, child_id: str, budget: RequestAttemptBudget, *,
                     depth: int, profile: RoleProfile | None = None,
                     origin: ForkOrigin | None = None,
                     messages: Iterable | None = None) -> ChildSpec:
        with self._lock:
            if fork_origin_active() or (origin is not None and origin.active):
                raise SubtaskLimitError("fork origin refuses a recursive child")
            if messages_have_fork_tag(messages):
                raise SubtaskLimitError("fork worker tag refuses a recursive child")
            if depth > self._max_depth:
                raise SubtaskLimitError("subtask nesting depth exceeds the limit")
            if any(spec.child_id == child_id for spec in self._children):
                raise SubtaskLimitError("child id has already been used")
            # Count children that are still running, not every child this
            # parent ever started: a finished child releases its slot.
            active = sum(1 for spec in self._children
                         if spec.child_id not in self._settled)
            if active >= self._max_children:
                raise SubtaskLimitError("concurrent child count exceeds the limit")
            attempts_limit, tokens_limit = self._parent.reserve_nested_budget(
                child_id, requested_attempts=budget.max_attempts,
                requested_tokens=budget.max_tokens)
            budget.max_attempts = attempts_limit
            budget.max_tokens = tokens_limit
            try:
                def admit_attempt(_token_reservation: int) -> bool:
                    return self._parent.admit_nested_attempt(child_id)

                budget.add_nested_hooks(
                    on_attempt_admit=admit_attempt,
                    on_settle=self._settle_callback(child_id))
            except Exception:
                self._parent.settle_nested_budget(
                    child_id, attempts=0, tokens=0, usage_known=True)
                raise
            spec = ChildSpec(
                child_id=child_id, parent_id=self._parent_id,
                budget=budget, depth=depth, profile=profile)
            self._children.append(spec)
            return spec

    @property
    def records(self) -> list[ChildRecord]:
        return list(self._records)

    def _spec(self, child_id: str) -> ChildSpec:
        for spec in self._children:
            if spec.child_id == child_id:
                return spec
        raise SubtaskLimitError("unknown child")

    def _usage_snapshot(self, child_id: str, supplied: Mapping | None) -> dict:
        spec = self._spec(child_id)
        usage = {
            "attempts": spec.budget.attempts_used,
            "tokens": spec.budget.tokens_used,
            "tool_uses": None,
            "duration_ms": None,
        }
        for key in _USAGE_FIELDS:
            if supplied and key in supplied and supplied[key] is not None:
                usage[key] = supplied[key]
        attempts = usage.get("attempts")
        if (type(attempts) is int and spec.budget.max_attempts is not None
                and attempts > spec.budget.max_attempts):
            raise SubtaskLimitError("child attempts exceed the parent remainder")
        tokens = usage.get("tokens")
        if (type(tokens) is int and spec.budget.max_tokens is not None
                and tokens > spec.budget.max_tokens):
            raise SubtaskLimitError("child usage exceeds the parent remainder")
        return usage

    def _record(self, child_id: str, kind: str, detail: str = "", *,
                summary: str = "", result_ref: str = "",
                usage: Mapping | None = None, status: str = "") -> ChildRecord:
        if child_id not in self.child_ids:
            raise SubtaskLimitError("unknown child")
        if any(record.child_id == child_id for record in self._records):
            raise SubtaskLimitError("child outcome was already recorded")
        record = ChildRecord(
            child_id, kind, detail,
            status=status or _KIND_STATUS.get(kind, kind),
            summary=summary, result_ref=result_ref,
            usage=None if usage is None else dict(usage))
        self._records.append(record)
        return record

    def record_success(self, child_id: str, summary: str = "", result_ref: str = "",
                       usage: Mapping | None = None) -> ChildRecord:
        with self._lock:
            supplied = dict(self._parent.nested_usage(child_id) or {})
            if usage is not None:
                supplied.update({key: value for key, value in usage.items()
                                 if value is not None})
            try:
                snapshot = self._usage_snapshot(child_id, supplied)
            except SubtaskLimitError as exc:
                detail = f"child usage exceeded its parent reservation: {exc}"[:300]
                record = self._record(child_id, "failed", detail, usage=None)
                self._settled.add(child_id)
                self._parent.settle_nested_budget(
                    child_id, attempts=supplied.get("attempts"),
                    tokens=supplied.get("tokens"), usage_known=False)
                return record
            record = self._record(
                child_id, "completed", summary, summary=summary,
                result_ref=result_ref, usage=snapshot, status="completed")
            self._settled.add(child_id)
            self._parent.settle_nested_budget(
                child_id, attempts=snapshot.get("attempts"),
                tokens=snapshot.get("tokens"), usage_known=True)
            return record

    def record_failure(self, child_id: str, detail: str = "", *,
                       usage: Mapping | None = None) -> ChildRecord:
        return self._record_outcome(child_id, "failed", detail, usage=usage)

    def record_timeout(self, child_id: str, detail: str = "", *,
                       usage: Mapping | None = None) -> ChildRecord:
        return self._record_outcome(child_id, "timed_out", detail, usage=usage)

    def record_parent_cancel(self, child_id: str, detail: str = "", *,
                             usage: Mapping | None = None) -> ChildRecord:
        return self._record_outcome(child_id, "parent_cancelled", detail,
                                    usage=usage)

    def record_killed(self, child_id: str, detail: str = "", *,
                      usage: Mapping | None = None) -> ChildRecord:
        return self._record_outcome(child_id, "killed", detail, usage=usage)

    def record_blocked(self, child_id: str, detail: str = "", *,
                       usage: Mapping | None = None) -> ChildRecord:
        return self._record_outcome(child_id, "blocked", detail, usage=usage)

    def record_needs_reconciliation(
            self, child_id: str, detail: str = "", *,
            usage: Mapping | None = None, settle_budget: bool = True,
            capture_usage: bool = True) -> ChildRecord:
        return self._record_outcome(
            child_id, "needs_reconciliation", detail, usage=usage,
            settle_budget=settle_budget, capture_usage=capture_usage)

    def _record_outcome(self, child_id: str, kind: str,
                         detail: str = "", *,
                         usage: Mapping | None = None,
                         settle_budget: bool = True,
                         capture_usage: bool = True) -> ChildRecord:
        """Record a terminal outcome and release the child's reservation.

        失败路径也尽量带上用量：父账本已经按实际 token 回冲，回执不应显示为空。
        用量快照异常（例如超出父余量）时降级为 None，不阻断记账。
        未知副作用的终态可不读取或结算可能正被回调持有的父预算锁；此时
        reservation 保留为保守占用，待父 run 后续对账。
        """
        if type(settle_budget) is not bool or type(capture_usage) is not bool:
            raise TypeError("settle_budget and capture_usage must be booleans")
        with self._lock:
            if capture_usage:
                supplied = dict(self._parent.nested_usage(child_id) or {})
                if usage is not None:
                    supplied.update(dict(usage))
                try:
                    snapshot = self._usage_snapshot(child_id, supplied)
                except SubtaskLimitError:
                    snapshot = None
            else:
                supplied = {}
                snapshot = None
            record = self._record(child_id, kind, detail, usage=snapshot)
            self._settled.add(child_id)
            if settle_budget:
                self._parent.settle_nested_budget(
                    child_id,
                    attempts=(supplied.get("attempts") if snapshot is None
                             else snapshot.get("attempts")),
                    tokens=(supplied.get("tokens") if snapshot is None
                            else snapshot.get("tokens")),
                    usage_known=(capture_usage and usage is not None
                                 and snapshot is not None))
            return record
