"""Synchronized three-track version constants for oi-sdk, harness, and schemas."""
from __future__ import annotations

from typing import Any

SDK_VERSION = "0.2.0"
HARNESS_VERSION = "1.0.0-rc2"

SCHEMA_VERSIONS: dict[str, int | str] = {
    "manifest": 1,
    "runtime_store": 10,
    "checkpoint": 1,
    "subtask_contract": 1,
    "worker_task_file": 1,
    "budget_accounting": 1,
    "domain_outcome": 1,
    "session_spec": 1,
    "run_request": 1,
    "request_status": 1,
    "kb_index": 1,
    "trace_event": 1,
    "approval_receipt": 1,
}


def version_info() -> dict[str, Any]:
    """Return synchronized SDK, harness, and schema version metadata."""
    return {
        "sdk_version": SDK_VERSION,
        "harness_version": HARNESS_VERSION,
        "schema_versions": dict(SCHEMA_VERSIONS),
    }


__all__ = [
    "HARNESS_VERSION",
    "SCHEMA_VERSIONS",
    "SDK_VERSION",
    "version_info",
]
