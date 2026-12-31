"""Durable, secret-free metadata ledger for Web Goal engineer batches.

The ledger records batch identity, child launch metadata, BinaryGrade and the
OI-issued terminal receipt fingerprint.  It does not record prompts, tool
output, credentials, or a replay plan for child processes.
"""
from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from typing import Any

from ..engineer_envelope import BinaryGrade, EngineerReceipt
from ..storage_common import RuntimeStoreError, encode_json


ENGINEER_BATCH_STATUSES = frozenset({
    "starting", "running", "completed", "failed", "recovery_required",
})
ENGINEER_BATCH_TERMINAL_STATUSES = frozenset({"completed", "failed"})
ENGINEER_BATCH_STATUS_TRANSITIONS = {
    "starting": frozenset({"running", "failed", "recovery_required"}),
    "running": frozenset({"completed", "failed", "recovery_required"}),
    "recovery_required": frozenset({"recovery_required", "completed", "failed"}),
    "completed": frozenset(),
    "failed": frozenset(),
}
ENGINEER_CHILD_STATUSES = frozenset({
    "running", "completed", "failed", "cancelled", "timed_out", "killed",
    "needs_reconciliation",
})
ENGINEER_TERMINAL_MARKER_STATUSES = frozenset({
    "completed", "failed", "cancelled", "timed_out", "killed",
})
_ENGINEER_CHILD_RECOVERY_STATUSES = frozenset({
    "needs_reconciliation", "timed_out", "killed",
})
_SAFE_OUTCOME_KEYS = frozenset({
    "status", "code", "error_code", "classification", "route_action",
    "reason_code", "result_code", "kind", "retryable",
    "parent_projection", "classifications",
})
_SAFE_PARENT_PROJECTION_STATES = frozenset({
    "pending", "applied", "rejected", "superseded",
})
_SAFE_CHILD_KEYS = frozenset({
    "child_id", "task_id", "generation", "envelope_hash", "prompt_profile_id",
    "prompt_profile_version", "prompt_profile_model_id",
    "prompt_profile_template_sha256", "status", "grade", "receipt_hash",
    "receipt_authority",
})
_REQUIRED_CHILD_KEYS = frozenset({
    "child_id", "task_id", "envelope_hash", "prompt_profile_id", "status",
})
_OPTIONAL_PROMPT_PROFILE_FINGERPRINT_KEYS = frozenset({
    "prompt_profile_version", "prompt_profile_model_id",
    "prompt_profile_template_sha256",
})
_RUNTIME_CONFIG_KEYS = (
    "max_turns", "max_request_attempts", "max_model_tokens",
)
_RUNTIME_CONFIG_KEY_SET = frozenset((*_RUNTIME_CONFIG_KEYS, "per_engineer_limits"))


def _safe_grade_projection(value: Any, *, task_id: str | None = None,
                           envelope_hash: str | None = None,
                           goal_id: str | None = None,
                           evidence_allowlist: Any = None,
                           rubric_hash: str | None = None,
                           expected_generation: int | None = None,
                           trusted_persisted: bool = False) -> dict[str, Any]:
    """Parse and bind one BinaryGrade without retaining any raw child data."""
    try:
        grade = BinaryGrade.from_dict(value)
    except Exception as exc:
        raise RuntimeStoreError("engineer child grade is invalid") from exc
    if task_id is not None and grade.task_id != task_id:
        raise RuntimeStoreError("engineer child grade task_id binding mismatch")
    if envelope_hash is not None and grade.envelope_hash != envelope_hash:
        raise RuntimeStoreError("engineer child grade envelope_hash binding mismatch")
    if goal_id is not None and grade.goal_id != goal_id:
        raise RuntimeStoreError("engineer child grade goal_id binding mismatch")
    if expected_generation is not None:
        if (type(expected_generation) is not int
                or expected_generation < 0):
            raise RuntimeStoreError(
                "engineer child expected generation is invalid")
        if grade.generation != expected_generation:
            raise RuntimeStoreError(
                "engineer child grade generation binding mismatch")
    if grade.authority not in {"advisor", "automated_check"}:
        raise RuntimeStoreError("engineer child grade authority is not supported")
    if rubric_hash is not None:
        expected_rubric_hash = _required_text(
            "engineer child rubric_hash", rubric_hash, limit=64)
        if (len(expected_rubric_hash) != 64
                or any(char not in "0123456789abcdef"
                       for char in expected_rubric_hash)):
            raise RuntimeStoreError(
                "engineer child rubric_hash must be a lowercase SHA-256 digest")
        if grade.rubric_hash != expected_rubric_hash:
            raise RuntimeStoreError("engineer child grade rubric_hash mismatch")
    grade_refs = list(grade.evidence_refs)
    for score in grade.item_scores:
        grade_refs.extend(score.evidence_refs)
    safe_grade_refs = [
        _required_text("engineer child evidence_ref", reference, limit=256)
        for reference in grade_refs
    ]
    if not trusted_persisted:
        allowed = _safe_evidence_allowlist(evidence_allowlist)
        if safe_grade_refs and allowed is None:
            raise RuntimeStoreError(
                "engineer child grade evidence allowlist is required")
        for safe_reference in safe_grade_refs:
            if allowed is None or safe_reference not in allowed:
                raise RuntimeStoreError(
                    "engineer child grade evidence_ref is not allowed")
    return grade.to_dict()


def _required_text(name: str, value: Any, *, limit: int = 256) -> str:
    if (not isinstance(value, str) or not value or value != value.strip()
            or len(value) > limit or any(char.isspace() for char in value)):
        raise RuntimeStoreError(
            f"{name} must be non-empty whitespace-free text up to {limit} characters")
    return value


