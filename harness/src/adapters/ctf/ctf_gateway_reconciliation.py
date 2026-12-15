"""Trusted host-side reconciliation for CTF submissions made by solver containers."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable, Mapping

from oi_core.contracts import DomainOutcome, ProtocolError
from adapters.ctf.ctf_reconciliation import (
    CTFReconciliationError, CTFReconciliationService, read_submission_history,
)
from adapters.ctf.platform_receipts import record_submission, required_questions


def gateway_domain_outcome(job_id: str, challenge_meta: Mapping[str, Any],
                           result: Mapping[str, Any] | None,
                           harvest_summary: Mapping[str, Any]) -> DomainOutcome:
    """Build a CTF result from the host receipt, never from solver claims alone."""
    if (not isinstance(job_id, str) or not job_id.strip() or
            any(char.isspace() for char in job_id) or len(job_id) > 120):
        raise CTFReconciliationError("gateway job identity is invalid")
    if not isinstance(harvest_summary, Mapping) or type(harvest_summary.get("solved")) is not bool:
        raise CTFReconciliationError("CTF harvest summary is invalid")

    evidence_refs = [f"gateway-job:{job_id}"]
    receipt_hash = ""
    if result is not None:
        if not isinstance(result, Mapping):
            raise CTFReconciliationError("CTF host result is invalid")
        try:
            encoded = json.dumps(dict(result), sort_keys=True, separators=(",", ":"),
                                 ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise CTFReconciliationError("CTF host result cannot be fingerprinted") from exc
        receipt_hash = hashlib.sha256(encoded).hexdigest()
        evidence_refs.append(f"host-result-sha256:{receipt_hash}")

    if harvest_summary["solved"]:
        try:
            required = required_questions(dict(challenge_meta))
        except (TypeError, ValueError) as exc:
            raise CTFReconciliationError("CTF accepted result has no valid question scope") from exc
        solved = result.get("solved") if isinstance(result, Mapping) else None
        verification = (result.get("platform_verification")
                        if isinstance(result, Mapping) else None)
        if (not receipt_hash or result.get("verification_source") != "launcher_platform" or
                result.get("fully_solved") is not True or
                not isinstance(solved, list) or
                any(not isinstance(item, str) for item in solved) or
                not required.issubset(set(solved)) or not isinstance(verification, Mapping)):
            raise CTFReconciliationError("CTF solved status is not bound to host receipts")
        for question_id in required:
            receipt = verification.get(question_id)
            if not isinstance(receipt, Mapping) or receipt.get("correct") is not True:
                raise CTFReconciliationError("CTF required question lacks a correct host receipt")
        evidence_refs.extend(f"ctfy-question-receipt:{question_id}"
                             for question_id in sorted(required))
        status, authority = "accepted", "host_receipt"
    else:
        status, authority = "not_evaluated", "domain_controller"

    try:
        return DomainOutcome(
            domain="ctf", task_id=job_id, status=status, authority=authority,
            evidence_refs=tuple(evidence_refs),
        )
    except ProtocolError as exc:
        raise CTFReconciliationError("CTF domain outcome violates the shared contract") from exc


def reconcile_gateway_submissions(
        work_dir: str | Path, verified_path: str | Path, challenge_id: str,
        required_questions: set[str], fetch: Callable[..., Mapping[str, Any]],
) -> dict[str, Any]:
    """Resolve matching pending submit calls and persist host receipts before journal commit."""
    work = Path(work_dir).expanduser().resolve()
    verified = Path(verified_path).expanduser().resolve()
    if not (work / "runtime.sqlite3").is_file() and not (work / "runtime_state.json").is_file():
        return {"state": "not_applicable", "reconciled": [], "pending": []}
    task_path = work / "task.json"
    if task_path.is_symlink() or not task_path.is_file():
        raise CTFReconciliationError("CTF task manifest is missing or unsafe")
    try:
        task = json.loads(task_path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError) as exc:
        raise CTFReconciliationError("CTF task manifest is unreadable") from exc
    task_challenge = task.get("challenge") if isinstance(task, dict) else None
    if not isinstance(task_challenge, dict) or task_challenge.get("id") != challenge_id:
        raise CTFReconciliationError("CTF task and gateway challenge do not match")

    service = CTFReconciliationService(work)
    pending = service.list_pending()
    submission_calls = [item for item in pending if item.get("tool_name") == "submit_flag"]
    if not submission_calls:
        return {"state": "pending" if pending else "clear",
                "reconciled": [], "pending": pending}

    records = read_submission_history(fetch, challenge_id)
    reconciled: list[dict[str, Any]] = []
    unresolved: list[dict[str, str]] = []
    for operation in submission_calls:
        def persist_receipt(receipt: Mapping[str, Any], record: Mapping[str, Any]) -> None:
            answer = next((record.get(key) for key in ("claimed_flag", "answer", "flag")
                           if isinstance(record.get(key), str)), "").strip()
            if not answer:
                raise CTFReconciliationError("matched platform record has no answer value")
            record_submission(
                verified, str(receipt["question_id"]), answer,
                {"correct": receipt["correct"],
                 "status": "correct" if receipt["correct"] else "incorrect"},
                required_questions,
            )

        try:
            result = service.reconcile_platform_submission(
                operation["run_id"], operation["call_id"], records,
                before_commit=persist_receipt,
            )
            platform_receipt = result["platform_receipt"]
            reconciled.append({
                "run_id": operation["run_id"], "call_id": operation["call_id"],
                "record_id": platform_receipt["record_id"],
                "correct": platform_receipt["correct"],
            })
        except CTFReconciliationError as exc:
            unresolved.append({"call_id": operation["call_id"], "reason": str(exc)[:160]})

    remaining = service.list_pending()
    return {
        "state": "clear" if not remaining else "pending",
        "reconciled": reconciled, "unresolved": unresolved, "pending": remaining,
    }
