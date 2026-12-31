"""Spawn-safe factory for Web Chat child runtimes."""
from __future__ import annotations

import json
from typing import Any, Mapping

from oi_core.model_capabilities import ModelCapabilities
from oi_core.contracts import PromptProfile, ToolCall, ToolResult
from oi_core.engineer_envelope import (
    EngineerTaskEnvelope, tool_evidence_refs,
)
from oi_core.storage import SQLiteRuntimeStore
from oi_core.tasks.process_worker import WorkerProduct
from oi_core.tasks.protocol import outcome_for_run_status
from oi_core.tasks.process_worker_api import from_wire, tool_specs_from_wire
from ..subagent_process_runtime import build_agent_runtime
from .goal_bridge import _safe_blocked_response_classification
from .model import OpenAIChatAdapter
from .prompt_profiles import sha256_utf8


class _EngineerEvidenceExecutor:
    """Keep deterministic evidence refs in child memory for one marker."""

    def __init__(self, inner: Any, envelope: EngineerTaskEnvelope,
                 workspace: str) -> None:
        self._inner = inner
        self._envelope = envelope
        self._workspace = workspace
        self.evidence_refs: set[str] = set()

    def bind_runtime(self, runtime: Any) -> None:
        binder = getattr(self._inner, "bind_runtime", None)
        if callable(binder):
            binder(runtime)

    def preflight(self, call: ToolCall) -> ToolCall:
        return self._inner.preflight(call)

    def execute(self, call: ToolCall) -> ToolResult:
        return self.execute_with_cancel(call, None)

    def execute_with_cancel(self, call: ToolCall, cancel: Any) -> ToolResult:
        result = self._inner.execute_with_cancel(call, cancel)
        try:
            refs = tool_evidence_refs(
                self._envelope, call, result, self._workspace)
        except Exception:
            refs = ()
        self.evidence_refs.update(refs)
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _EngineerTerminalMarkerRuntime:
    """Write a child-owned marker immediately after runtime.run() returns."""

    def __init__(self, runtime: Any, executor: _EngineerEvidenceExecutor,
                 marker: Mapping[str, Any], envelope: EngineerTaskEnvelope,
                 workspace: str) -> None:
        self._runtime = runtime
        self._executor = executor
        self._marker = dict(marker)
        self._envelope = envelope
        self._workspace = workspace

    def run(self) -> Any:
        result = self._runtime.run()
        self._write_marker(result)
        return result

    def _write_marker(self, result: Any) -> None:
        raw_status = getattr(result, "status", "failed")
        raw_status = getattr(raw_status, "value", raw_status)
        try:
            status = outcome_for_run_status(str(raw_status))
        except Exception:
            status = "failed"
        needs_reconciliation = status == "needs_reconciliation"
        classification = ""
        if str(raw_status) == "blocked":
            blocked = _safe_blocked_response_classification(
                getattr(result, "error_kind", ""))
            if blocked is not None:
                classification = blocked[0]
                status = "failed"
                needs_reconciliation = False
        if (not classification
                and status not in {
                    "completed", "failed", "cancelled", "timed_out", "killed",
                }):
            status = "failed"
            needs_reconciliation = True
        refs = set(self._executor.evidence_refs)
        allowed_refs = set(self._envelope.required_evidence)
        for rubric in self._envelope.acceptance_rubric:
            allowed_refs.update(rubric.required_evidence)
        persisted_refs = sorted(ref for ref in refs if ref in allowed_refs)
        if status == "completed":
            required = set(self._envelope.required_evidence)
            required.update(
                evidence
                for rubric in self._envelope.acceptance_rubric
                for evidence in rubric.required_evidence
            )
            if not refs or not required.issubset(refs):
                needs_reconciliation = True
        reason_code = classification or (
            "evidence_incomplete" if needs_reconciliation else "")
        database = self._marker.get("store_path")
        if not isinstance(database, str) or not database.strip():
            return
        try:
            store = SQLiteRuntimeStore(database)
        except Exception:
            return
        try:
            store.record_engineer_terminal_marker(
                session_id=str(self._marker.get("session_id") or ""),
                batch_id=str(self._marker.get("batch_id") or ""),
                child_id=str(self._marker.get("child_id") or ""),
                task_id=self._envelope.task_id,
                generation=self._envelope.generation,
                envelope_hash=self._envelope.envelope_hash,
                status=status,
                run_id=str(getattr(result, "run_id", "") or ""),
                evidence_refs=persisted_refs,
                needs_reconciliation=needs_reconciliation,
                reason_code=reason_code,
            )
        except Exception:
            # The parent receipt path remains authoritative if marker IO fails.
            return
        finally:
            store.close()


def _engineer_envelope_from_task(task: Any) -> EngineerTaskEnvelope | None:
    try:
        payload = json.loads(str(task or ""))
        if type(payload) is not dict or set(payload) != {"engineer_envelope"}:
            return None
        return EngineerTaskEnvelope.from_dict(payload["engineer_envelope"])
    except Exception:
        return None