def _safe_runtime_config(value: Any) -> dict[str, Any]:
    """Normalize secret-free batch and per-engineer budget configuration."""
    if value is None:
        value = {}
    elif not isinstance(value, Mapping):
        raise RuntimeStoreError("engineer batch runtime_config must be an object")
    if any(key not in _RUNTIME_CONFIG_KEY_SET for key in value):
        raise RuntimeStoreError(
            "engineer batch runtime_config contains unsupported keys")
    result: dict[str, Any] = {}
    for key in _RUNTIME_CONFIG_KEYS:
        item = value.get(key)
        if item is not None and (type(item) is not int or item < 0):
            raise RuntimeStoreError(
                f"engineer batch runtime_config {key} must be a non-negative "
                "integer or null")
        result[key] = item
    if "per_engineer_limits" in value:
        raw_limits = value.get("per_engineer_limits")
        if not isinstance(raw_limits, Mapping):
            raise RuntimeStoreError(
                "engineer batch per_engineer_limits must be an object")
        fields = frozenset(_RUNTIME_CONFIG_KEYS)
        normalized: dict[str, dict[str, int | None]] = {}
        for raw_task_id, raw_budget in raw_limits.items():
            task_id = _required_text(
                "engineer batch per-engineer task_id", raw_task_id)
            if not isinstance(raw_budget, Mapping):
                raise RuntimeStoreError(
                    "engineer batch per-engineer budget must be an object")
            if any(field not in fields for field in raw_budget):
                raise RuntimeStoreError(
                    "engineer batch per-engineer budget contains unsupported keys")
            budget: dict[str, int | None] = {}
            for field in _RUNTIME_CONFIG_KEYS:
                item = raw_budget.get(field)
                if item is not None and (type(item) is not int or item < 0):
                    raise RuntimeStoreError(
                        f"engineer batch per-engineer budget {field} must be a "
                        "non-negative integer or null")
                budget[field] = item
            normalized[task_id] = budget
        result["per_engineer_limits"] = dict(
            sorted(normalized.items(), key=lambda item: item[0]))
    return result


def _safe_evidence_allowlist(value: Any) -> frozenset[str] | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise RuntimeStoreError("engineer child evidence allowlist must be a collection")
    result = frozenset(
        _required_text("engineer child allowed evidence_ref", item, limit=256)
        for item in value
    )
    if len(result) != len(value):
        raise RuntimeStoreError("engineer child evidence allowlist must not repeat")
    return result


