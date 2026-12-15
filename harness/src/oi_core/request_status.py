"""Read-only projections of request identity already stored by each authority."""
from __future__ import annotations

from typing import Any, Mapping

from .contracts import DomainOutcome, ProtocolError, RequestStatus


def from_session_input(record: Mapping[str, Any]) -> RequestStatus:
    """Project one runtime session input. A linked run keeps its own status name."""
    if not isinstance(record, Mapping):
        raise ProtocolError("session input record must be an object")
    run_status = record.get("run_status")
    phase = run_status if isinstance(run_status, str) and run_status else record.get("status")
    run_id = record.get("run_id") or ""
    return RequestStatus(
        request_id=record.get("request_id"),
        authority="runtime",
        owner_id=record.get("session_id"),
        phase=phase,
        run_id=run_id if isinstance(run_id, str) else "",
        domain_outcome=_outcome(record.get("domain_outcome")),
    )


def from_gateway_job(request_id: str, job: Mapping[str, Any]) -> RequestStatus:
    """Project one host job. The job id stays the owner; there is no runtime run id.

    Binding rule: when the job carries request fingerprints they must be a
    mapping and must contain this request id. A job without the field is
    treated as a legacy record and is not blocked; a malformed field is a
    protocol error rather than a silent pass, because we cannot prove binding.
    """
    if not isinstance(job, Mapping):
        raise ProtocolError("gateway job must be an object")
    fingerprints = job.get("request_fingerprints")
    if fingerprints is not None and not isinstance(fingerprints, Mapping):
        raise ProtocolError("gateway job request fingerprints must be an object")
    if isinstance(fingerprints, Mapping) and request_id not in fingerprints:
        raise ProtocolError("gateway job is not bound to this request id")
    return RequestStatus(
        request_id=request_id,
        authority="gateway",
        owner_id=job.get("id"),
        phase=job.get("state"),
        run_id="",
        domain_outcome=_outcome(job.get("domain_outcome")),
    )


def from_research_run(request_id: str, run: Mapping[str, Any]) -> RequestStatus:
    """Project one research run. The research run id is the owner, not a runtime run."""
    if not isinstance(run, Mapping):
        raise ProtocolError("research run must be an object")
    if run.get("request_id") != request_id:
        raise ProtocolError("research run is not bound to this request id")
    runtime_run_id = run.get("runtime_run_id") or ""
    return RequestStatus(
        request_id=request_id,
        authority="research",
        owner_id=run.get("id"),
        phase=run.get("status"),
        run_id=runtime_run_id if isinstance(runtime_run_id, str) else "",
        domain_outcome=_outcome(run.get("domain_outcome")),
    )


def _outcome(value: Any) -> DomainOutcome | None:
    if value is None:
        return None
    return DomainOutcome.from_dict(value)
