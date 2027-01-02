"""Subagent bridge for the web console.

Four model-facing tools map to child AgentRuntimes, each with its own
conversation, budget and cancel event: ``subagent`` waits for one receipt,
while ``subagent_start``/``subagent_result``/``subagent_cancel`` expose a
run-scoped handle. Child events are relayed to the parent SSE stream with a
``child_id`` so the UI can show and stop each child.
"""
from __future__ import annotations

import json
import math
import threading
from typing import Any, Mapping, Sequence
from uuid import uuid4

from oi_core.contracts import PromptProfile, RuntimeEvent, ToolCall, ToolResult
from oi_core.engineer_envelope import (
    BinaryGrade, BinaryScore, EngineerTaskEnvelope, engineer_subagent_request,
    evidence_ref_satisfies, tool_evidence_refs,
)
from oi_core.errors import ModelErrorKind
from oi_core.observability.diagnostics import safe_diagnostic_identifier
from oi_core.tasks.process_worker import ProcessWorkerRuntime, ProcessWorkerSpec
from oi_core.tasks.process_worker_api import from_wire, to_wire, tool_specs_to_wire
from oi_core.tasks.kernel import RoleProfile, filter_tools_for_profile
from oi_core.tasks.subagent import (
    ChildRuntime,
    SubagentDispatcher,
    SubagentFuture,
    SubagentReceipt,
    SubagentRequest,
)
from oi_core.tools import ToolEffect, ToolSpec
from ..subagent_process_broker import ParentSubagentBroker
from ..subagent_tools import child_tool_specs
from .anthropic_adapter import AnthropicMessagesAdapter
from .goal_bridge import (
    _SAFE_ERROR_ROUTES,
    _safe_blocked_response_classification,
    _stable_run_error_classification,
)
from .model import OpenAIChatAdapter
from .prompt_profiles import (
    EmptyPromptTemplateError,
    PromptProfileModelMismatchError,
    PromptProfileResolverMissingError,
    PromptProfileTaskTypeError,
    PromptTemplateHashMismatchError,
    sha256_utf8,
)

SUBAGENT_INSTRUCTION = """
You are a sub-agent. You run in an isolated worker with your own conversation and
your own budget, and you cannot spawn another sub-agent. Do one scoped task
and report what you found; do not ask the user anything.
"""


def _safe_engineer_failure(error: BaseException) -> tuple[str, str]:
    """Project one engineer failure to stable, non-sensitive fields."""
    candidate = getattr(error, "kind", None)
    if candidate is None:
        candidate = getattr(error, "error_kind", None)
    try:
        error_code = ModelErrorKind(candidate).value
    except (TypeError, ValueError):
        error_code = ModelErrorKind.UNKNOWN.value
    return _stable_run_error_classification(error_code), error_code


def _fill_null_budget_quotas(
        values: Sequence[int | None], available: int | None, *,
        label: str) -> tuple[int | None, ...]:
    """Validate explicit quotas and split a finite parent remainder."""
    quotas = tuple(values)
    if type(available) is not int:
        return quotas
    explicit = sum(value for value in quotas if value is not None)
    if explicit > available:
        raise ValueError(
            f"per-engineer {label} budgets exceed parent budget")
    if None not in quotas:
        return quotas
    missing = tuple(index for index, value in enumerate(quotas) if value is None)
    remaining = available - explicit
    base, remainder = divmod(remaining, len(missing))
    filled = list(quotas)
    for offset, index in enumerate(missing):
        filled[index] = base + (1 if offset < remainder else 0)
    return tuple(filled)


def _apply_engineer_tool_allowlist(
    specs: Mapping[str, ToolSpec], request: SubagentRequest,
) -> dict[str, ToolSpec]:
    """Apply a trusted EngineerTaskEnvelope tool allowlist at build time."""
    metadata = request.metadata
    if request.role != "engineer" or not isinstance(metadata, Mapping):
        return dict(specs)
    if "tool_allowlist" not in metadata and "path_allowlist" not in metadata:
        return dict(specs)
    raw_allowlist = metadata.get("tool_allowlist", tuple(specs))
    if not isinstance(raw_allowlist, (list, tuple)) or any(
            not isinstance(name, str) or not name.strip()
            for name in raw_allowlist):
        raise ValueError("engineer tool_allowlist must contain non-empty names")
    disallowed_tools = (frozenset({"bash", "job"})
                        if "path_allowlist" in metadata else frozenset())
    profile = RoleProfile(
        role="engineer",
        allowed_tools=frozenset(raw_allowlist) - disallowed_tools,
        disallowed_tools=disallowed_tools,
        omit_context=True)
    names = filter_tools_for_profile(specs.keys(), profile)
    return {name: specs[name] for name in names}


def _engineer_path_allowlist(request: SubagentRequest) -> tuple[str, ...] | None:
    metadata = request.metadata
    if request.role != "engineer" or not isinstance(metadata, Mapping):
        return None
    if "path_allowlist" not in metadata:
        return None
    raw_allowlist = metadata["path_allowlist"]
    if not isinstance(raw_allowlist, (list, tuple)) or any(
            not isinstance(path, str) or not path.strip()
            for path in raw_allowlist):
        raise ValueError("engineer path_allowlist must contain non-empty paths")
    return tuple(raw_allowlist)


def _trusted_engineer_target_model(session: Any,
                                   request: SubagentRequest) -> str | None:
    """Return the server-bound handoff model for one engineer request.

    The public Web tools never populate ``SubagentRequest.metadata``.  Internal
    Goal dispatches still have to prove that their envelope belongs to this
    session before a handoff model can affect a child adapter.  A missing or
    mismatched proof fails closed and keeps the parent's model.
    """
    if request.role != "engineer" or not isinstance(request.metadata, Mapping):
        return None
    bundle = getattr(session, "goal_contract_bundle", None)
    metadata = request.metadata
    bundle_set = getattr(session, "goal_contract_bundle_set", None)
    candidates = tuple(getattr(bundle_set, "bundles", ()) or ())
    if not candidates and bundle is not None:
        candidates = (bundle,)
    if not candidates:
        return None
    matched = []
    for candidate in candidates:
        expected = {
            "goal_id": getattr(getattr(candidate, "intent_slice", None),
                               "parent_goal_id", ""),
            "generation": getattr(getattr(candidate, "intent_slice", None),
                                  "generation", None),
            "envelope_hash": getattr(candidate, "envelope_hash", ""),
        }
        if all(value not in (None, "") and metadata.get(key) == value
               for key, value in expected.items()):
            matched.append(candidate)
    if len(matched) != 1:
        return None
    handoff = getattr(matched[0], "context_handoff", None)
    target_model = str(getattr(handoff, "target_model_id", "") or "").strip()
    raw_profile = metadata.get("prompt_profile")
    bound_profile = getattr(
        getattr(matched[0], "engineer_envelope", None), "prompt_profile", None
    )
    if bound_profile is not None:
        expected_profile = bound_profile.to_dict()
        if not isinstance(raw_profile, Mapping) or dict(raw_profile) != expected_profile:
            raise ValueError("engineer prompt_profile does not match envelope")
    elif raw_profile is not None:
        raise ValueError("engineer prompt_profile is not bound to envelope")
    if raw_profile is not None:
        if not isinstance(raw_profile, Mapping):
            raise ValueError("engineer prompt_profile must be an object")
        profile_model = str(raw_profile.get("model_id") or "").strip()
        if not profile_model:
            raise ValueError("engineer prompt_profile must declare model_id")
        if not target_model:
            raise ValueError(
                "engineer prompt_profile requires a trusted target model handoff"
            )
        if profile_model != target_model:
            raise ValueError("engineer prompt_profile model does not match handoff")
    return target_model or None


