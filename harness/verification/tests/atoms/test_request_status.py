"""Request status atoms: projections keep authority and identity honest."""
from __future__ import annotations

import pytest

from oi_core.contracts import ProtocolError
from oi_core.request_status import (
    from_gateway_job,
    from_research_run,
    from_session_input,
)


def test_session_input_prefers_run_status():
    status = from_session_input({
        "request_id": "r1", "session_id": "s1",
        "status": "queued", "run_status": "completed", "run_id": "run1",
    })
    assert status.authority == "runtime"
    assert status.owner_id == "s1"
    assert status.phase == "completed"
    assert status.run_id == "run1"


def test_session_input_falls_back_to_status():
    status = from_session_input({
        "request_id": "r1", "session_id": "s1", "status": "queued",
        "run_status": "",
    })
    assert status.phase == "queued"
    assert status.run_id == ""


def test_session_input_rejects_non_mapping():
    with pytest.raises(ProtocolError):
        from_session_input("nope")


def test_session_input_rejects_missing_request_id():
    with pytest.raises(ProtocolError):
        from_session_input({"session_id": "s1", "status": "queued"})


def test_gateway_job_accepts_bound_request():
    status = from_gateway_job("r1", {
        "id": "job1", "state": "running",
        "request_fingerprints": {"r1": "abc"},
    })
    assert status.authority == "gateway"
    assert status.owner_id == "job1"
    assert status.run_id == ""


def test_gateway_job_rejects_unbound_request():
    with pytest.raises(ProtocolError):
        from_gateway_job("r1", {"id": "job1", "request_fingerprints": {"r2": "abc"}})


def test_gateway_job_rejects_malformed_fingerprints():
    """A present-but-unreadable fingerprint field must not silently pass."""
    with pytest.raises(ProtocolError):
        from_gateway_job("r1", {"id": "job1", "request_fingerprints": ["r1"]})


def test_gateway_job_allows_legacy_record_without_fingerprints():
    status = from_gateway_job("r1", {"id": "job1", "state": "running"})
    assert status.owner_id == "job1"


def test_gateway_job_rejects_non_mapping():
    with pytest.raises(ProtocolError):
        from_gateway_job("r1", None)


def test_research_run_accepts_matching_request():
    status = from_research_run("r1", {
        "id": "run1", "request_id": "r1", "status": "done",
        "runtime_run_id": "core-run",
    })
    assert status.authority == "research"
    assert status.owner_id == "run1"
    assert status.run_id == "core-run"


def test_research_run_rejects_mismatched_request():
    with pytest.raises(ProtocolError):
        from_research_run("r1", {"id": "run1", "request_id": "r2"})


def test_research_run_ignores_non_string_runtime_id():
    status = from_research_run("r1", {
        "id": "run1", "request_id": "r1", "status": "done", "runtime_run_id": 42,
    })
    assert status.run_id == ""


def test_domain_outcome_is_projected():
    status = from_session_input({
        "request_id": "r1", "session_id": "s1", "status": "done",
        "domain_outcome": {"contract_version": 1, "domain": "ctf", "task_id": "t1",
                           "status": "not_evaluated", "authority": "automated_check",
                           "evidence_refs": [], "reason": ""},
    })
    assert status.domain_outcome is not None
    assert status.domain_outcome.task_id == "t1"