def _safe_marker_evidence_refs(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise RuntimeStoreError(
            "engineer terminal marker evidence_refs must be a collection")
    refs = [
        _required_text("engineer terminal marker evidence_ref", item, limit=256)
        for item in value
    ]
    if len(set(refs)) != len(refs):
        raise RuntimeStoreError(
            "engineer terminal marker evidence_refs must not repeat")
    return sorted(refs)


def _safe_digest(name: str, value: Any) -> str:
    text = _required_text(name, value, limit=64)
    if len(text) != 64 or any(char not in "0123456789abcdef" for char in text):
        raise RuntimeStoreError(
            f"{name} must be a 64-character lowercase SHA-256 digest")
    return text


def _safe_expected_generation(
        expected_generations: Mapping[str, Any] | None,
        child_id: str,
        ) -> int | None:
    if expected_generations is None:
        return None
    if not isinstance(expected_generations, Mapping):
        raise RuntimeStoreError(
            "engineer child expected generations must be an object")
    if child_id not in expected_generations:
        raise RuntimeStoreError(
            "engineer child expected generation is missing")
    value = expected_generations[child_id]
    if type(value) is not int or value < 0:
        raise RuntimeStoreError(
            "engineer child expected generation is invalid")
    return value


def _require_grade_bindings(
        child_id: str,
        evidence_allowlists: Mapping[str, Any] | None,
        rubric_hashes: Mapping[str, Any] | None,
        expected_generations: Mapping[str, Any] | None,
        ) -> None:
    if evidence_allowlists is None:
        raise RuntimeStoreError(
            "engineer child grade evidence allowlists are required")
    if child_id not in evidence_allowlists:
        raise RuntimeStoreError(
            "engineer child grade evidence allowlist is missing")
    if rubric_hashes is None:
        raise RuntimeStoreError(
            "engineer child grade rubric hashes are required")
    if child_id not in rubric_hashes:
        raise RuntimeStoreError(
            "engineer child grade rubric hash is missing")
    if expected_generations is None:
        raise RuntimeStoreError(
            "engineer child grade expected generations are required")
    if child_id not in expected_generations:
        raise RuntimeStoreError(
            "engineer child grade expected generation is missing")


def _required_child_text(key: str, value: Any) -> str:
    limit = 64 if key in {
        "prompt_profile_template_sha256", "receipt_hash",
    } else 256
    text = _required_text(f"engineer child {key}", value, limit=limit)
    if (key in {"prompt_profile_template_sha256", "receipt_hash"}
            and (len(text) != 64
                 or any(char not in "0123456789abcdef" for char in text))):
        raise RuntimeStoreError(
            f"engineer child {key} must be a "
            "64-character lowercase SHA-256 digest")
    return text


def _safe_task_ids(task_ids: Any) -> list[str]:
    if not isinstance(task_ids, (list, tuple)) or not task_ids:
        raise RuntimeStoreError("engineer batch task_ids must be a non-empty list")
    if len(task_ids) > 128:
        raise RuntimeStoreError("engineer batch task_ids exceed the limit")
    result = [_required_text("engineer batch task_id", item) for item in task_ids]
    if len(set(result)) != len(result):
        raise RuntimeStoreError("engineer batch task_ids must not repeat")
    return result


def _safe_children(children: Any, *, allow_none: bool = True,
                   expected_goal_id: str | None = None,
                   evidence_allowlists: Mapping[str, Any] | None = None,
                   rubric_hashes: Mapping[str, Any] | None = None,
                   expected_generations: Mapping[str, Any] | None = None,
                   trusted_persisted: bool = False,
                   ) -> list[dict[str, Any]] | None:
    if children is None and allow_none:
        return None
    if not isinstance(children, (list, tuple)):
        raise RuntimeStoreError("engineer batch children must be a list")
    if len(children) > 128:
        raise RuntimeStoreError("engineer batch children exceed the limit")
    if (evidence_allowlists is not None
            and not isinstance(evidence_allowlists, Mapping)):
        raise RuntimeStoreError("engineer child evidence allowlists must be an object")
    if rubric_hashes is not None and not isinstance(rubric_hashes, Mapping):
        raise RuntimeStoreError("engineer child rubric hashes must be an object")
    if (expected_generations is not None
            and not isinstance(expected_generations, Mapping)):
        raise RuntimeStoreError(
            "engineer child expected generations must be an object")
    result: list[dict[str, Any]] = []
    child_ids: set[str] = set()
    task_ids: set[str] = set()
    for child in children:
        if not isinstance(child, Mapping):
            raise RuntimeStoreError("engineer batch child must be an object")
        present_optional = _OPTIONAL_PROMPT_PROFILE_FINGERPRINT_KEYS & set(child)
        if (present_optional
                and present_optional != _OPTIONAL_PROMPT_PROFILE_FINGERPRINT_KEYS):
            raise RuntimeStoreError(
                "engineer child prompt profile fingerprint fields must appear together")
        present_receipt = {"receipt_hash", "receipt_authority"} & set(child)
        if present_receipt and present_receipt != {"receipt_hash", "receipt_authority"}:
            raise RuntimeStoreError(
                "engineer child receipt fields must appear together")
        # Allowlist the launch metadata.  Unknown keys are deliberately
        # discarded so prompts, tool output, and credentials cannot enter the
        # ledger even when a caller passes a larger in-memory child object.
        projected = {
            key: _required_child_text(key, child.get(key))
            for key in _SAFE_CHILD_KEYS
            if key in child and key not in {"grade", "generation"}
        }
        if "generation" in child:
            generation = child["generation"]
            if type(generation) is not int or generation < 0:
                raise RuntimeStoreError("engineer child generation must be a non-negative integer")
            projected["generation"] = generation
        missing = _REQUIRED_CHILD_KEYS - set(projected)
        if missing:
            raise RuntimeStoreError(
                "engineer batch child metadata is incomplete: "
                + ", ".join(sorted(missing)))
        if projected["child_id"] in child_ids:
            raise RuntimeStoreError("engineer batch child_id must not repeat")
        if projected["task_id"] in task_ids:
            raise RuntimeStoreError("engineer batch child task_id must not repeat")
        if "grade" in child:
            if not trusted_persisted:
                _require_grade_bindings(
                    projected["child_id"], evidence_allowlists,
                    rubric_hashes, expected_generations,
                )
            projected["grade"] = _safe_grade_projection(
                child["grade"], task_id=projected["task_id"],
                envelope_hash=projected["envelope_hash"],
                goal_id=expected_goal_id,
                expected_generation=_safe_expected_generation(
                    expected_generations, projected["child_id"]),
                evidence_allowlist=(
                    evidence_allowlists.get(projected["child_id"])
                    if evidence_allowlists is not None else None),
                rubric_hash=(
                    rubric_hashes.get(projected["child_id"])
                    if rubric_hashes is not None else None),
                trusted_persisted=trusted_persisted,
            )
        child_ids.add(projected["child_id"])
        task_ids.add(projected["task_id"])
        result.append({
            key: projected[key]
            for key in (
                "child_id", "task_id", "generation", "envelope_hash", "prompt_profile_id",
                "prompt_profile_version", "prompt_profile_model_id",
                "prompt_profile_template_sha256", "status", "grade",
                "receipt_hash", "receipt_authority",
            )
            if key in projected
        })
    return result


def _normalize_engineer_child_status(value: Any) -> str:
    if isinstance(value, str) and value in ENGINEER_CHILD_STATUSES:
        return value
    return "needs_reconciliation"


def _safe_reconcile_children(
        children: Any, *, evidence_allowlists: Mapping[str, Any] | None = None,
        rubric_hashes: Mapping[str, Any] | None = None,
        expected_generations: Mapping[str, Any] | None = None,
        ) -> list[dict[str, Any]]:
    """Project snapshots to child id/status plus a validated grade projection."""
    if isinstance(children, Mapping):
        if "child_id" in children or "status" in children:
            children = [children]
        else:
            children = [
                {"child_id": child_id, "status": status}
                for child_id, status in children.items()
            ]
    if not isinstance(children, (list, tuple)):
        raise RuntimeStoreError("engineer batch reconciliation children must be a list")
    if len(children) > 128:
        raise RuntimeStoreError("engineer batch reconciliation children exceed the limit")
    if (evidence_allowlists is not None
            and not isinstance(evidence_allowlists, Mapping)):
        raise RuntimeStoreError("engineer child evidence allowlists must be an object")
    if rubric_hashes is not None and not isinstance(rubric_hashes, Mapping):
        raise RuntimeStoreError("engineer child rubric hashes must be an object")
    if (expected_generations is not None
            and not isinstance(expected_generations, Mapping)):
        raise RuntimeStoreError(
            "engineer child expected generations must be an object")
    result: list[dict[str, Any]] = []
    child_ids: set[str] = set()
    for child in children:
        if not isinstance(child, Mapping):
            raise RuntimeStoreError("engineer batch reconciliation child must be an object")
        child_id = _required_text(
            "engineer reconciliation child_id", child.get("child_id"))
        if child_id in child_ids:
            raise RuntimeStoreError(
                "engineer batch reconciliation child_id must not repeat")
        child_ids.add(child_id)
        projected: dict[str, Any] = {
            "child_id": child_id,
            "status": _normalize_engineer_child_status(child.get("status")),
        }
        if "generation" in child:
            generation = child["generation"]
            if type(generation) is not int or generation < 0:
                raise RuntimeStoreError(
                    "engineer reconciliation generation must be a non-negative integer")
            projected["generation"] = generation
        present_receipt = {"receipt_hash", "receipt_authority"} & set(child)
        if present_receipt and present_receipt != {"receipt_hash", "receipt_authority"}:
            raise RuntimeStoreError(
                "engineer reconciliation receipt fields must appear together")
        if present_receipt:
            projected["receipt_hash"] = _required_child_text(
                "receipt_hash", child["receipt_hash"])
            projected["receipt_authority"] = _required_child_text(
                "receipt_authority", child["receipt_authority"])
        if "grade" in child:
            _require_grade_bindings(
                child_id, evidence_allowlists, rubric_hashes,
                expected_generations,
            )
            projected["grade"] = _safe_grade_projection(
                child["grade"],
                expected_generation=_safe_expected_generation(
                    expected_generations, child_id),
                evidence_allowlist=(
                    evidence_allowlists.get(child_id)
                    if evidence_allowlists is not None else None),
                rubric_hash=(
                    rubric_hashes.get(child_id)
                    if rubric_hashes is not None else None),
            )
        result.append(projected)
    return result


def _aggregate_engineer_batch_status(
        statuses: Sequence[str], *, metadata_complete: bool) -> str:
    if not metadata_complete or not statuses:
        return "recovery_required"
    if all(status == "completed" for status in statuses):
        return "completed"
    # A reconciliation gap in one child must not close the batch while other
    # children are still live.  Keep polling until every child has a terminal
    # status, then fail closed if the gap remains.
    if any(status in {"starting", "running"} for status in statuses):
        return "running"
    if any(status in _ENGINEER_CHILD_RECOVERY_STATUSES for status in statuses):
        return "recovery_required"
    if any(status in {"failed", "cancelled"} for status in statuses):
        return "failed"
    return "running"


def _safe_outcome(outcome: Any) -> dict[str, Any] | None:
    if outcome is None:
        return None
    if not isinstance(outcome, Mapping):
        raise RuntimeStoreError("engineer batch outcome must be an object or None")
    result: dict[str, Any] = {}
    for key in _SAFE_OUTCOME_KEYS:
        if key not in outcome:
            continue
        value = outcome[key]
        if key == "retryable":
            if type(value) is not bool:
                raise RuntimeStoreError("engineer batch retryable must be boolean")
            result[key] = value
        elif key == "classifications":
            if (not isinstance(value, (list, tuple))
                    or len(value) > 32):
                raise RuntimeStoreError(
                    "engineer batch classifications must be a bounded list")
            classifications = []
            for item in value:
                text = _required_text(
                    "engineer batch outcome classifications", item, limit=64)
                if (text != text.upper()
                        or any(not (char.isalnum() or char == "_")
                               for char in text)):
                    raise RuntimeStoreError(
                        "engineer batch classification is not canonical")
                classifications.append(text)
            result[key] = sorted(set(classifications))
        elif key == "parent_projection":
            if (not isinstance(value, str)
                    or value not in _SAFE_PARENT_PROJECTION_STATES):
                raise RuntimeStoreError(
                    "engineer batch parent_projection is not supported")
            result[key] = value
        else:
            result[key] = _required_text(
                f"engineer batch outcome {key}", value, limit=128)
    return result


def _decode_json(raw: Any, name: str, expected: type) -> Any:
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeStoreError(f"engineer batch {name} is corrupt") from exc
    if not isinstance(value, expected):
        raise RuntimeStoreError(f"engineer batch {name} is not a {expected.__name__}")
    return value


def _decode_runtime_config(raw: Any) -> dict[str, int | None]:
    if raw is None or raw == "":
        return _safe_runtime_config(None)
    return _safe_runtime_config(_decode_json(raw, "runtime_config", dict))


def _validate_engineer_receipt(
        child: Mapping[str, Any], *, batch_id: str, goal_id: str,
        ) -> None:
    """Verify a persisted receipt against the child and batch bindings."""
    if "receipt_hash" not in child and "receipt_authority" not in child:
        return
    if "receipt_hash" not in child or "receipt_authority" not in child:
        raise RuntimeStoreError("engineer child receipt fields are incomplete")
    grade = None
    if "grade" in child:
        try:
            grade = BinaryGrade.from_dict(child["grade"])
        except Exception as exc:
            raise RuntimeStoreError("engineer child receipt grade is invalid") from exc
    generation = child.get("generation")
    if generation is None and grade is not None:
        generation = grade.generation
    if type(generation) is not int or generation < 0:
        raise RuntimeStoreError("engineer child receipt generation is missing")
    if grade is not None and generation != grade.generation:
        raise RuntimeStoreError("engineer child receipt generation mismatch")
    try:
        EngineerReceipt(
            batch_id=batch_id,
            child_id=child["child_id"],
            goal_id=goal_id,
            generation=generation,
            task_id=child["task_id"],
            envelope_hash=child["envelope_hash"],
            status=child["status"],
            authority=child["receipt_authority"],
            evidence_refs=(tuple(grade.evidence_refs) if grade is not None else ()),
            grade=grade,
            receipt_hash=child["receipt_hash"],
        )
    except Exception as exc:
        raise RuntimeStoreError("engineer child receipt binding mismatch") from exc


def _aggregate_engineer_batch_grade(
        *, batch_id: str, goal_id: str, status: str,
        task_ids: Sequence[str], children: Sequence[Mapping[str, Any]],
        ) -> dict[str, Any] | None:
    """Project a fully accepted batch into a deterministic batch-level summary."""
    if status != "completed" or len(children) != len(task_ids):
        return None
    projected_children: list[dict[str, Any]] = []
    accepted_refs: set[str] = set()
    rubric_hashes: set[str] = set()
    for child in children:
        if child.get("status") != "completed" or "grade" not in child:
            return None
        try:
            grade = BinaryGrade.from_dict(child["grade"])
        except Exception:
            return None
        if grade.status != "accepted":
            return None
        child_refs = sorted(set(grade.evidence_refs))
        accepted_refs.update(child_refs)
        rubric_hashes.add(grade.rubric_hash)
        projected_children.append({
            "child_id": child["child_id"],
            "task_id": child["task_id"],
            "grade_status": grade.status,
            "rubric_hash": grade.rubric_hash,
            "envelope_hash": child["envelope_hash"],
            "evidence_refs": child_refs,
        })
    projected_children.sort(key=lambda item: (item["child_id"], item["task_id"]))
    return {
        "status": "accepted",
        "authority": "automated_check",
        "batch_id": batch_id,
        "goal_id": goal_id,
        "task_ids": sorted(task_ids),
        "child_count": len(projected_children),
        "accepted_count": len(projected_children),
        "rubric_hashes": sorted(rubric_hashes),
        "evidence_refs": sorted(accepted_refs),
        "children": projected_children,
    }


class EngineerBatchStorageMixin:
    """Persist Web engineer batch identity and restart discovery metadata."""

    def create_engineer_batch(
        self,
        session_id: str,
        batch_id: str,
        goal_id: str,
        parent_run_id: str,
        proposal_id: str,
        bundle_set_hash: str,
        task_ids: Sequence[str],
        status: str = "starting",
        runtime_config: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        session_id = _required_text("session_id", session_id)
        batch_id = _required_text("batch_id", batch_id)
        goal_id = _required_text("goal_id", goal_id)
        parent_run_id = _required_text("parent_run_id", parent_run_id)
        proposal_id = _required_text("proposal_id", proposal_id)
        bundle_set_hash = _required_text("bundle_set_hash", bundle_set_hash, limit=512)
        task_ids = _safe_task_ids(task_ids)
        if status not in ENGINEER_BATCH_STATUSES:
            raise RuntimeStoreError("engineer batch status is not supported")
        task_ids_json = encode_json(task_ids)
        runtime_config_json = encode_json(_safe_runtime_config(runtime_config))
        now = time.time()
        with self._transaction() as db:
            existing = db.execute(
                "SELECT * FROM engineer_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
            if existing is not None:
                same_binding = (
                    existing["session_id"] == session_id
                    and existing["goal_id"] == goal_id
                    and existing["parent_run_id"] == parent_run_id
                    and existing["proposal_id"] == proposal_id
                    and existing["bundle_set_hash"] == bundle_set_hash
                    and existing["task_ids_json"] == task_ids_json
                    and encode_json(
                        _decode_runtime_config(existing["runtime_config_json"])
                    ) == runtime_config_json
                )
                if not same_binding:
                    raise RuntimeStoreError(
                        "engineer batch identity was reused with a different binding")
                return self._engineer_batch_row(existing)
            db.execute(
                """INSERT INTO engineer_batches
                    (batch_id,session_id,goal_id,parent_run_id,proposal_id,
                     bundle_set_hash,task_ids_json,runtime_config_json,children_json,
                     status,outcome_json,
                     created_at,updated_at,recovery_reason)
                    VALUES(?,?,?,?,?,?,?,?,'[]',?,?,?,?,'')""",
                (batch_id, session_id, goal_id, parent_run_id, proposal_id,
                 bundle_set_hash, task_ids_json, runtime_config_json, status,
                 None, now, now),
            )
            row = db.execute(
                "SELECT * FROM engineer_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
        return self._engineer_batch_row(row)

    def update_engineer_batch(
        self,
        session_id: str,
        batch_id: str,
        status: str,
        children: Any = None,
        outcome: Any = None,
        expected_status: str | None = None,
        recovery_reason: str | None = None,
    ) -> dict[str, Any]:
        session_id = _required_text("session_id", session_id)
        batch_id = _required_text("batch_id", batch_id)
        if status not in ENGINEER_BATCH_STATUSES:
            raise RuntimeStoreError("engineer batch status is not supported")
        if (expected_status is not None
                and (not isinstance(expected_status, str)
                     or expected_status not in ENGINEER_BATCH_STATUSES)):
            raise RuntimeStoreError("engineer batch expected status is not supported")
        if isinstance(children, (list, tuple)) and any(
                isinstance(child, Mapping) and "grade" in child
                for child in children):
            raise RuntimeStoreError("engineer batch update does not accept grade")
        safe_children = _safe_children(children)
        safe_outcome = _safe_outcome(outcome)
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM engineer_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
            if row is None:
                raise RuntimeStoreError("unknown engineer batch")
            if row["session_id"] != session_id:
                raise RuntimeStoreError("engineer batch session binding mismatch")
            if safe_children is not None:
                safe_children = _safe_children(
                    safe_children, allow_none=False,
                    expected_goal_id=str(row["goal_id"] or ""),
                )
                for child in safe_children:
                    _validate_engineer_receipt(
                        child, batch_id=batch_id,
                        goal_id=str(row["goal_id"] or ""),
                    )
            allowed_statuses = ENGINEER_BATCH_STATUS_TRANSITIONS.get(
                row["status"], frozenset())
            if status not in allowed_statuses:
                if row["status"] in ENGINEER_BATCH_TERMINAL_STATUSES:
                    raise RuntimeStoreError("a terminal engineer batch cannot be updated")
                raise RuntimeStoreError("engineer batch status transition is not allowed")
            if safe_children is not None:
                stored_task_ids = _decode_json(
                    row["task_ids_json"], "task_ids", list)
                child_task_ids = {child["task_id"] for child in safe_children}
                if child_task_ids != set(stored_task_ids):
                    raise RuntimeStoreError(
                        "engineer batch child task_ids do not match batch task_ids")
            children_json = (
                row["children_json"] if safe_children is None
                else encode_json(safe_children)
            )
            outcome_json = (
                row["outcome_json"] if safe_outcome is None
                else encode_json(safe_outcome)
            )
            if recovery_reason is not None:
                recovery_reason = _required_text(
                    "engineer batch recovery_reason", recovery_reason, limit=256)
            now = time.time()
            where = (
                "batch_id=? AND session_id=? "
                "AND status NOT IN ('completed','failed')"
            )
            parameters: list[Any] = [
                status, children_json, outcome_json, now,
            ]
            set_clause = "status=?,children_json=?,outcome_json=?,updated_at=?"
            if recovery_reason is not None:
                set_clause += ",recovery_reason=?"
                parameters.append(recovery_reason)
            parameters.extend((batch_id, session_id))
            if expected_status is not None:
                where += " AND status=?"
                parameters.append(expected_status)
            cursor = db.execute(
                f"""UPDATE engineer_batches
                   SET {set_clause}
                   WHERE {where}""",
                parameters,
            )
            if cursor.rowcount != 1:
                if expected_status is not None:
                    raise RuntimeStoreError("engineer batch expected status mismatch")
                raise RuntimeStoreError("engineer batch update lost its ownership")
            updated = db.execute(
                "SELECT * FROM engineer_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
        return self._engineer_batch_row(updated)

    def reconcile_engineer_batch(
        self,
        session_id: str,
        batch_id: str,
        children: Any,
        expected_status: str | None = None,
        evidence_allowlist: Mapping[str, Any] | None = None,
        rubric_hashes: Mapping[str, Any] | None = None,
        expected_generations: Mapping[str, Any] | None = None,
        outcome: Any = None,
    ) -> dict[str, Any]:
        """Reconcile statuses and controlled grade projections only.

        Child prompts, tool calls, tool results, raw output and credentials are
        never accepted into or returned from this ledger.
        """
        session_id = _required_text("session_id", session_id)
        batch_id = _required_text("batch_id", batch_id)
        if (expected_status is not None
                and (not isinstance(expected_status, str)
                     or expected_status not in ENGINEER_BATCH_STATUSES)):
            raise RuntimeStoreError("engineer batch expected status is not supported")
        updates = _safe_reconcile_children(
            children, evidence_allowlists=evidence_allowlist,
            rubric_hashes=rubric_hashes,
            expected_generations=expected_generations,
        )
        safe_outcome = _safe_outcome(outcome)
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM engineer_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
            if row is None:
                raise RuntimeStoreError("unknown engineer batch")
            if row["session_id"] != session_id:
                raise RuntimeStoreError("engineer batch session binding mismatch")
            current_status = str(row["status"] or "")
            if expected_status is not None and expected_status != current_status:
                raise RuntimeStoreError("engineer batch expected status mismatch")
            stored_children_json = row["children_json"]
            stored_children = _safe_children(
                _decode_json(stored_children_json, "children", list),
                allow_none=False, expected_goal_id=str(row["goal_id"] or ""),
                evidence_allowlists=evidence_allowlist,
                rubric_hashes=rubric_hashes,
                expected_generations=expected_generations,
                trusted_persisted=True,
            ) or []
            for child in stored_children:
                _validate_engineer_receipt(
                    child, batch_id=batch_id, goal_id=str(row["goal_id"] or ""))
            stored_ids = {child["child_id"] for child in stored_children}
            update_ids = {child["child_id"] for child in updates}
            unknown_ids = update_ids - stored_ids
            if unknown_ids:
                raise RuntimeStoreError(
                    "engineer batch reconciliation child_id is not persisted")
            updates_by_id = {child["child_id"]: child for child in updates}
            merged_children = []
            for child in stored_children:
                update = updates_by_id.get(child["child_id"])
                merged = {
                    **child,
                    "status": _normalize_engineer_child_status(
                        update["status"] if update is not None else child["status"]
                    ),
                }
                if update is not None and "generation" in update:
                    merged["generation"] = update["generation"]
                if (update is not None
                        and "receipt_hash" in update
                        and "receipt_authority" in update):
                    merged["receipt_hash"] = update["receipt_hash"]
                    merged["receipt_authority"] = update["receipt_authority"]
                if update is not None and "grade" in update:
                    merged["grade"] = _safe_grade_projection(
                        update["grade"], task_id=child["task_id"],
                        envelope_hash=child["envelope_hash"],
                        goal_id=str(row["goal_id"] or ""),
                        expected_generation=_safe_expected_generation(
                            expected_generations, child["child_id"]),
                        evidence_allowlist=(
                            evidence_allowlist.get(child["child_id"])
                            if evidence_allowlist is not None else None),
                        rubric_hash=(
                            rubric_hashes.get(child["child_id"])
                            if rubric_hashes is not None else None),
                    )
                if merged["status"] in _ENGINEER_CHILD_RECOVERY_STATUSES:
                    # A recovery state invalidates any receipt and grade from
                    # the prior terminal observation.  Keeping them would
                    # bind stale success evidence to an unresolved child.
                    merged.pop("receipt_hash", None)
                    merged.pop("receipt_authority", None)
                    merged.pop("grade", None)
                _validate_engineer_receipt(
                    merged, batch_id=batch_id, goal_id=str(row["goal_id"] or ""))
                merged_children.append(merged)
            task_ids = _decode_json(row["task_ids_json"], "task_ids", list)
            metadata_complete = (
                len(stored_children) == len(task_ids)
                and {child["task_id"] for child in stored_children} == set(task_ids)
            )
            desired_status = _aggregate_engineer_batch_status(
                [child["status"] for child in merged_children],
                metadata_complete=metadata_complete,
            )
            if current_status in ENGINEER_BATCH_TERMINAL_STATUSES:
                if merged_children != stored_children:
                    raise RuntimeStoreError(
                        "a terminal engineer batch cannot be reconciled with changed children")
                # Older journals can contain a failed batch without an
                # outcome.  Enrich it once, without reopening the terminal
                # state or allowing a second fence to replace the first.
                if (current_status == "failed"
                        and safe_outcome is not None
                        and row["outcome_json"] is None):
                    db.execute(
                        """UPDATE engineer_batches
                           SET outcome_json=?,updated_at=?
                           WHERE batch_id=? AND session_id=?
                             AND status='failed' AND outcome_json IS NULL""",
                        (encode_json(safe_outcome), time.time(),
                         batch_id, session_id),
                    )
                    row = db.execute(
                        "SELECT * FROM engineer_batches WHERE batch_id=?",
                        (batch_id,),
                    ).fetchone()
                return self._engineer_batch_row(row)
            target_status = desired_status
            if (current_status == "recovery_required"
                    and desired_status not in {"completed", "failed"}):
                target_status = current_status
            if current_status == "starting" and target_status == "completed":
                target_status = "running"
            if target_status != current_status:
                allowed_statuses = ENGINEER_BATCH_STATUS_TRANSITIONS.get(
                    current_status, frozenset())
                if target_status not in allowed_statuses:
                    raise RuntimeStoreError(
                        "engineer batch status transition is not allowed")
            elif merged_children == stored_children:
                return self._engineer_batch_row(row)
            now = time.time()
            stored_outcome_json = row["outcome_json"]
            outcome_json = (
                encode_json(safe_outcome)
                if target_status == "failed" and safe_outcome is not None
                else stored_outcome_json
            )
            cursor = db.execute(
                """UPDATE engineer_batches
                   SET status=?,children_json=?,outcome_json=?,updated_at=?
                   WHERE batch_id=? AND session_id=? AND status=?
                     AND children_json=? AND outcome_json IS ?""",
                (
                    target_status, encode_json(merged_children), outcome_json,
                    now,
                    batch_id, session_id, current_status, stored_children_json,
                    stored_outcome_json,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeStoreError("engineer batch expected status mismatch")
            updated = db.execute(
                "SELECT * FROM engineer_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
        return self._engineer_batch_row(updated)

    def mark_engineer_batch_parent_projection(
        self,
        session_id: str,
        batch_id: str,
        expected_outcome: Any,
        parent_projection: str,
    ) -> dict[str, Any]:
        """Conditionally record the durable parent-projection outcome."""
        session_id = _required_text("session_id", session_id)
        batch_id = _required_text("batch_id", batch_id)
        expected = _safe_outcome(expected_outcome)
        if expected is None or "parent_projection" not in expected:
            raise RuntimeStoreError(
                "engineer batch parent projection requires an outcome")
        if (not isinstance(parent_projection, str)
                or parent_projection not in _SAFE_PARENT_PROJECTION_STATES
                or parent_projection == "pending"):
            raise RuntimeStoreError(
                "engineer batch parent projection state is not supported")
        target = dict(expected)
        target["parent_projection"] = parent_projection
        expected_json = encode_json(expected)
        target_json = encode_json(target)
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM engineer_batches WHERE batch_id=?",
                (batch_id,),
            ).fetchone()
            if row is None:
                raise RuntimeStoreError("unknown engineer batch")
            if row["session_id"] != session_id:
                raise RuntimeStoreError("engineer batch session binding mismatch")
            if row["status"] != "failed":
                raise RuntimeStoreError(
                    "engineer batch parent projection requires a failed batch")
            if row["outcome_json"] is None:
                raise RuntimeStoreError(
                    "engineer batch failure outcome is unavailable")
            current = _safe_outcome(
                _decode_json(row["outcome_json"], "outcome", dict))
            if current is None:
                raise RuntimeStoreError(
                    "engineer batch failure outcome is unavailable")
            if current.get("parent_projection") == parent_projection:
                return self._engineer_batch_row(row)
            if current.get("parent_projection") != "pending":
                raise RuntimeStoreError(
                    "engineer batch parent projection is already terminal")
            if encode_json(current) != expected_json:
                raise RuntimeStoreError(
                    "engineer batch parent projection changed concurrently")
            cursor = db.execute(
                """UPDATE engineer_batches
                   SET outcome_json=?,updated_at=?
                   WHERE batch_id=? AND session_id=? AND status='failed'
                     AND outcome_json=?""",
                (target_json, time.time(), batch_id, session_id,
                 expected_json),
            )
            if cursor.rowcount != 1:
                raise RuntimeStoreError(
                    "engineer batch parent projection changed concurrently")
            updated = db.execute(
                "SELECT * FROM engineer_batches WHERE batch_id=?",
                (batch_id,),
            ).fetchone()
        return self._engineer_batch_row(updated)

    def get_engineer_batch(self, batch_id: str) -> dict[str, Any] | None:
        batch_id = _required_text("batch_id", batch_id)
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM engineer_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
        return None if row is None else self._engineer_batch_row(row)

    def list_engineer_batches(self, session_id: str) -> list[dict[str, Any]]:
        session_id = _required_text("session_id", session_id)
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM engineer_batches WHERE session_id=? "
                "ORDER BY created_at,batch_id", (session_id,)
            ).fetchall()
        return [self._engineer_batch_row(row) for row in rows]

    def record_engineer_terminal_marker(
        self,
        session_id: str,
        batch_id: str,
        child_id: str,
        task_id: str,
        generation: int,
        envelope_hash: str,
        status: str,
        run_id: str,
        evidence_refs: Any = (),
        needs_reconciliation: bool = False,
        reason_code: str = "",
    ) -> dict[str, Any]:
        """Persist one child-owned terminal marker without raw child data.

        The primary key makes a repeated write idempotent.  A repeated key with
        different bindings or evidence is rejected instead of silently
        replacing the first terminal fact.
        """
        session_id = _required_text("session_id", session_id)
        batch_id = _required_text("batch_id", batch_id)
        child_id = _required_text("child_id", child_id)
        task_id = _required_text("task_id", task_id)
        if type(generation) is not int or generation < 0:
            raise RuntimeStoreError(
                "engineer terminal marker generation must be a non-negative integer")
        envelope_hash = _safe_digest("engineer terminal marker envelope_hash",
                                     envelope_hash)
        if status not in ENGINEER_TERMINAL_MARKER_STATUSES:
            raise RuntimeStoreError("engineer terminal marker status is not supported")
        run_id = _required_text("engineer terminal marker run_id", run_id)
        safe_refs = _safe_marker_evidence_refs(evidence_refs)
        if type(needs_reconciliation) is not bool:
            raise RuntimeStoreError(
                "engineer terminal marker needs_reconciliation must be boolean")
        reason_code = _required_text(
            "engineer terminal marker reason_code", reason_code, limit=128
        ) if reason_code else ""
        evidence_refs_json = encode_json(safe_refs)
        now = time.time()
        with self._transaction() as db:
            batch = db.execute(
                "SELECT session_id,goal_id,children_json FROM engineer_batches "
                "WHERE batch_id=?",
                (batch_id,),
            ).fetchone()
            if batch is None:
                raise RuntimeStoreError("unknown engineer batch")
            if batch["session_id"] != session_id:
                raise RuntimeStoreError("engineer terminal marker session binding mismatch")
            persisted_children = _safe_children(
                _decode_json(batch["children_json"], "children", list),
                allow_none=False,
                expected_goal_id=str(batch["goal_id"] or ""),
                trusted_persisted=True,
            ) or []
            persisted_child = next(
                (child for child in persisted_children
                 if child.get("child_id") == child_id),
                None,
            )
            if persisted_child is None:
                raise RuntimeStoreError(
                    "engineer terminal marker child_id is not persisted")
            legacy_generation_missing = "generation" not in persisted_child
            if (persisted_child.get("task_id") != task_id
                    or persisted_child.get("envelope_hash") != envelope_hash
                    or (legacy_generation_missing and generation != 0)
                    or (not legacy_generation_missing
                        and persisted_child.get("generation") != generation)):
                raise RuntimeStoreError(
                    "engineer terminal marker child binding mismatch")
            if legacy_generation_missing:
                needs_reconciliation = True
                if not reason_code:
                    reason_code = "legacy_child_generation_missing"
            existing = db.execute(
                """SELECT * FROM engineer_terminal_markers
                   WHERE batch_id=? AND child_id=?""",
                (batch_id, child_id),
            ).fetchone()
            if existing is not None:
                same_marker = (
                    existing["session_id"] == session_id
                    and existing["task_id"] == task_id
                    and existing["generation"] == generation
                    and existing["envelope_hash"] == envelope_hash
                    and existing["status"] == status
                    and existing["run_id"] == run_id
                    and existing["evidence_refs_json"] == evidence_refs_json
                    and bool(existing["needs_reconciliation"]) == needs_reconciliation
                    and existing["reason_code"] == reason_code
                )
                if not same_marker:
                    raise RuntimeStoreError(
                        "engineer terminal marker binding was reused with different data")
                return self._engineer_terminal_marker_row(existing)
            db.execute(
                """INSERT INTO engineer_terminal_markers
                   (session_id,batch_id,child_id,task_id,generation,envelope_hash,
                    status,run_id,evidence_refs_json,needs_reconciliation,reason_code,
                    created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    session_id, batch_id, child_id, task_id, generation,
                    envelope_hash, status, run_id, evidence_refs_json,
                    int(needs_reconciliation), reason_code, now, now,
                ),
            )
            row = db.execute(
                """SELECT * FROM engineer_terminal_markers
                   WHERE batch_id=? AND child_id=?""",
                (batch_id, child_id),
            ).fetchone()
        return self._engineer_terminal_marker_row(row)

    def list_engineer_terminal_markers(
        self, session_id: str, batch_id: str | None = None,
    ) -> list[dict[str, Any]]:
        session_id = _required_text("session_id", session_id)
        if batch_id is not None:
            batch_id = _required_text("batch_id", batch_id)
        with self._lock:
            if batch_id is None:
                rows = self._db.execute(
                    """SELECT * FROM engineer_terminal_markers
                       WHERE session_id=? ORDER BY created_at,batch_id,child_id""",
                    (session_id,),
                ).fetchall()
            else:
                rows = self._db.execute(
                    """SELECT * FROM engineer_terminal_markers
                       WHERE session_id=? AND batch_id=?
                       ORDER BY created_at,child_id""",
                    (session_id, batch_id),
                ).fetchall()
        return [self._engineer_terminal_marker_row(row) for row in rows]

    def mark_engineer_batches_recovery(
        self, session_id: str, goal_id: str
    ) -> list[dict[str, Any]]:
        session_id = _required_text("session_id", session_id)
        goal_id = _required_text("goal_id", goal_id)
        now = time.time()
        with self._transaction() as db:
            rows = db.execute(
                """SELECT * FROM engineer_batches
                   WHERE session_id=? AND goal_id=?
                     AND status IN ('starting','running')""",
                (session_id, goal_id),
            ).fetchall()
            for row in rows:
                children = _safe_children(
                    _decode_json(row["children_json"], "children", list),
                    allow_none=False,
                    expected_goal_id=str(row["goal_id"] or ""),
                    trusted_persisted=True,
                ) or []
                projected_children = [
                    {
                        **child,
                        "status": (
                            "needs_reconciliation"
                            if child["status"] == "running" else child["status"]
                        ),
                    }
                    for child in children
                ]
                db.execute(
                    """UPDATE engineer_batches
                       SET children_json=?, status='recovery_required',
                           recovery_reason='restarted_before_engineer_recovery',
                           updated_at=?
                       WHERE batch_id=? AND session_id=? AND goal_id=?
                         AND status IN ('starting','running')""",
                    (
                        encode_json(projected_children), now, row["batch_id"],
                        session_id, goal_id,
                    ),
                )
            rows = db.execute(
                "SELECT * FROM engineer_batches WHERE session_id=? "
                "ORDER BY created_at,batch_id", (session_id,)
            ).fetchall()
        return [self._engineer_batch_row(row) for row in rows]

    def _engineer_batch_row(self, row: Any) -> dict[str, Any]:
        task_ids = _decode_json(row["task_ids_json"], "task_ids", list)
        runtime_config = _decode_runtime_config(row["runtime_config_json"])
        children = _safe_children(
            _decode_json(row["children_json"], "children", list),
            allow_none=False, expected_goal_id=str(row["goal_id"] or ""),
            trusted_persisted=True,
        ) or []
        for child in children:
            _validate_engineer_receipt(
                child, batch_id=str(row["batch_id"] or ""),
                goal_id=str(row["goal_id"] or ""),
            )
        outcome = None
        if row["outcome_json"]:
            outcome = _safe_outcome(
                _decode_json(row["outcome_json"], "outcome", dict))
        with self._lock:
            marker_rows = self._db.execute(
                """SELECT * FROM engineer_terminal_markers
                   WHERE session_id=? AND batch_id=?
                   ORDER BY created_at,child_id""",
                (row["session_id"], row["batch_id"]),
            ).fetchall()
        return {
            "batch_id": row["batch_id"],
            "session_id": row["session_id"],
            "goal_id": row["goal_id"],
            "parent_run_id": row["parent_run_id"],
            "proposal_id": row["proposal_id"],
            "bundle_set_hash": row["bundle_set_hash"],
            "task_ids": task_ids,
            "runtime_config": runtime_config,
            "children": children,
            "aggregate_grade": _aggregate_engineer_batch_grade(
                batch_id=str(row["batch_id"] or ""),
                goal_id=str(row["goal_id"] or ""),
                status=str(row["status"] or ""),
                task_ids=task_ids,
                children=children,
            ),
            "terminal_markers": [
                EngineerBatchStorageMixin._engineer_terminal_marker_row(item)
                for item in marker_rows
            ],
            "status": row["status"],
            "outcome": outcome,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "recovery_reason": row["recovery_reason"] or "",
        }

    @staticmethod
    def _engineer_terminal_marker_row(row: Any) -> dict[str, Any]:
        refs = _safe_marker_evidence_refs(
            _decode_json(row["evidence_refs_json"], "terminal marker evidence_refs", list)
        )
        return {
            "session_id": row["session_id"],
            "batch_id": row["batch_id"],
            "child_id": row["child_id"],
            "task_id": row["task_id"],
            "generation": row["generation"],
            "envelope_hash": row["envelope_hash"],
            "status": row["status"],
            "run_id": row["run_id"],
            "evidence_refs": refs,
            "needs_reconciliation": bool(row["needs_reconciliation"]),
            "reason_code": row["reason_code"] or "",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