def _request_engineer_prompt_profile(
        request: SubagentRequest) -> PromptProfile | None:
    """Parse an explicitly bound engineer profile without changing ordinary children."""
    if request.role != "engineer" or not isinstance(request.metadata, Mapping):
        return None
    if "prompt_profile" not in request.metadata:
        return None
    return PromptProfile.from_dict(request.metadata["prompt_profile"])


def _bound_engineer_envelope(request: SubagentRequest) -> EngineerTaskEnvelope | None:
    """Parse the trusted engineer request and prove its metadata binding."""
    if request.role != "engineer":
        return None
    metadata = request.metadata
    if not isinstance(metadata, Mapping):
        raise ValueError("engineer request metadata is missing")
    # Older extension callers may use the generic engineer role without an
    # EngineerTaskEnvelope.  A Goal-internal request is different.  Its
    # goal/envelope identity is already a claim of controlled dispatch, so it
    # must fail closed instead of falling through to all tools and parent
    # context when the envelope marker is missing.
    if "report_schema" not in metadata:
        if any(key in metadata for key in ("goal_id", "envelope_hash")):
            raise ValueError(
                "Goal engineer request requires an EngineerTaskEnvelope"
            )
        return None
    try:
        payload = json.loads(request.task)
    except (TypeError, ValueError) as exc:
        raise ValueError("engineer request task is not valid JSON") from exc
    if type(payload) is not dict or set(payload) != {"engineer_envelope"}:
        raise ValueError("engineer request task does not contain one envelope")
    try:
        envelope = EngineerTaskEnvelope.from_dict(payload["engineer_envelope"])
        expected_metadata = engineer_subagent_request(envelope).metadata
    except Exception as exc:
        raise ValueError("engineer request envelope is invalid") from exc
    if dict(metadata) != dict(expected_metadata or {}):
        raise ValueError("engineer envelope metadata does not match its task")
    return envelope


def _resolve_engineer_prompt_template(session: Any, profile: PromptProfile,
                                      child_adapter: Any) -> str:
    """Resolve and verify the exact template for one engineer child."""
    if "goal_engineer" not in profile.task_types:
        raise PromptProfileTaskTypeError(
            "engineer prompt_profile task_types must include goal_engineer"
        )
    actual_model = getattr(child_adapter, "model", None)
    if actual_model != profile.model_id:
        raise PromptProfileModelMismatchError(
            "engineer child adapter model does not match prompt_profile: "
            f"{actual_model!r} != {profile.model_id!r}"
        )
    resolver = getattr(session, "prompt_profile_resolver", None)
    resolve = (resolver if callable(resolver)
               else getattr(resolver, "resolve", None))
    if not callable(resolve):
        raise PromptProfileResolverMissingError(
            "engineer prompt_profile requires a callable resolver"
        )
    template = resolve(profile)
    if not isinstance(template, str) or not template.strip():
        raise EmptyPromptTemplateError(
            f"prompt profile {profile.prompt_id} resolved to an empty template"
        )
    if sha256_utf8(template) != profile.template_sha256:
        raise PromptTemplateHashMismatchError(
            f"prompt profile {profile.prompt_id} resolved template hash mismatch"
        )
    return template


def _engineer_reasoning_effort(session: Any,
                               profile: PromptProfile | None) -> str | None:
    """Resolve the engineer runtime effort from its bound profile.

    Engineer children must not inherit an advisor-wide effort blindly. The
    privacy-first Fable profile is intentionally bounded to ``low`` because
    the real provider exposes no usable reasoning stream for that model and
    ``max`` repeatedly consumed the whole output cap without a continuation.
    Other profiles retain the session setting until they acquire their own
    measured profile contract.
    """
    if isinstance(profile, PromptProfile):
        if profile.runtime_config_ref in {
            "prompt.model_prompt.fable.privacy_first.runtime",
            "prompt.model_prompt.astra.authorization_first.runtime",
        }:
            return "low"
    effort = str(getattr(session, "reasoning_effort", "") or "").strip()
    return effort if effort and effort != "auto" else None

SUBAGENT_TOOL_SPEC = ToolSpec(
    "subagent", ("task",),
    ("label", "max_turns", "max_request_attempts", "max_model_tokens"),
    effect=ToolEffect.WRITE, capabilities=("subagent.dispatch",),
    max_output_chars=8000,
    # Every call owns its own child session, so several children may run at
    # the same time inside one batch. This matches the local chat surface.
    concurrent_safe=True)
SUBAGENT_START_TOOL_SPEC = ToolSpec(
    "subagent_start", ("task",),
    ("label", "max_turns", "max_request_attempts", "max_model_tokens"),
    effect=ToolEffect.WRITE, capabilities=("subagent.dispatch",),
    max_output_chars=1000, concurrent_safe=True)
SUBAGENT_RESULT_TOOL_SPEC = ToolSpec(
    "subagent_result", ("child_id",), read_only=True, parallel_safe=True,
    effect=ToolEffect.READ, capabilities=("subagent.dispatch",),
    max_output_chars=8000)
SUBAGENT_CANCEL_TOOL_SPEC = ToolSpec(
    "subagent_cancel", ("child_id",), effect=ToolEffect.WRITE,
    capabilities=("subagent.dispatch",), max_output_chars=1000)

_ENGINEER_DIAGNOSTIC_FIELDS: dict[str, tuple[str, ...]] = {
    "model_completed": (
        "turn", "finish_reason", "incomplete", "input_tokens", "output_tokens",
        "request_attempts", "total_request_attempts", "duration_seconds",
        "ttft_seconds", "tool_calls", "blocked",
    ),
    "output_truncated": (
        "turn", "stage", "finish_reason", "continuation", "output_limit",
    ),
    "run_summary": (
        "status", "error_kind", "turns", "request_attempts", "input_tokens",
        "output_tokens", "usage_complete", "duration_seconds", "model_seconds",
        "tool_seconds", "model_calls", "compactions", "tool_calls",
        "cache_read_tokens", "cache_hit_rate",
    ),
    "runtime_error": ("category", "error_kind", "retryable", "status_code"),
    "budget_exceeded": ("budget", "limit", "used"),
    "budget_warn": ("level", "occupancy", "remaining", "dimension", "hint"),
    "budget_snapshot": (
        "phase", "max_attempts", "attempts_used", "attempts_remaining",
        "max_tokens", "tokens_used", "tokens_reserved", "tokens_remaining",
        "output_tokens", "token_reservation", "settled_tokens",
    ),
}
_ENGINEER_DIAGNOSTIC_ENUMS = frozenset({
    "finish_reason", "error_kind", "category", "stage", "phase",
    "budget", "dimension", "hint", "level",
})
_ENGINEER_DIAGNOSTIC_METRICS = (
    "requested_output_tokens", "effective_output_tokens",
    "output_limit_clamped", "elapsed_seconds", "attempt_prepare_seconds",
    "attempt_send_seconds", "attempt_wait_headers_seconds",
    "attempt_headers_seconds", "attempt_request_bytes", "cache_read_tokens",
    "usage_covered_attempts", "last_request_input_tokens", "ttft_seconds",
    "stream",
)


def _engineer_diagnostic_value(key: str, value: Any) -> Any:
    """Project one scalar to a bounded, non-content diagnostic value."""
    if key in _ENGINEER_DIAGNOSTIC_ENUMS:
        return safe_diagnostic_identifier(value) or None
    if isinstance(value, bool) or (type(value) is int and value >= 0):
        return value
    if type(value) is float and math.isfinite(value) and value >= 0:
        return value
    return None


