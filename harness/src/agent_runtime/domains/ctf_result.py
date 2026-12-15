"""CTF run result, session identity, submission restore and workspace lease.

This module holds the durable result shape and session identity for the core
runtime. All configurable inputs (tool specs, model limits, workspace, service
callbacks) are passed explicitly; the module does not read ``champion_agent``
module globals or import it.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlparse


EXECUTION_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,120}")

FAILED_TASK_REASONS = frozenset({
    "llm_error", "runtime_error", "runtime_journal_error", "runtime_journal_invalid",
    "runtime_state_invalid", "runtime_unavailable", "runtime_journal_unknown",
    "runtime_journal_busy", "budget_state_unknown", "runtime_deadline_unknown",
    "invalid_run_timeout", "model_token_budget_exceeded", "request_budget_exceeded",
    "context_window_exceeded", "deadline_exceeded",
    "runtime_v2_retired", "runtime_v2_checkpoint", "runtime_v1_retired",
})


def core_result(stop_reason: str, started: float,
                run_timeout_seconds: float | None,
                *, monotonic: Callable[[], float] = time.monotonic) -> dict:
    """Empty core result with the schema-3 field set kept unchanged."""
    return {"answers": {}, "solved": [], "tool_calls_made": 0,
            "stop_reason": stop_reason, "fully_solved": False,
            "schema_version": 3, "runtime": "core", "turns": 0, "model_calls": 0,
            "request_attempts": 0, "input_tokens": None, "output_tokens": None,
            "cache_read_tokens": None, "cache_hit_rate": None,
            "usage_complete": False, "run_timeout_seconds": run_timeout_seconds,
            "pending_reconciliation": [],
            "elapsed_seconds": round(monotonic() - started, 3)}


def journal_error_result(exc: Any, state: Any, started: float,
                         run_timeout_seconds: float | None,
                         max_request_attempts: Any, max_model_tokens: Any, *,
                         redact: Callable[[Any], Any], log: Callable[[str], None],
                         state_path: Path,
                         core_result_fn: Callable[..., dict] = core_result) -> dict:
    """Turn a journal assembly error into a recoverable result dict."""
    if exc.pending_reconciliation:
        known = {(item.get("run_id"), item.get("call_id"))
                 for item in state.pending_reconciliation}
        for item in exc.pending_reconciliation:
            pending = dict(item)
            pending["arguments"] = redact(pending.get("arguments") or {})
            pending["error"] = redact(pending.get("error") or "")[:500]
            pending["output"] = redact(pending.get("output") or "")[:1000]
            key = (pending.get("run_id"), pending.get("call_id"))
            if key not in known:
                state.pending_reconciliation.append(pending)
                known.add(key)
    state.stop_reason = exc.stop_reason
    try:
        state.write(Path(state_path))
    except OSError as write_error:
        log(f"[!] could not persist CTF journal recovery state: {write_error}")
        return core_result_fn("runtime_journal_error", started, run_timeout_seconds)
    log(f"[!] CTF runtime journal stopped: {exc}")
    result = core_result_fn(exc.stop_reason, started, run_timeout_seconds)
    if state.budget_max_request_attempts is not None:
        max_request_attempts = state.budget_max_request_attempts
    if state.budget_max_model_tokens is not None:
        max_model_tokens = state.budget_max_model_tokens
    result["max_request_attempts"] = max_request_attempts
    result["max_model_tokens"] = max_model_tokens
    result["accounted_model_tokens"] = state.accounted_model_tokens or None
    result["request_attempts"] = state.request_attempts
    result["pending_reconciliation"] = [
        dict(item) for item in state.pending_reconciliation]
    return result


def endpoint_identity(value: str) -> str:
    """Normalize an endpoint to scheme://authority/path without secrets."""
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    authority = host + (f":{port}" if port is not None else "")
    return f"{parsed.scheme.lower()}://{authority}{parsed.path.rstrip('/')}"


def _broker_or_openai_model(environ: Mapping[str, str]) -> tuple[str, str, str]:
    broker_url = environ.get("CORTEX_AGENT_URL", "").rstrip("/")
    if broker_url:
        provider = "cortex-broker"
        endpoint = broker_url
        model = (environ.get("LLM_MODEL", "") or
                 environ.get("OPENAI_MODEL", "") or "broker-managed")
    else:
        provider = "openai-compatible"
        endpoint = (environ.get("LLM_BASE_URL", "") or
                    environ.get("OPENAI_BASE_URL", "") or
                    "https://api.openai.com/v1").rstrip("/")
        if "://" not in endpoint:
            endpoint = "https://" + endpoint
        if urlparse(endpoint).path in {"", "/"}:
            endpoint += "/v1"
        model = (environ.get("LLM_MODEL", "") or
                 environ.get("OPENAI_MODEL", "") or "default")
    return provider, endpoint, model


