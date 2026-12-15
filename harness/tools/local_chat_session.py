"""Build secret-free configuration snapshots for local chat sessions."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from agent_runtime.contracts import RunRequest, SessionSpec


def local_chat_session_spec(workspace: Path, policy,
                            context_window_tokens: int | None = None,
                            *, domain: str = "ctf") -> SessionSpec:
    """Capture model settings by digest; never put endpoints or credentials in session metadata."""
    if domain not in {"ctf", "programming"}:
        raise ValueError("local chat domain must be ctf or programming")
    model = os.environ.get("LLM_MODEL") or os.environ.get("OPENAI_MODEL") or "default"
    config = {
        "model": model,
        "base_url": os.environ.get("LLM_BASE_URL") or os.environ.get("OPENAI_BASE_URL", ""),
        "timeout": os.environ.get("LLM_TIMEOUT", "240"),
        "retries": os.environ.get("LLM_RETRIES", "3"),
        "max_tokens": os.environ.get("LLM_MAX_TOKENS", "65536"),
        "reasoning_effort": os.environ.get("LLM_REASONING_EFFORT", ""),
        "context_window_tokens": context_window_tokens,
    }
    fingerprint = hashlib.sha256(json.dumps(
        config, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")).hexdigest()
    return SessionSpec(
        domain=domain, workspace=str(workspace), model_config_id=model,
        model_config_fingerprint=fingerprint, policy_version=policy.version,
        capabilities=tuple(sorted(policy.capabilities)), config_version="core-v1",
        execution_profile="local",
        context_window_tokens=context_window_tokens,
    )


def local_chat_run_request(session_id: str, request_id: str, input_text: str,
                           operation: str, *, max_turns: int,
                           max_request_attempts: int | None,
                           max_model_tokens: int | None,
                           timeout_seconds: float | None) -> RunRequest:
    return RunRequest(
        request_id=request_id, session_id=session_id, operation=operation,
        input_text=input_text, max_turns=max_turns,
        max_request_attempts=max_request_attempts,
        max_model_tokens=max_model_tokens, timeout_seconds=timeout_seconds,
    )