def subagent_receipt_text(receipt: SubagentReceipt) -> str:
    usage = dict(receipt.usage or {})
    return (
        f"subagent {receipt.child_id}: {receipt.status}\n"
        f"turns={receipt.turns} attempts={usage.get('attempts')} "
        f"tokens={usage.get('tokens')} tools={usage.get('tool_uses')}\n"
        f"summary: {receipt.summary or '(no answer)'}"
    )[:4000]


class WebSubagentBridge:
    """Dispatch children under the current run's budget and relay their events."""

    def __init__(self, session: Any, *, tool_specs: Mapping[str, Any],
                 executor: Any, max_children: int = 4) -> None:
        self.session = session
        self._tool_specs = dict(tool_specs)
        self._executor = executor
        self._max_children = max_children
        self._dispatcher: SubagentDispatcher | None = None
        self._budget: Any = None
        self._lock = threading.RLock()
        self.records: dict[str, dict[str, Any]] = {}
        self._futures: dict[str, SubagentFuture] = {}
        self._child_adapters: dict[str, Any] = {}
        self._child_workers: dict[str, ProcessWorkerRuntime] = {}
        self._engineer_envelopes: dict[str, EngineerTaskEnvelope] = {}
        self._engineer_batch_ids: dict[str, str] = {}
        self._engineer_tool_evidence_refs: dict[str, set[str]] = {}
        self._engineer_tool_seen: set[str] = set()
        self._engineer_approvals: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._active_engineer_children: set[str] = set()

    # -- lifecycle ----------------------------------------------------
    def bind(self, budget: Any, parent_run_id: str) -> None:
        """Attach the current run's budget; a new budget gets a new dispatcher."""
        with self._lock:
            if self._dispatcher is not None and self._budget is budget:
                return
            if self._futures:
                raise RuntimeError("previous subagent run was not finalized")
            self._budget = budget
            self._dispatcher = SubagentDispatcher(
                budget, build_child=self._build_child,
                parent_session_id=self.session.session_id,
                parent_run_id=parent_run_id, max_children=self._max_children,
                emit=self._emit, interrupt_child=self._interrupt_child)

    @property
    def dispatcher(self) -> SubagentDispatcher | None:
        return self._dispatcher

    def cancel(self, child_id: str) -> bool:
        key = str(child_id or "").strip()
        with self._lock:
            future = self._futures.get(key)
            adapter = self._child_adapters.get(key)
            worker = self._child_workers.get(key)
            dispatcher = self._dispatcher
        if future is None or future.done():
            return False
        cancelled = (dispatcher.cancel(key) if dispatcher is not None
                     else future.cancel())
        if not cancelled:
            return False
        if worker is not None:
            # Explicit child cancellation escalates immediately; parent shutdown
            # still uses the dispatcher's bounded cooperative grace first.
            if dispatcher is not None:
                dispatcher.interrupt(key)
            else:
                worker.interrupt()
            return True
        future.force_cancel()
        # In-process test/extension adapters may still expose an interrupt hook.
        if adapter is not getattr(self.session, "adapter", None):
            interrupt = getattr(adapter, "interrupt", None)
            if callable(interrupt):
                try:
                    interrupt()
                except Exception:
                    pass
        return True

    def cancel_all(self) -> int:
        with self._lock:
            pending = [future.child_id for future in self._futures.values()
                       if not future.done()]
        return sum(int(self.cancel(child_id)) for child_id in pending)

    def pending_engineer_approvals(self) -> list[dict[str, Any]]:
        """Return safe approval cards for tool calls blocked in engineer workers."""
        with self._lock:
            return [
                {
                    "run_id": item["run_id"],
                    "call_id": item["call_id"],
                    "tool_name": item["tool_name"],
                    "arguments_sha256": item["arguments_sha256"],
                    "child_id": item["child_id"],
                    "engineer": True,
                }
                for item in self._engineer_approvals.values()
            ]

    def _persist_engineer_approval_event(
            self, kind: str, item: Mapping[str, Any], *,
            status: str, approved: bool | None = None) -> None:
        """Persist a secret-free approval card without making it resumable."""
        store = getattr(self.session, "store", None)
        if store is None or not callable(getattr(store, "append_ui_event", None)):
            return
        payload: dict[str, Any] = {
            "kind": kind,
            "engineer": True,
            "child_id": str(item.get("child_id", "")),
            "run_id": str(item.get("run_id", "")),
            "call_id": str(item.get("call_id", "")),
            "tool_name": str(item.get("tool_name", "")),
            "arguments_sha256": str(item.get("arguments_sha256", "")),
            "status": status,
        }
        if approved is not None:
            payload["approved"] = bool(approved)
        try:
            store.append_ui_event(self.session.session_id, payload)
        except Exception:
            # Approval must remain live even when observability storage is unavailable.
            return

    def resolve_engineer_approval(self, run_id: str, call_id: str, *,
                                  approved: bool, remember: bool = False
                                  ) -> dict[str, Any] | None:
        """Resolve one live engineer approval without exposing raw arguments."""
        with self._lock:
            match = next(
                (item for item in self._engineer_approvals.values()
                 if item["run_id"] == run_id and item["call_id"] == call_id),
                None,
            )
            if match is None:
                return None
            active = getattr(self, "_active_engineer_children", None)
            if active is not None and match["child_id"] not in active:
                return {"ok": False, "error_code": "engineer_child_inactive"}
            match["approved"] = bool(approved)
            match["remember"] = bool(remember)
            card = {
                "run_id": match["run_id"], "call_id": match["call_id"],
                "tool_name": match["tool_name"], "child_id": match["child_id"],
            }
            self._persist_engineer_approval_event(
                "engineer_approval_resolved", match,
                status="approved" if approved else "rejected", approved=approved)
            match["event"].set()
        self.session.hub.publish(
            "approval_resolved", run_id=run_id, call_id=call_id,
            approved=bool(approved), remembered=bool(remember),
            status="approved" if approved else "rejected",
            tool=card["tool_name"], child_id=card["child_id"], engineer=True)
        return {"ok": True, **card, "status": "approved" if approved else "rejected"}

    def _request_engineer_approval(self, child_id: str, run_id: str,
                                   call: ToolCall, decision: Any,
                                   original_arguments: Mapping[str, Any]) -> bool:
        key = (child_id, run_id, call.id)
        waiter = {
            "child_id": child_id, "run_id": run_id, "call_id": call.id,
            "tool_name": call.name,
            "arguments_sha256": str(getattr(decision, "arguments_sha256", "")),
            "event": threading.Event(), "approved": False,
        }
        with self._lock:
            active = getattr(self, "_active_engineer_children", None)
            if active is not None and child_id not in active:
                return False
            self._engineer_approvals[key] = waiter
        self._persist_engineer_approval_event(
            "engineer_approval_pending", waiter, status="pending")
        self.session.pending_approvals = self.pending_engineer_approvals()
        self.session.hub.publish(
            "state", busy=True, status="waiting_approval",
            messages=len(getattr(self.session, "messages", ())),
            pending_approvals=self.session.pending_approvals)
        try:
            while not waiter["event"].wait(0.1):
                with self._lock:
                    if key not in self._engineer_approvals:
                        return False
            return bool(waiter["approved"])
        finally:
            with self._lock:
                self._engineer_approvals.pop(key, None)
            self.session.pending_approvals = self.pending_engineer_approvals()

    def _reject_engineer_approvals(self) -> None:
        with self._lock:
            waiters = tuple(self._engineer_approvals.values())
            if not waiters:
                return
            self._engineer_approvals.clear()
        for waiter in waiters:
            waiter["approved"] = False
            self._persist_engineer_approval_event(
                "engineer_approval_resolved", waiter,
                status="rejected", approved=False)
            waiter["event"].set()
        self.session.pending_approvals = self.pending_engineer_approvals()

    def _interrupt_child(self, child_id: str) -> bool:
        """Force-abort one child's in-flight provider read.

        职责：把「取消」从请求升级成能真正打断阻塞读的动作。前置：子会话正
        在读 provider 响应。易误解点：非 OpenAI 子适配器可能与父会话共用同一个
        对象，而 ``interrupt()`` 是全局的——中断它会把父自己正在读的响应一起
        打死，所以只在子会话确实持有独立对象时才中断。
        """
        with self._lock:
            future = self._futures.get(child_id)
            worker = self._child_workers.get(child_id)
            adapter = self._child_adapters.get(child_id)
        if future is None or future.done():
            return False
        if worker is not None:
            return worker.interrupt()
        if adapter is None or adapter is getattr(self.session, "adapter", None):
            return False
        interrupt = getattr(adapter, "interrupt", None)
        if not callable(interrupt):
            return False
        try:
            return bool(interrupt())
        except Exception:
            return False

    def finish_run(self) -> None:
        """Close this run's children before releasing the parent run budget.

        职责：按「取消 → 有界等 → 强制中断 → 有界等 → 抛弃并隔离」收尾，并把
        每个孩子的终态回填到 UI 记录。前置：本 run 已进入收尾。易误解点：
        ``finish_run`` 的契约是**一定返回**，不是**一定等到子线程退出**；被抛弃
        的孩子已被封住预算与日志，不会再写父会话或花父 run 的钱。
        """
        self._reject_engineer_approvals()
        with self._lock:
            futures = list(self._futures.items())
            dispatcher = self._dispatcher
        self._finish_futures(futures, dispatcher=dispatcher,
                             scoped_cancel=False, clear_all=True)
        # A late worker can register an approval while close_children is
        # unwinding. Wake that waiter after the active-child maps are cleared.
        self._reject_engineer_approvals()

    def _finish_futures(self, futures: Sequence[tuple[str, SubagentFuture]], *,
                        dispatcher: SubagentDispatcher | None,
                        scoped_cancel: bool, clear_all: bool) -> None:
        """按 ``finish_run`` 规则收敛指定 futures 并清理其桥接映射。"""
        pending = [(child_id, future) for child_id, future in futures
                   if not future.done()]
        if dispatcher is not None:
            dispatcher.close_children(
                [future for _child_id, future in pending],
                scoped_cancel=scoped_cancel,
            )
        for child_id, future in futures:
            try:
                receipt = future.result(timeout=0)
            except BaseException as exc:
                if not future.done():
                    # Still running: the parent gave up on it, so the record is
                    # "killed", not the wait timeout that ended the close.
                    self._record_abandoned(child_id)
                elif not future.abandoned_by_parent:
                    self._record_failure(child_id, exc)
            else:
                if future.abandoned_by_parent:
                    # The parent already recorded this child as abandoned; a
                    # late receipt must not make a closed run look successful.
                    self._record_abandoned(child_id)
                else:
                    self._record_receipt(receipt)
        with self._lock:
            if clear_all:
                self._futures.clear()
                self._child_adapters.clear()
                self._child_workers.clear()
                self._engineer_envelopes.clear()
                self._engineer_batch_ids.clear()
                self._engineer_tool_evidence_refs.clear()
                self._engineer_tool_seen.clear()
                self._active_engineer_children.clear()
            else:
                for child_id, future in futures:
                    if self._futures.get(child_id) is future:
                        self._futures.pop(child_id, None)
                    self._child_adapters.pop(child_id, None)
                    self._child_workers.pop(child_id, None)
                    envelope = self._engineer_envelopes.pop(child_id, None)
                    self._engineer_batch_ids.pop(
                        getattr(envelope, "envelope_hash", ""), None)
                    self._engineer_tool_evidence_refs.pop(child_id, None)
                    self._engineer_tool_seen.discard(child_id)
                    self._active_engineer_children.discard(child_id)

    def _record_abandoned(self, child_id: str) -> None:
        """Close the UI record for a child the parent gave up on.

        The dispatcher's ledger owns the terminal outcome. Reporting ``killed``
        unconditionally would hide a ``needs_reconciliation`` child whose
        side effect outcome is still unknown.
        """
        status = ""
        dispatcher = self._dispatcher
        if dispatcher is not None:
            try:
                status = str(dispatcher.child_status(child_id) or "")
            except Exception:
                status = ""
        if not status:
            status = "killed"
        error = ("abandoned at parent close" if status == "killed"
                 else f"abandoned at parent close; parent ledger recorded {status}")
        with self._lock:
            record = self.records.setdefault(child_id, {"child_id": child_id})
            publish = not record.get("receipt_published", False)
            record.update({"status": status, "receipt_published": True,
                           "error": error})
        if publish:
            self.session.hub.publish("subagent_receipt", child_id=child_id,
                                     status=status, error=error)

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(record) for record in self.records.values()]

    @staticmethod
    def _grade_from_evidence(envelope: EngineerTaskEnvelope,
                             evidence_refs: set[str]) -> BinaryGrade:
        available = set(evidence_refs)
        scores = []
        for rubric in envelope.acceptance_rubric:
            evidence = tuple(sorted(
                ref for ref in available if ref in rubric.required_evidence))
            score = int(all(
                evidence_ref_satisfies(required, available)
                for required in rubric.required_evidence
            ))
            scores.append(BinaryScore(rubric.rubric_id, score, evidence))
        return BinaryGrade.from_envelope(
            envelope, tuple(scores), "automated_check")

    def _engineer_verified_evidence(self, envelope: EngineerTaskEnvelope,
                                    child_id: str) -> set[str]:
        """Ask an explicit parent-owned verifier for bounded child evidence.

        The verifier is optional and runs only after a completed engineer child.
        It may return evidence already required by the envelope, for example a
        file-content or conflict check.  Unknown evidence is discarded so this
        hook cannot silently expand a child rubric.
        """
        binding = getattr(
            self.session, "_engineer_batch_verifier_binding_for_bundle", None)
        if callable(binding):
            try:
                verifier = binding(
                    getattr(self.session, "goal_contract_bundle", None))[0]
            except Exception:
                return set()
        else:
            verifier = getattr(self.session, "engineer_batch_verifier", None)
        if not callable(verifier):
            return set()
        try:
            raw = verifier(
                envelope, child_id, str(getattr(self.session, "workspace", "")),
            )
        except Exception:
            return set()
        if isinstance(raw, (str, bytes)):
            return set()
        try:
            candidates = tuple(raw)
        except Exception:
            return set()
        if len(candidates) > 64:
            return set()
        allowed = tuple(
            evidence
            for rubric in envelope.acceptance_rubric
            for evidence in rubric.required_evidence
        ) + tuple(envelope.required_evidence)
        accepted: set[str] = set()
        for candidate in candidates:
            if (not isinstance(candidate, str) or not candidate.strip()
                    or len(candidate) > 512):
                return set()
            if not any(evidence_ref_satisfies(required, {candidate})
                       for required in allowed):
                return set()
            accepted.add(candidate)
        return accepted

    def _durable_engineer_tool_evidence(
            self, envelope: EngineerTaskEnvelope, run_id: str) -> set[str]:
        """Recover successful tool evidence from the child run ledger.

        The process-worker callback can arrive after the terminal receipt.  The
        SQLite invocation row is the durable source for the same run and keeps
        this fallback bounded by the approved envelope.
        """
        store = getattr(self.session, "store", None)
        list_invocations = getattr(store, "list_tool_invocations", None)
        if not callable(list_invocations) or not isinstance(run_id, str) or not run_id.strip():
            return set()
        try:
            invocations = list_invocations(run_id)
        except Exception:
            return set()
        if not isinstance(invocations, (list, tuple)):
            return set()
        evidence_refs: set[str] = set()
        for invocation in invocations:
            if not isinstance(invocation, Mapping):
                continue
            if invocation.get("state") != "completed":
                continue
            call_id = invocation.get("call_id")
            name = invocation.get("name")
            arguments = invocation.get("arguments")
            payload = invocation.get("result")
            if (not isinstance(call_id, str) or not isinstance(name, str)
                    or not isinstance(arguments, Mapping)
                    or not isinstance(payload, Mapping)):
                continue
            try:
                call = ToolCall(
                    id=call_id, name=name, arguments=arguments,
                    ordinal=(invocation.get("ordinal", 0)
                              if type(invocation.get("ordinal", 0)) is int else 0),
                )
                result = ToolResult(
                    call_id=call_id, name=name,
                    output=str(payload.get("output", "") or ""),
                    status=str(payload.get("status", "completed") or "completed"),
                    error=str(payload.get("error", "") or ""),
                    side_effect_unknown=bool(payload.get("side_effect_unknown", False)),
                    artifact_uri=str(payload.get("artifact_uri", "") or ""),
                    exit_code=(payload.get("exit_code")
                               if type(payload.get("exit_code")) is int else None),
                )
                evidence_refs.update(
                    tool_evidence_refs(envelope, call, result, self.session.workspace))
            except Exception:
                continue
        return evidence_refs

    def _observe_engineer_tool_result(self, child_id: str,
                                      envelope: EngineerTaskEnvelope,
                                      call: ToolCall, result: ToolResult) -> None:
        """Keep only deterministic evidence refs from one parent-side result."""
        if (not isinstance(call, ToolCall) or not isinstance(result, ToolResult)
                or call.id != result.call_id or call.name != result.name):
            return
        try:
            refs = tool_evidence_refs(
                envelope, call, result, self.session.workspace)
        except Exception:
            return
        with self._lock:
            current = self._engineer_envelopes.get(child_id)
            if (current is None or current.envelope_hash != envelope.envelope_hash):
                return
            self._engineer_tool_seen.add(child_id)
            self._engineer_tool_evidence_refs.setdefault(child_id, set()).update(refs)

    # -- dispatch -----------------------------------------------------
    def _record_receipt(self, receipt: SubagentReceipt) -> None:
        classification = ""
        error_code = ""
        with self._lock:
            record = self.records.setdefault(
                receipt.child_id, {"child_id": receipt.child_id})
            publish = not record.get("receipt_published", False)
            prompt_profile = record.get("prompt_profile")
            envelope = self._engineer_envelopes.get(receipt.child_id)
            engineer = (envelope is not None
                        or record.get("engineer_envelope") is True
                        or record.get("role") == "engineer")
            evidence_refs = set(
                self._engineer_tool_evidence_refs.get(receipt.child_id, set()))
            tool_seen = receipt.child_id in self._engineer_tool_seen
            if (engineer and str(getattr(receipt, "status", "") or "") == "blocked"):
                projected = _safe_blocked_response_classification(
                    getattr(receipt, "error_kind", ""))
                if projected is not None:
                    classification, error_code = projected
        grade = None
        # A terminal receipt that is not completed cannot receive an accepted
        # BinaryGrade, even when an earlier tool callback left enough evidence
        # in the parent.  The receipt status is part of the acceptance gate.
        if (str(getattr(receipt, "status", "") or "") == "completed"
                and envelope is not None):
            evidence_refs.update(
                self._durable_engineer_tool_evidence(envelope, receipt.run_id))
            evidence_refs.update(
                self._engineer_verified_evidence(envelope, receipt.child_id))
            tool_seen = tool_seen or bool(evidence_refs)
        if (str(getattr(receipt, "status", "") or "") == "completed"
                and envelope is not None and tool_seen):
            try:
                grade = self._grade_from_evidence(envelope, evidence_refs).to_dict()
            except Exception:
                # An invalid or incomplete projection is omitted rather than exposed.
                grade = None
        with self._lock:
            if engineer:
                record.update({
                    "status": receipt.status, "turns": receipt.turns,
                    "usage": dict(receipt.usage or {}),
                    "summary": "", "run_id": receipt.run_id,
                    "redacted": True, "receipt_published": True,
                })
                if classification:
                    record.update({
                        "classification": classification,
                        "error_code": error_code,
                    })
                for key in ("task", "text", "error", "tool_calls"):
                    record.pop(key, None)
            else:
                record.update({
                    "status": receipt.status, "turns": receipt.turns,
                    "usage": dict(receipt.usage or {}),
                    "summary": receipt.summary[:500],
                    "receipt_published": True,
                })
            if grade is not None:
                record["grade"] = grade
            elif engineer:
                record.pop("grade", None)
        if publish:
            payload = {
                "child_id": receipt.child_id,
                "status": receipt.status,
                "turns": receipt.turns,
                "usage": dict(receipt.usage or {}),
                "run_id": receipt.run_id,
                **({"prompt_profile": prompt_profile}
                   if isinstance(prompt_profile, Mapping) else {}),
            }
            if not engineer:
                payload["summary"] = receipt.summary[:500]
            else:
                payload["redacted"] = True
                if classification:
                    payload.update({
                        "classification": classification,
                        "error_code": error_code,
                    })
            if grade is not None:
                payload["grade"] = grade
            self.session.hub.publish("subagent_receipt", **payload)

    def _record_failure(self, child_id: str, error: BaseException) -> None:
        with self._lock:
            record = self.records.setdefault(child_id, {"child_id": child_id})
            publish = not record.get("receipt_published", False)
            engineer = (child_id in self._engineer_envelopes
                        or record.get("engineer_envelope") is True
                        or record.get("role") == "engineer")
            if engineer:
                classification, error_code = _safe_engineer_failure(error)
                text = "engineer_child_failed"
                record.update({"status": "failed",
                               "error": text,
                               "classification": classification,
                               "error_code": error_code,
                               "summary": "", "redacted": True,
                               "receipt_published": True})
            else:
                text = f"{type(error).__name__}: {error}"[:1000]
                record.update({"status": "failed", "error": text,
                               "receipt_published": True})
        if publish:
            payload = {"child_id": child_id, "status": "failed", "error": text}
            if engineer:
                payload.update({
                    "classification": classification,
                    "error_code": error_code,
                    "redacted": True,
                })
            self.session.hub.publish("subagent_receipt", **payload)

    def _start(self, request: SubagentRequest, *, unique_label: bool) -> SubagentFuture:
        dispatcher = self._dispatcher
        if dispatcher is None:
            raise RuntimeError("no active parent budget for a subagent")
        requested_label = str(request.label or "").strip()
        if unique_label:
            prefix = requested_label[:55] or "child"
            child_id = f"{prefix}-{uuid4().hex[:8]}"
        else:
            child_id = requested_label or f"child-{uuid4().hex[:8]}"
        effective = SubagentRequest(
            task=request.task, label=child_id, max_turns=request.max_turns,
            max_request_attempts=request.max_request_attempts,
            max_model_tokens=request.max_model_tokens,
            # Preserve trusted advisor-generated envelope metadata while the
            # bridge assigns its run-scoped child id.  The public Web tool
            # still cannot set these fields, so this does not widen dispatch
            # authority.
            role=request.role,
            metadata=request.metadata)
        engineer_envelope = _bound_engineer_envelope(effective)
        with self.session.lock:
            if self.session.cancel_event.is_set():
                raise RuntimeError("parent run is cancelling")
            with self._lock:
                raw_profile = (
                    request.metadata.get("prompt_profile")
                    if isinstance(request.metadata, Mapping)
                    else None
                )
                prompt_profile = (
                    dict(raw_profile) if isinstance(raw_profile, Mapping) else None
                )
                record = {
                    "child_id": child_id, "task": request.task,
                    "status": "running", "turns": 0, "usage": {},
                    "summary": "", "events": 0,
                    **({"prompt_profile": prompt_profile}
                       if prompt_profile is not None else {}),
                }
                if request.role == "engineer":
                    record.pop("task", None)
                    record["role"] = "engineer"
                    if engineer_envelope is not None:
                        record.update({
                            "engineer_envelope": True,
                            "task_id": engineer_envelope.task_id,
                            "envelope_hash": engineer_envelope.envelope_hash,
                        })
                self.records[child_id] = record
                started_projection = (
                    {
                        "task_id": engineer_envelope.task_id,
                        "envelope_hash": engineer_envelope.envelope_hash,
                    }
                    if engineer_envelope is not None else
                    ({"role": "engineer"} if request.role == "engineer" else
                     {"task": request.task[:500]})
                )
                self.session.hub.publish(
                    "subagent_started", child_id=child_id,
                    **started_projection,
                    **({"prompt_profile": prompt_profile}
                       if prompt_profile is not None else {}))
                if request.role == "engineer":
                    self._active_engineer_children.add(child_id)
                try:
                    future = dispatcher.dispatch_async(effective)
                except Exception as exc:
                    self._active_engineer_children.discard(child_id)
                    self._record_failure(child_id, exc)
                    raise
                self._futures[child_id] = future
        return future

    def start(self, request: SubagentRequest) -> SubagentFuture:
        return self._start(request, unique_label=True)

    def start_engineer(self, envelope: EngineerTaskEnvelope, *,
                       max_turns: int = 0,
                       max_request_attempts: int | None = None,
                       max_model_tokens: int | None = None,
                       batch_id: str | None = None) -> SubagentFuture:
        """Dispatch one server-bound EngineerTaskEnvelope.

        This is a control-plane seam.  It deliberately requires an already
        bound parent budget and derives the request metadata from the envelope
        instead of accepting caller-supplied role, Goal or permission fields.
        Public Web tools continue to use :meth:`start` and cannot call this
        method through model arguments.
        """
        if not isinstance(envelope, EngineerTaskEnvelope):
            raise TypeError("engineer dispatch requires an EngineerTaskEnvelope")
        self._bound_engineer_bundle(envelope)
        self._validate_engineer_prompt_profile(envelope)
        if self._dispatcher is None:
            raise RuntimeError("engineer dispatch requires an active parent budget")
        request = engineer_subagent_request(
            envelope, max_turns=max_turns,
            max_request_attempts=max_request_attempts,
            max_model_tokens=max_model_tokens,
        )
        _trusted_engineer_target_model(self.session, request)
        marker_batch_id = str(batch_id or "").strip()
        if batch_id is not None and not marker_batch_id:
            raise ValueError("engineer batch_id must be non-empty")
        if marker_batch_id:
            with self._lock:
                self._engineer_batch_ids[envelope.envelope_hash] = marker_batch_id
        try:
            return self.start(request)
        finally:
            if marker_batch_id:
                with self._lock:
                    if (self._engineer_batch_ids.get(envelope.envelope_hash)
                            == marker_batch_id):
                        self._engineer_batch_ids.pop(envelope.envelope_hash, None)

    def _bound_engineer_bundle(self, envelope: EngineerTaskEnvelope) -> Any:
        """Return the unique approved bundle bound to an engineer envelope."""
        bundle_set = getattr(self.session, "goal_contract_bundle_set", None)
        candidates = tuple(getattr(bundle_set, "bundles", ()) or ())
        if not candidates:
            bundle = getattr(self.session, "goal_contract_bundle", None)
            candidates = (bundle,) if bundle is not None else ()
        matching = [
            bundle for bundle in candidates
            if bundle.engineer_envelope.envelope_hash == envelope.envelope_hash
            and bundle.engineer_envelope.goal_id == envelope.goal_id
            and bundle.engineer_envelope.generation == envelope.generation
        ]
        if len(matching) != 1:
            raise ValueError("engineer envelope is not bound to this Goal session")
        return matching[0]

    @staticmethod
    def _validate_engineer_prompt_profile(
            envelope: EngineerTaskEnvelope) -> None:
        """Require the explicit control-plane identity for engineer dispatch."""
        profile = envelope.prompt_profile
        if profile is None:
            raise ValueError(
                "bound engineer envelope requires a non-empty prompt_profile"
            )
        if "goal_engineer" not in profile.task_types:
            raise ValueError(
                "engineer prompt_profile task_types must include goal_engineer"
            )

    def start_engineers(self, envelopes: Sequence[EngineerTaskEnvelope], *,
                        max_turns: int = 0,
                        max_request_attempts: int | None = None,
                        max_model_tokens: int | None = None,
                        per_engineer_limits: Mapping[str, Mapping[str, int | None]] | None = None,
                        batch_id: str | None = None,
                        ) -> tuple[SubagentFuture, ...]:
        """Dispatch approved engineer envelopes in input order.

        All envelopes are validated before the first child is started. This
        prevents a malformed later slice from leaving a partially dispatched
        batch. Execution and receipt accounting remain owned by the existing
        dispatcher and :meth:`start_engineer`.
        """
        if isinstance(envelopes, (str, bytes)) or not isinstance(envelopes,
                                                                  Sequence):
            raise TypeError("engineer envelopes must be a sequence")
        items = tuple(envelopes)
        if not items:
            raise ValueError("engineer envelopes must not be empty")
        marker_batch_id = str(batch_id or "").strip()
        if batch_id is not None and not marker_batch_id:
            raise ValueError("engineer batch_id must be non-empty")
        if any(not isinstance(item, EngineerTaskEnvelope) for item in items):
            raise TypeError("engineer envelopes must contain EngineerTaskEnvelope items")
        keys = tuple((item.goal_id, item.generation, item.envelope_hash)
                     for item in items)
        if len(set(keys)) != len(keys):
            raise ValueError("engineer envelopes must not repeat")
        for item in items:
            self._bound_engineer_bundle(item)
            self._validate_engineer_prompt_profile(item)
        if self._dispatcher is None:
            raise RuntimeError("engineer dispatch requires an active parent budget")
        normalized_limits: dict[str, dict[str, int | None]] | None = None
        if per_engineer_limits is not None:
            if not isinstance(per_engineer_limits, Mapping):
                raise TypeError("per_engineer_limits must be a mapping")
            expected = {item.task_id for item in items}
            if set(per_engineer_limits) != expected:
                raise ValueError("per_engineer_limits must match engineer tasks exactly")
            normalized_limits = {}
            fields = {"max_turns", "max_request_attempts", "max_model_tokens"}
            for item in items:
                raw = per_engineer_limits[item.task_id]
                if not isinstance(raw, Mapping) or set(raw) - fields:
                    raise ValueError("invalid per-engineer budget fields")
                values = {
                    "max_turns": max_turns,
                    "max_request_attempts": max_request_attempts,
                    "max_model_tokens": max_model_tokens,
                }
                for field, value in raw.items():
                    if value is not None and (type(value) is not int or value < 0):
                        raise ValueError("per-engineer budget values must be non-negative integers")
                    values[field] = value
                normalized_limits[item.task_id] = values
            token_values = tuple(
                values["max_model_tokens"] for values in normalized_limits.values()
            )
            available_tokens = self._budget.tokens_remaining
            if (type(available_tokens) is int
                    and all(type(value) is int for value in token_values)
                    and sum(token_values) > available_tokens):
                raise ValueError("per-engineer token budgets exceed parent budget")
        attempt_quotas: tuple[int | None, ...]
        if normalized_limits is not None:
            attempt_quotas = _fill_null_budget_quotas(
                tuple(
                    normalized_limits[item.task_id]["max_request_attempts"]
                    for item in items
                ),
                self._budget.attempts_remaining,
                label="attempt",
            )
        elif len(items) > 1:
            available_attempts = self._budget.attempts_remaining
            if type(max_request_attempts) is int:
                batch_attempts = max_request_attempts * len(items)
            elif type(available_attempts) is int:
                batch_attempts = available_attempts
            else:
                batch_attempts = None
            if type(batch_attempts) is int:
                if type(available_attempts) is int:
                    batch_attempts = min(batch_attempts, available_attempts)
                base, remainder = divmod(batch_attempts, len(items))
                attempt_quotas = tuple(
                    base + 1 if index < remainder else base
                    for index in range(len(items))
                )
            else:
                attempt_quotas = (None,) * len(items)
        else:
            attempt_quotas = (max_request_attempts,) * len(items)
        quotas: tuple[int | None, ...]
        if normalized_limits is not None:
            quotas = _fill_null_budget_quotas(
                tuple(
                    normalized_limits[item.task_id]["max_model_tokens"]
                    for item in items
                ),
                self._budget.tokens_remaining,
                label="token",
            )
        elif max_model_tokens is None and len(items) > 1:
            total = self._budget.tokens_remaining
            if type(total) is int and total >= 0:
                base, remainder = divmod(total, len(items))
                quotas = tuple(
                    base + 1 if index < remainder else base
                    for index in range(len(items))
                )
            else:
                quotas = (None,) * len(items)
        else:
            quotas = (max_model_tokens,) * len(items)
        for item, attempt_quota, quota in zip(items, attempt_quotas, quotas):
            child_turns = (
                normalized_limits[item.task_id]["max_turns"]
                if normalized_limits is not None else max_turns
            )
            request = engineer_subagent_request(
                item, max_turns=child_turns,
                max_request_attempts=attempt_quota,
                max_model_tokens=quota,
            )
            _trusted_engineer_target_model(self.session, request)
        started: list[SubagentFuture] = []
        try:
            for item, attempt_quota, quota in zip(items, attempt_quotas, quotas):
                child_turns = (
                    normalized_limits[item.task_id]["max_turns"]
                    if normalized_limits is not None else max_turns
                )
                started.append(self.start_engineer(
                    item, max_turns=child_turns,
                    max_request_attempts=attempt_quota,
                    max_model_tokens=quota, batch_id=marker_batch_id or None,
                ))
        except BaseException:
            try:
                self._finish_futures(
                    [(future.child_id, future) for future in started],
                    dispatcher=self._dispatcher, scoped_cancel=True,
                    clear_all=False,
                )
            except BaseException:
                pass
            raise
        return tuple(started)

    def result(self, child_id: str) -> tuple[str, SubagentReceipt | None, str]:
        key = str(child_id or "").strip()
        with self._lock:
            future = self._futures.get(key)
        if future is None:
            return "unknown", None, ""
        if not future.done():
            return "running", None, ""
        try:
            receipt = future.result(timeout=0)
        except BaseException as exc:
            self._record_failure(key, exc)
            with self._lock:
                record = self.records.get(key, {})
                engineer = (key in self._engineer_envelopes
                            or record.get("engineer_envelope") is True
                            or record.get("role") == "engineer")
            if engineer:
                return "failed", None, "engineer_child_failed"
            return "failed", None, f"{type(exc).__name__}: {exc}"[:1000]
        self._record_receipt(receipt)
        return receipt.status, receipt, ""

    def dispatch(self, request: SubagentRequest) -> SubagentReceipt:
        future = self._start(request, unique_label=False)
        try:
            receipt = future.result()
        except BaseException as exc:
            self._record_failure(future.child_id, exc)
            raise
        self._record_receipt(receipt)
        with self._lock:
            self._futures.pop(future.child_id, None)
            self._engineer_envelopes.pop(future.child_id, None)
            self._engineer_tool_evidence_refs.pop(future.child_id, None)
            self._engineer_tool_seen.discard(future.child_id)
            self._active_engineer_children.discard(future.child_id)
        return receipt

    def _emit(self, kind: str, payload: Mapping[str, Any]) -> None:
        data = dict(payload)
        child_id = str(data.get("child_id") or "")
        if child_id and child_id != "*":
            with self._lock:
                record = self.records.setdefault(child_id, {"child_id": child_id})
                if kind == "subagent_cancelled":
                    record["status"] = "cancelling"
                elif kind == "subagent_receipt":
                    record.update({
                        "status": str(data.get("status") or "completed"),
                        "turns": int(data.get("turns") or 0),
                        "usage": dict(data.get("usage") or {}),
                    })
        self.session.hub.publish("subagent_event", event_kind=kind,
                                 child_id=child_id, payload=data)

    # -- child build --------------------------------------------------
    def _build_child(self, budget: Any, child_id: str,
                     request: SubagentRequest) -> ChildRuntime:
        session = self.session
        child_session_id = f"{session.session_id}-sub-{child_id}"
        metadata = request.metadata
        engineer_envelope = _bound_engineer_envelope(request)
        if engineer_envelope is not None:
            self._bound_engineer_bundle(engineer_envelope)
        envelope_hash = (
            metadata.get("envelope_hash")
            if request.role == "engineer" and isinstance(metadata, Mapping)
            else None
        )
        engineer_profile = _request_engineer_prompt_profile(request)
        system_prompt = None
        engineer_prompt_template = None
        if engineer_profile is None:
            system_prompt = (
                SUBAGENT_INSTRUCTION
                if isinstance(envelope_hash, str) and envelope_hash
                else session.child_system_prompt(SUBAGENT_INSTRUCTION)
            )
        child_specs = _apply_engineer_tool_allowlist(
            child_tool_specs(self._tool_specs), request)
        if (request.role == "engineer" and isinstance(metadata, Mapping)
                and "path_allowlist" in metadata):
            requested_tools = sorted(metadata.get(
                "tool_allowlist", child_tool_specs(self._tool_specs)))
            effective_tools = sorted(child_specs)
            self.session.hub.publish(
                "engineer_tool_projection",
                child_id=child_id,
                requested_tools=requested_tools,
                effective_tools=effective_tools,
                removed_tools=sorted(
                    set(requested_tools) - set(effective_tools)),
                run_id=str(getattr(session, "active_run_id", "") or ""),
                reason="path_allowlist_shell_restriction",
            )
        target_model = _trusted_engineer_target_model(session, request)
        if target_model:
            child_adapter = session.new_child_adapter(target_model=target_model)
        else:
            # Preserve the original extension/test seam for ordinary children.
            child_adapter = session.new_child_adapter()
        if isinstance(child_adapter, AnthropicMessagesAdapter):
            api_format = "anthropic"
        elif isinstance(child_adapter, OpenAIChatAdapter):
            api_format = "openai"
        else:
            raise RuntimeError(
                "Web child adapters must be reconstructible in a spawn worker")
        if engineer_profile is not None:
            engineer_prompt_template = _resolve_engineer_prompt_template(
                session, engineer_profile, child_adapter)
            system_prompt = f"{engineer_prompt_template}\n{SUBAGENT_INSTRUCTION}"
        messages = [{"role": "system", "content": system_prompt},
                    {"role": "user", "content": request.task}]
        if session.store is not None and engineer_envelope is None:
            try:
                session.store.create_session(
                    child_session_id,
                    {"kind": "web-subagent", "parent": session.session_id,
                     "child_id": child_id}, messages)
            except Exception:
                pass

        workspace = str(session.workspace)
        worker_ref: dict[str, ProcessWorkerRuntime] = {}
        on_tool_result = None
        if engineer_envelope is not None:
            with self._lock:
                self._engineer_envelopes[child_id] = engineer_envelope
                self._engineer_tool_evidence_refs[child_id] = set()
                self._engineer_tool_seen.discard(child_id)
            on_tool_result = (
                lambda call, result: self._observe_engineer_tool_result(
                    child_id, engineer_envelope, call, result))
        broker = ParentSubagentBroker(
            child_id=child_id,
            session_id=child_session_id,
            workspace=workspace,
            tool_specs=child_specs,
            executor=self._executor,
            policy=session.policy,
            cancel_event=request.cancel_event,
            journal=lambda: getattr(worker_ref.get("worker"), "journal", None),
            path_allowlist=_engineer_path_allowlist(request),
            on_tool_result=on_tool_result,
            on_approval=(
                (lambda run_id, call, decision, original_arguments:
                 self._request_engineer_approval(
                     child_id, run_id, call, decision, original_arguments))
                if engineer_envelope is not None else None),
        )

        def relay_worker_event(payload: Mapping[str, Any]) -> None:
            event = from_wire(payload)
            if isinstance(event, RuntimeEvent):
                self._relay_child_event(child_id, event)

        parent_run_id = str(session.active_run_id or "")
        if not parent_run_id:
            raise RuntimeError("Web child requires an active parent run id")
        marker_batch_id = ""
        if engineer_envelope is not None:
            with self._lock:
                marker_batch_id = str(
                    self._engineer_batch_ids.get(
                        engineer_envelope.envelope_hash, "") or "").strip()
        payload = {
            "session_id": child_session_id,
            "parent_run_id": parent_run_id,
            "workspace": workspace,
            "system_prompt": system_prompt,
            "task": request.task,
            "max_turns": request.max_turns or session.subagent_max_turns,
            "max_request_attempts": budget.max_attempts,
            "max_model_tokens": budget.max_tokens,
            "context_window_tokens": session.context_window,
            "compact_budget_tokens": session.compact_budget,
            # The child keeps the parent's automatic compaction; the parent
            # runtime builds the same LlmAutoCompactor over its adapter.
            "auto_compact": True,
            "reasoning_effort": _engineer_reasoning_effort(
                session, engineer_profile),
            "model_capabilities": to_wire(session.capabilities),
            "tool_specs": tool_specs_to_wire(child_specs),
            "journal_enabled": (
                session.store is not None and engineer_envelope is None),
            "api_format": api_format,
            "base_url": child_adapter.base_url,
            "model": child_adapter.model,
            "timeout": child_adapter.timeout,
            "max_attempts": child_adapter.max_attempts,
            "max_output_tokens": child_adapter.output_token_limit,
            "policy_version": str(getattr(session.policy, "version", "1")),
        }
        if engineer_profile is not None:
            payload["prompt_profile"] = engineer_profile.to_dict()
            payload["engineer_prompt_template"] = engineer_prompt_template
        if engineer_envelope is not None and marker_batch_id and session.store is not None:
            payload["engineer_terminal_marker"] = {
                "store_path": str(session.store.path),
                "session_id": session.session_id,
                "batch_id": marker_batch_id,
                "child_id": child_id,
            }
        worker_factory = (
            "harness.tools.web_chat.process_subagent:build_engineer_worker"
            if engineer_profile is not None
            else "harness.tools.web_chat.process_subagent:build_worker"
        )
        spec = ProcessWorkerSpec(
            factory=worker_factory,
            child_id=child_id,
            parent_run_id=parent_run_id,
            generation=uuid4().hex,
            payload=payload,
        )
        worker = ProcessWorkerRuntime(
            spec,
            private_config={"api_key": child_adapter.api_key},
            cancel_event=request.cancel_event,
            child_budget=budget,
            on_rpc=broker,
            on_event=relay_worker_event,
        )
        # The dispatcher replaces this tracking handle with SealedJournal before
        # the worker starts, so the broker always observes the fenced owner.
        if engineer_envelope is None:
            worker.journal = session.store
        else:
            worker.journal = None
        worker_ref["worker"] = worker
        with self._lock:
            self._child_workers[child_id] = worker
        return ChildRuntime(runtime=worker, session_id=child_session_id)

    def _relay_child_event(self, child_id: str, event: Any) -> None:
        kind = str(getattr(event, "kind", "") or "")
        payload = dict(getattr(event, "payload", {}) or {})
        with self._lock:
            record = self.records.setdefault(child_id, {"child_id": child_id})
            engineer = (child_id in self._engineer_envelopes
                        or record.get("engineer_envelope") is True
                        or record.get("role") == "engineer")
            record["events"] = int(record.get("events", 0)) + 1
            if kind == "answer":
                record["status"] = "answered"
                record["summary"] = "" if engineer else str(
                    payload.get("text") or "")[:500]
            elif kind in {"runtime_error", "budget_exceeded", "run_stopped"}:
                record["status"] = kind
            if engineer:
                record["redacted"] = True
                for key in ("text", "error", "tool_calls", "task"):
                    record.pop(key, None)
        if engineer:
            compact = {key: payload[key] for key in
                       ("turn", "status", "budget") if key in payload}
            for key in _ENGINEER_DIAGNOSTIC_FIELDS.get(kind, ()):
                if key not in payload:
                    continue
                value = _engineer_diagnostic_value(key, payload[key])
                if value is not None:
                    compact[key] = value
            if kind == "model_completed" and isinstance(
                    payload.get("metrics"), Mapping):
                metrics = {}
                for key in _ENGINEER_DIAGNOSTIC_METRICS:
                    if key not in payload["metrics"]:
                        continue
                    value = _engineer_diagnostic_value(key, payload["metrics"][key])
                    if value is not None:
                        metrics[key] = value
                if metrics:
                    compact["metrics"] = metrics
            compact["redacted"] = True
        else:
            compact = {key: payload[key] for key in
                       ("turn", "status", "error", "budget", "tool_calls", "text")
                       if key in payload}
            if "text" in compact:
                compact["text"] = str(compact["text"])[:300]
        if engineer and kind in {
                "tool_started", "tool_completed", "tool_error", "tool_denied"}:
            # 工程师上下文不能回流到顾问或 Web。只转发工具生命周期的
            # 可审计元数据，禁止参数、输出、错误正文和文件地址进入父事件。
            safe_tool = {
                "event_kind": kind,
                "child_id": child_id,
                "call_id": str(payload.get("call_id") or "")[:128],
                "name": str(payload.get("name") or "")[:128],
                "status": str(payload.get("status") or "")[:64],
                "child_sequence": int(getattr(event, "sequence", 0) or 0),
                "has_error": bool(payload.get("error")),
            }
            for key in ("ordinal", "duration_seconds", "output_chars"):
                value = payload.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    safe_tool[key] = value
            if "side_effect_unknown" in payload:
                safe_tool["side_effect_unknown"] = bool(
                    payload.get("side_effect_unknown"))
            self.session.hub.publish("subagent_tool_event", **safe_tool)
        self.session.hub.publish("subagent_event", event_kind=kind,
                                 child_id=child_id, payload=compact)


def subagent_tool_result(call: Any, receipt: SubagentReceipt) -> ToolResult:
    return ToolResult(call_id=call.id, name=call.name,
                      output=subagent_receipt_text(receipt))