def _validate_engineer_prompt_payload(payload: Mapping[str, Any],
                                      adapter: Any,
                                      *, required: bool = False) -> EngineerTaskEnvelope | None:
    """Re-verify the parent-resolved engineer prompt inside the child process.

    The child never resolves a profile itself.  It accepts only the serialized
    envelope, the parent-resolved template, and the exact system prompt whose
    hash and model identity agree with that envelope.
    """
    envelope = _engineer_envelope_from_task(payload.get("task"))
    has_template = "engineer_prompt_template" in payload
    has_profile = "prompt_profile" in payload
    if not has_template and not has_profile:
        if required or (envelope is not None and envelope.prompt_profile is not None):
            raise ValueError("engineer prompt payload is missing profile and template")
        return None
    if not has_template or not has_profile:
        raise ValueError("engineer prompt payload must include profile and template")
    if envelope is None or envelope.prompt_profile is None:
        raise ValueError("engineer prompt payload envelope is invalid")
    raw_profile = payload.get("prompt_profile")
    if not isinstance(raw_profile, Mapping):
        raise ValueError("engineer prompt_profile must be an object")
    try:
        profile = PromptProfile.from_dict(raw_profile)
    except Exception as exc:
        raise ValueError("engineer prompt_profile is invalid") from exc
    expected = envelope.prompt_profile.to_dict()
    if dict(raw_profile) != expected or profile != envelope.prompt_profile:
        raise ValueError("engineer prompt_profile does not match envelope")
    if "goal_engineer" not in profile.task_types:
        raise ValueError("engineer prompt_profile task_types must include goal_engineer")
    if str(getattr(adapter, "model", "")) != profile.model_id:
        raise ValueError("engineer prompt_profile model does not match child adapter")
    template = payload.get("engineer_prompt_template")
    if not isinstance(template, str) or not template.strip():
        raise ValueError("engineer_prompt_template must be non-empty text")
    if sha256_utf8(template) != profile.template_sha256:
        raise ValueError("engineer_prompt_template hash does not match profile")
    from .subagents import SUBAGENT_INSTRUCTION
    expected_system_prompt = f"{template}\n{SUBAGENT_INSTRUCTION}"
    if payload.get("system_prompt") != expected_system_prompt:
        raise ValueError("engineer system_prompt does not match resolved template")
    return envelope


def _build_worker(payload: Mapping[str, Any], private_config: Any,
                  channel: Any, cancel_event: Any,
                  *, require_engineer_prompt: bool = False) -> Any:
    """Rebuild a Web child from JSON settings and parent-owned RPC proxies."""
    if not isinstance(payload, Mapping):
        raise TypeError("web worker payload must be an object")
    if not isinstance(private_config, Mapping):
        raise TypeError("web worker private config must be an object")
    model = str(payload.get("model") or "")
    base_url = str(payload.get("base_url") or "")
    if not all((model, base_url)):
        raise ValueError("web worker launch payload is missing provider settings")
    tool_specs = tool_specs_from_wire(payload.get("tool_specs"))
    api_format = str(payload.get("api_format") or "openai")
    adapter_class = OpenAIChatAdapter
    if api_format == "anthropic":
        from .anthropic_adapter import AnthropicMessagesAdapter
        adapter_class = AnthropicMessagesAdapter
    elif api_format != "openai":
        raise ValueError(f"unsupported Web provider format: {api_format}")
    adapter = adapter_class(
        base_url=base_url,
        model=model,
        api_key=str(private_config.get("api_key") or ""),
        timeout=float(payload.get("timeout") or 180.0),
        max_attempts=int(payload.get("max_attempts") or 1),
        max_output_tokens=int(payload.get("max_output_tokens") or 4096),
        stream=False,
        reasoning_effort=(str(payload["reasoning_effort"])
                          if payload.get("reasoning_effort") else None),
        tool_specs=tool_specs,
    )
    capabilities = from_wire(payload.get("model_capabilities"))
    if capabilities is not None:
        if not isinstance(capabilities, ModelCapabilities):
            raise TypeError("web worker model capabilities are malformed")
        apply_capabilities = getattr(adapter, "apply_capabilities", None)
        if not callable(apply_capabilities):
            raise TypeError("web child adapter cannot apply model capabilities")
        apply_capabilities(capabilities)
    _validate_engineer_prompt_payload(
        payload, adapter, required=require_engineer_prompt)
    product = build_agent_runtime(payload, channel, cancel_event, adapter)
    marker = payload.get("engineer_terminal_marker")
    if not isinstance(marker, Mapping):
        return product
    # The launch descriptor carries the serialized EngineerTaskEnvelope in
    # ``task``.  Keep this lookup inside the child factory so the marker path
    # never depends on a parent-only local variable.
    envelope = _engineer_envelope_from_task(payload.get("task"))
    if envelope is None:
        raise ValueError("engineer terminal marker envelope is invalid")
    workspace = str(payload.get("workspace") or "")
    runtime = product.runtime
    executor = _EngineerEvidenceExecutor(runtime.tools, envelope, workspace)
    runtime.tools = executor
    runtime.deps = runtime.deps.replace(tools=executor)
    executor.bind_runtime(runtime)
    return WorkerProduct(
        _EngineerTerminalMarkerRuntime(runtime, executor, marker, envelope, workspace),
        cleanup=product.cleanup,
    )


def build_worker(payload: Mapping[str, Any], private_config: Any,
                 channel: Any, cancel_event: Any) -> Any:
    """Build an ordinary Web child, preserving legacy payload compatibility."""
    return _build_worker(payload, private_config, channel, cancel_event)


def build_engineer_worker(payload: Mapping[str, Any], private_config: Any,
                          channel: Any, cancel_event: Any) -> Any:
    """Build a profile-bound engineer child and fail closed on missing binding."""
    return _build_worker(payload, private_config, channel, cancel_event,
                         require_engineer_prompt=True)