def build_session_metadata(
    task: Mapping[str, Any],
    *,
    tool_specs: Mapping[str, Any],
    llm_max_tokens: int,
    llm_retries: int,
    llm_timeout: int,
    context_window_tokens: int | None,
    workspace: Path,
    session_spec_cls: Any,
    task_fingerprint: Callable[[Mapping[str, Any]], str],
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build a secret-free, versioned identity for a resumable CTF core session."""
    if session_spec_cls is None:
        raise RuntimeError("shared session contracts are unavailable")
    env = os.environ if environ is None else environ
    execution_id = env.get("CHAMPION_EXECUTION_ID", "").strip()
    if execution_id and EXECUTION_ID_RE.fullmatch(execution_id) is None:
        raise ValueError("invalid gateway execution ID")
    if env.get("CORTEX_AGENT_TOKEN") and not execution_id:
        raise ValueError("gateway core runtime requires a durable execution ID")
    provider, endpoint, model = _broker_or_openai_model(env)
    model_identity = f"{provider}:{model}"
    model_config = {
        "provider": provider,
        "endpoint": endpoint_identity(endpoint),
        "model": model,
        "reasoning_effort": env.get("LLM_REASONING_EFFORT", ""),
        "max_output_tokens": llm_max_tokens,
        "context_window_tokens": context_window_tokens,
        "timeout_seconds": llm_timeout,
        "retry_limit": llm_retries,
    }
    fingerprint = hashlib.sha256(json.dumps(
        model_config, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False).encode("utf-8")).hexdigest()
    capabilities = tuple(sorted({
        capability for spec in tool_specs.values()
        for capability in spec.capabilities}))
    challenge = task.get("challenge") or {}
    spec = session_spec_cls(
        domain="ctf", workspace=str(Path(workspace).expanduser().resolve()),
        model_config_id=model_identity, model_config_fingerprint=fingerprint,
        policy_version="champion-ctf-policy-v1", capabilities=capabilities,
        config_version="champion-ctf-core-v1", execution_profile="local",
        context_window_tokens=model_config["context_window_tokens"],
    )
    return {
        **spec.to_dict(), "runtime": "core-v1", "schema_version": 3,
        "execution_id": execution_id,
        "challenge_id": str(challenge.get("id") or ""),
        "target_instance": str(task.get("target_instance") or task.get("instance_id") or ""),
        "task_fingerprint": task_fingerprint(task),
        "tool_names": sorted(tool_specs),
    }


def restore_submission_attempts(state: Any, task: Mapping[str, Any],
                                 invocations: Sequence[Mapping[str, Any]]) -> None:
    """Rebuild per-question rejection caps from the durable tool ledger."""
    state.restore(task, invocations)


def workspace_lock_result(stop_reason: str, started: float, runtime_mode: str,
                          *, monotonic: Callable[[], float] = time.monotonic) -> dict:
    result = core_result(stop_reason, started, None, monotonic=monotonic)
    result["runtime"] = runtime_mode if runtime_mode == "core" else "core"
    return result


def acquire_workspace_lease(
    work_dir: Path,
    started: float,
    *,
    lease_cls: Any,
    log: Callable[[str], None],
    runtime_mode: str,
) -> tuple[Any, dict | None]:
    """Acquire the workspace lease; return ``(lease, failure_result)``."""
    if lease_cls is None:
        return None, None
    try:
        lease = lease_cls.acquire(Path(work_dir) / "runtime.sqlite3")
    except OSError as exc:
        log(f"[!] could not acquire CTF workspace lease: {exc}")
        return None, workspace_lock_result(
            "runtime_journal_error", started, runtime_mode)
    if lease is None:
        return None, workspace_lock_result(
            "runtime_journal_busy", started, runtime_mode)
    return lease, None


def task_status(stop_reason: str) -> str:
    if stop_reason == "done":
        return "completed"
    if stop_reason == "cancelled":
        return "cancelled"
    if stop_reason == "waiting_approval":
        return "waiting_approval"
    if stop_reason == "needs_reconciliation":
        return "needs_reconciliation"
    if stop_reason in FAILED_TASK_REASONS:
        return "failed"
    # max_turns and other non-terminal stops keep the task alive for resume.
    return "running"
