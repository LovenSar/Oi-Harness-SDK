"""Immutable advisor-to-engineer task envelope and binary rubric."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .contracts import PromptProfile, ToolCall, ToolResult
from .file_versions import resolve_workspace_path
from .intent_contract import IntentSlice


class EngineerEnvelopeError(ValueError):
    """An engineer task envelope is invalid or internally inconsistent."""


def _text(name: str, value: Any, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise EngineerEnvelopeError(f"{name} must be non-empty text")
    if len(value) > 4096:
        raise EngineerEnvelopeError(f"{name} is too long")
    return value


def evidence_ref_satisfies(required: str, available: Iterable[str]) -> bool:
    """Return whether a controlled evidence producer supplied an exact reference.

    Concrete references are provided verbatim by controlled evidence producers;
    this helper never derives a match from a reference prefix.
    """
    return any(
        ref == required
        for ref in available
        if isinstance(ref, str)
    )


def _items(name: str, value: Any, *, allow_empty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, tuple):
        raise EngineerEnvelopeError(f"{name} must be a tuple of strings")
    if not allow_empty and not value:
        raise EngineerEnvelopeError(f"{name} must be non-empty")
    if len(value) > 128 or any(not isinstance(item, str) or not item.strip() for item in value):
        raise EngineerEnvelopeError(f"{name} contains invalid items")
    if len(set(value)) != len(value) or tuple(sorted(value)) != value:
        raise EngineerEnvelopeError(f"{name} must be unique and sorted")
    return value


@dataclass(frozen=True)
class BinaryRubric:
    """One deterministic 0/1 acceptance condition owned by the advisor."""

    rubric_id: str
    pass_condition: str
    required_evidence: tuple[str, ...]
    rubric_version: int = 1

    def __post_init__(self) -> None:
        _text("rubric_id", self.rubric_id)
        _text("pass_condition", self.pass_condition)
        _items("required_evidence", self.required_evidence)
        if type(self.rubric_version) is not int or self.rubric_version != 1:
            raise EngineerEnvelopeError("unsupported rubric version")

    def to_dict(self) -> dict[str, Any]:
        return {
            "rubric_id": self.rubric_id,
            "pass_condition": self.pass_condition,
            "required_evidence": list(self.required_evidence),
            "rubric_version": self.rubric_version,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "BinaryRubric":
        if not isinstance(value, Mapping):
            raise EngineerEnvelopeError("binary rubric must be an object")
        if set(value) != {"rubric_id", "pass_condition", "required_evidence", "rubric_version"}:
            raise EngineerEnvelopeError("binary rubric fields do not match its contract")
        evidence = value["required_evidence"]
        if not isinstance(evidence, (list, tuple)):
            raise EngineerEnvelopeError("required_evidence must be an array")
        return cls(value["rubric_id"], value["pass_condition"], tuple(evidence), value["rubric_version"])


@dataclass(frozen=True)
class EngineerBudgetContract:
    """Immutable per-engineer execution budget bound to an envelope."""

    max_model_tokens: int | None = None
    max_attempts: int | None = None

    def __post_init__(self) -> None:
        values = (self.max_model_tokens, self.max_attempts)
        if all(value is None for value in values):
            raise EngineerEnvelopeError("engineer budget must set a limit")
        if any(value is not None and (type(value) is not int or value <= 0)
               for value in values):
            raise EngineerEnvelopeError(
                "engineer budget limits must be positive integers or None")

    def to_dict(self) -> dict[str, int | None]:
        return {
            "max_model_tokens": self.max_model_tokens,
            "max_attempts": self.max_attempts,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "EngineerBudgetContract":
        if (not isinstance(value, Mapping)
                or set(value) != {"max_model_tokens", "max_attempts"}):
            raise EngineerEnvelopeError("engineer budget fields do not match its contract")
        return cls(value["max_model_tokens"], value["max_attempts"])


@dataclass(frozen=True)
class EngineerTaskEnvelope:
    """The only global-to-local contract an engineer receives."""

    task_id: str
    goal_id: str
    generation: int
    intent_slice: IntentSlice
    tool_allowlist: tuple[str, ...]
    path_allowlist: tuple[str, ...]
    acceptance_rubric: tuple[BinaryRubric, ...]
    required_evidence: tuple[str, ...]
    report_schema: str
    schema_version: int = 1
    envelope_hash: str = ""
    # Optional for legacy envelopes. New advisor-produced envelopes can bind
    # the engineer to a versioned model-specific prompt identity.
    prompt_profile: PromptProfile | None = None
    budget_contract: EngineerBudgetContract | None = None

    def __post_init__(self) -> None:
        _text("task_id", self.task_id)
        _text("goal_id", self.goal_id)
        if type(self.generation) is not int or self.generation < 0:
            raise EngineerEnvelopeError("generation must be a non-negative integer")
        if not isinstance(self.intent_slice, IntentSlice):
            raise EngineerEnvelopeError("intent_slice must be an IntentSlice")
        _items("tool_allowlist", self.tool_allowlist, allow_empty=True)
        path_allowlist = _items("path_allowlist", self.path_allowlist)
        if not set(self.intent_slice.authorization_scope).issubset(path_allowlist):
            raise EngineerEnvelopeError(
                "authorization_scope must be a subset of path_allowlist"
            )
        if (not isinstance(self.acceptance_rubric, tuple)
                or not self.acceptance_rubric
                or any(not isinstance(item, BinaryRubric) for item in self.acceptance_rubric)):
            raise EngineerEnvelopeError("acceptance_rubric must contain BinaryRubric items")
        rubric_ids = tuple(item.rubric_id for item in self.acceptance_rubric)
        if len(set(rubric_ids)) != len(rubric_ids) or tuple(sorted(rubric_ids)) != rubric_ids:
            raise EngineerEnvelopeError("acceptance_rubric ids must be unique and sorted")
        _items("required_evidence", self.required_evidence)
        _text("report_schema", self.report_schema)
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise EngineerEnvelopeError("unsupported envelope schema version")
        if (self.prompt_profile is not None
                and not isinstance(self.prompt_profile, PromptProfile)):
            raise EngineerEnvelopeError("prompt_profile must be a PromptProfile or None")
        if (self.prompt_profile is not None
                and "goal_engineer" not in self.prompt_profile.task_types):
            raise EngineerEnvelopeError(
                "prompt_profile.task_types must include goal_engineer"
            )
        if (self.budget_contract is not None
                and not isinstance(self.budget_contract, EngineerBudgetContract)):
            raise EngineerEnvelopeError(
                "budget_contract must be an EngineerBudgetContract or None")
        if self.intent_slice.parent_goal_id != self.goal_id:
            raise EngineerEnvelopeError("intent_slice parent_goal_id must match goal_id")
        if self.intent_slice.generation != self.generation:
            raise EngineerEnvelopeError("intent_slice generation must match envelope generation")
        expected = self._digest()
        if self.envelope_hash:
            if self.envelope_hash != expected:
                raise EngineerEnvelopeError("envelope_hash does not match canonical content")
        else:
            object.__setattr__(self, "envelope_hash", expected)

    def _canonical_payload(self) -> dict[str, Any]:
        payload = {
            "task_id": self.task_id,
            "goal_id": self.goal_id,
            "generation": self.generation,
            "intent_slice": self.intent_slice.to_dict(),
            "tool_allowlist": list(self.tool_allowlist),
            "path_allowlist": list(self.path_allowlist),
            "acceptance_rubric": [item.to_dict() for item in self.acceptance_rubric],
            "required_evidence": list(self.required_evidence),
            "report_schema": self.report_schema,
            "schema_version": self.schema_version,
        }
        if self.prompt_profile is not None:
            payload["prompt_profile"] = self.prompt_profile.to_dict()
        if self.budget_contract is not None:
            payload["budget_contract"] = self.budget_contract.to_dict()
        return payload

    def _digest(self) -> str:
        data = json.dumps(
            self._canonical_payload(), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(data).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        payload = self._canonical_payload()
        payload["envelope_hash"] = self.envelope_hash
        return payload

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "EngineerTaskEnvelope":
        if not isinstance(value, Mapping):
            raise EngineerEnvelopeError("engineer task envelope must be an object")
        expected = set(cls.__dataclass_fields__)
        allowed_fields = (
            expected,
            expected - {"prompt_profile"},
            expected - {"budget_contract"},
            expected - {"prompt_profile", "budget_contract"},
        )
        if set(value) not in allowed_fields:
            raise EngineerEnvelopeError("engineer task envelope fields do not match its contract")
        intent = IntentSlice.from_dict(value["intent_slice"])
        rubric = value["acceptance_rubric"]
        if not isinstance(rubric, (list, tuple)):
            raise EngineerEnvelopeError("acceptance_rubric must be an array")
        def sequence(name: str) -> tuple[str, ...]:
            items = value[name]
            if not isinstance(items, (list, tuple)):
                raise EngineerEnvelopeError(f"{name} must be an array")
            return tuple(items)
        raw_profile = value.get("prompt_profile")
        profile = None
        if raw_profile is not None:
            try:
                profile = PromptProfile.from_dict(raw_profile)
            except Exception as exc:
                raise EngineerEnvelopeError("prompt_profile is invalid") from exc
        raw_budget = value.get("budget_contract")
        budget = None
        if raw_budget is not None:
            try:
                budget = EngineerBudgetContract.from_dict(raw_budget)
            except Exception as exc:
                raise EngineerEnvelopeError("budget_contract is invalid") from exc
        return cls(
            task_id=value["task_id"], goal_id=value["goal_id"], generation=value["generation"],
            intent_slice=intent,
            tool_allowlist=sequence("tool_allowlist"),
            path_allowlist=sequence("path_allowlist"),
            acceptance_rubric=tuple(BinaryRubric.from_dict(item) for item in rubric),
            required_evidence=sequence("required_evidence"),
            report_schema=value["report_schema"], envelope_hash=value["envelope_hash"],
            prompt_profile=profile,
            budget_contract=budget,
        )


@dataclass(frozen=True)
class BinaryScore:
    """One rubric score produced by an advisor or deterministic verifier."""

    rubric_id: str
    score: int
    evidence_refs: tuple[str, ...]

    def __post_init__(self) -> None:
        _text("rubric_id", self.rubric_id)
        if type(self.score) is not int or self.score not in {0, 1}:
            raise EngineerEnvelopeError("score must be 0 or 1")
        _items("evidence_refs", self.evidence_refs, allow_empty=True)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rubric_id": self.rubric_id,
            "score": self.score,
            "evidence_refs": list(self.evidence_refs),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "BinaryScore":
        if not isinstance(value, Mapping) or set(value) != {"rubric_id", "score", "evidence_refs"}:
            raise EngineerEnvelopeError("binary score fields do not match its contract")
        refs = value["evidence_refs"]
        if not isinstance(refs, (list, tuple)):
            raise EngineerEnvelopeError("score evidence_refs must be an array")
        return cls(value["rubric_id"], value["score"], tuple(refs))


def _rubric_hash(envelope: EngineerTaskEnvelope) -> str:
    data = json.dumps(
        [item.to_dict() for item in envelope.acceptance_rubric],
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class BinaryGrade:
    """Advisor-owned binary grading, separate from the engineer's run outcome."""

    task_id: str
    goal_id: str
    generation: int
    envelope_hash: str
    rubric_hash: str
    item_scores: tuple[BinaryScore, ...]
    authority: str
    status: str
    evidence_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _text("task_id", self.task_id)
        _text("goal_id", self.goal_id)
        if type(self.generation) is not int or self.generation < 0:
            raise EngineerEnvelopeError("generation must be a non-negative integer")
        for name in ("envelope_hash", "rubric_hash"):
            value = getattr(self, name)
            if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
                raise EngineerEnvelopeError(f"{name} must be a lowercase SHA-256 digest")
        if (not isinstance(self.item_scores, tuple) or not self.item_scores
                or any(not isinstance(item, BinaryScore) for item in self.item_scores)):
            raise EngineerEnvelopeError("item_scores must contain BinaryScore items")
        ids = tuple(item.rubric_id for item in self.item_scores)
        if len(set(ids)) != len(ids) or tuple(sorted(ids)) != ids:
            raise EngineerEnvelopeError("item_scores ids must be unique and sorted")
        if self.authority not in {"advisor", "automated_check"}:
            raise EngineerEnvelopeError("unsupported grading authority")
        if self.status not in {"accepted", "rejected", "needs_reconciliation"}:
            raise EngineerEnvelopeError("unsupported binary grade status")
        _items("evidence_refs", self.evidence_refs, allow_empty=True)
        if self.status == "accepted" and any(item.score != 1 for item in self.item_scores):
            raise EngineerEnvelopeError("accepted grade requires every score to be 1")

    @classmethod
    def from_envelope(
        cls, envelope: EngineerTaskEnvelope, item_scores: tuple[BinaryScore, ...],
        authority: str,
    ) -> "BinaryGrade":
        if not isinstance(envelope, EngineerTaskEnvelope):
            raise EngineerEnvelopeError("envelope must be an EngineerTaskEnvelope")
        expected = {item.rubric_id: item for item in envelope.acceptance_rubric}
        actual = {item.rubric_id: item for item in item_scores}
        if set(expected) != set(actual):
            raise EngineerEnvelopeError("scores must cover the rubric exactly")
        missing = []
        for rubric_id, rubric in expected.items():
            score = actual[rubric_id]
            if score.score == 1:
                missing.extend(
                    required for required in rubric.required_evidence
                    if not evidence_ref_satisfies(required, score.evidence_refs)
                )
        if missing:
            status = "needs_reconciliation"
        elif all(item.score == 1 for item in actual.values()):
            status = "accepted"
        else:
            status = "rejected"
        refs = tuple(sorted({ref for item in actual.values() for ref in item.evidence_refs}))
        return cls(
            task_id=envelope.task_id, goal_id=envelope.goal_id, generation=envelope.generation,
            envelope_hash=envelope.envelope_hash, rubric_hash=_rubric_hash(envelope),
            item_scores=tuple(sorted(item_scores, key=lambda item: item.rubric_id)),
            authority=authority, status=status, evidence_refs=refs,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id, "goal_id": self.goal_id,
            "generation": self.generation, "envelope_hash": self.envelope_hash,
            "rubric_hash": self.rubric_hash,
            "item_scores": [item.to_dict() for item in self.item_scores],
            "authority": self.authority, "status": self.status,
            "evidence_refs": list(self.evidence_refs),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "BinaryGrade":
        if not isinstance(value, Mapping):
            raise EngineerEnvelopeError("binary grade must be an object")
        expected = set(cls.__dataclass_fields__)
        if set(value) != expected:
            raise EngineerEnvelopeError("binary grade fields do not match its contract")
        scores = value["item_scores"]
        refs = value["evidence_refs"]
        if not isinstance(scores, (list, tuple)) or not isinstance(refs, (list, tuple)):
            raise EngineerEnvelopeError("binary grade arrays are malformed")
        return cls(
            task_id=value["task_id"], goal_id=value["goal_id"], generation=value["generation"],
            envelope_hash=value["envelope_hash"], rubric_hash=value["rubric_hash"],
            item_scores=tuple(BinaryScore.from_dict(item) for item in scores),
            authority=value["authority"], status=value["status"], evidence_refs=tuple(refs),
        )


_ENGINEER_RECEIPT_TERMINAL_STATUSES = frozenset({
    "completed", "failed", "cancelled", "timed_out", "killed",
})


@dataclass(frozen=True)
class EngineerReceipt:
    """OI-issued proof that one engineer outcome was observed and bound.

    The receipt is created by the OI control plane after it observes a trusted
    child runtime record.  It is deliberately a digest over the batch and
    envelope bindings, status, grade and evidence references.  It does not
    claim that a child which never produced a receipt can be recovered after a
    process crash.
    """

    batch_id: str
    child_id: str
    goal_id: str
    generation: int
    task_id: str
    envelope_hash: str
    status: str
    authority: str
    evidence_refs: tuple[str, ...] = ()
    grade: BinaryGrade | None = None
    receipt_version: int = 1
    receipt_hash: str = ""

    def __post_init__(self) -> None:
        for name in ("batch_id", "child_id", "goal_id", "task_id", "authority"):
            value = getattr(self, name)
            if (not isinstance(value, str) or not value.strip()
                    or value != value.strip() or any(char.isspace() for char in value)
                    or len(value) > 256):
                raise EngineerEnvelopeError(f"{name} must be bounded text without whitespace")
        if type(self.generation) is not int or self.generation < 0:
            raise EngineerEnvelopeError("receipt generation must be a non-negative integer")
        if (len(self.envelope_hash) != 64
                or any(char not in "0123456789abcdef" for char in self.envelope_hash)):
            raise EngineerEnvelopeError("receipt envelope_hash must be a lowercase SHA-256 digest")
        if self.status not in _ENGINEER_RECEIPT_TERMINAL_STATUSES:
            raise EngineerEnvelopeError("receipt status must be a terminal engineer status")
        if self.authority != "oi_supervisor":
            raise EngineerEnvelopeError("receipt authority is not supported")
        _items("receipt evidence_refs", self.evidence_refs, allow_empty=True)
        if type(self.receipt_version) is not int or self.receipt_version != 1:
            raise EngineerEnvelopeError("unsupported receipt version")
        if self.grade is not None:
            if not isinstance(self.grade, BinaryGrade):
                raise EngineerEnvelopeError("receipt grade must be a BinaryGrade or None")
            if (self.grade.task_id != self.task_id
                    or self.grade.goal_id != self.goal_id
                    or self.grade.generation != self.generation
                    or self.grade.envelope_hash != self.envelope_hash):
                raise EngineerEnvelopeError("receipt grade binding mismatch")
            if tuple(self.grade.evidence_refs) != tuple(self.evidence_refs):
                raise EngineerEnvelopeError("receipt evidence_refs do not match grade")
        expected = self._digest()
        if self.receipt_hash:
            if self.receipt_hash != expected:
                raise EngineerEnvelopeError("receipt_hash does not match canonical content")
        else:
            object.__setattr__(self, "receipt_hash", expected)

    def _canonical_payload(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "child_id": self.child_id,
            "goal_id": self.goal_id,
            "generation": self.generation,
            "task_id": self.task_id,
            "envelope_hash": self.envelope_hash,
            "status": self.status,
            "authority": self.authority,
            "evidence_refs": list(self.evidence_refs),
            "grade": self.grade.to_dict() if self.grade is not None else None,
            "receipt_version": self.receipt_version,
        }

    def _digest(self) -> str:
        data = json.dumps(
            self._canonical_payload(), ensure_ascii=False, sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(data).hexdigest()

    @classmethod
    def issue(
        cls,
        *,
        batch_id: str,
        child_id: str,
        envelope: EngineerTaskEnvelope,
        status: str,
        grade: BinaryGrade | None = None,
    ) -> "EngineerReceipt":
        if not isinstance(envelope, EngineerTaskEnvelope):
            raise EngineerEnvelopeError("receipt envelope must be an EngineerTaskEnvelope")
        evidence_refs = tuple(grade.evidence_refs) if grade is not None else ()
        return cls(
            batch_id=batch_id,
            child_id=child_id,
            goal_id=envelope.goal_id,
            generation=envelope.generation,
            task_id=envelope.task_id,
            envelope_hash=envelope.envelope_hash,
            status=status,
            authority="oi_supervisor",
            evidence_refs=evidence_refs,
            grade=grade,
        )

    def to_dict(self) -> dict[str, Any]:
        payload = self._canonical_payload()
        payload["receipt_hash"] = self.receipt_hash
        return payload

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "EngineerReceipt":
        if not isinstance(value, Mapping):
            raise EngineerEnvelopeError("engineer receipt must be an object")
        expected = set(cls.__dataclass_fields__)
        if set(value) != expected:
            raise EngineerEnvelopeError("engineer receipt fields do not match its contract")
        refs = value["evidence_refs"]
        if not isinstance(refs, (list, tuple)):
            raise EngineerEnvelopeError("receipt evidence_refs must be an array")
        raw_grade = value["grade"]
        grade = None if raw_grade is None else BinaryGrade.from_dict(raw_grade)
        return cls(
            batch_id=value["batch_id"], child_id=value["child_id"],
            goal_id=value["goal_id"], generation=value["generation"],
            task_id=value["task_id"], envelope_hash=value["envelope_hash"],
            status=value["status"], authority=value["authority"],
            evidence_refs=tuple(refs), grade=grade,
            receipt_version=value["receipt_version"],
            receipt_hash=value["receipt_hash"],
        )


def path_allowlist_allowed(path_allowlist: Sequence[str], workspace: str | Path,
                           requested_path: str | Path) -> bool:
    """Check one exact path against a normalized allowlist safely."""
    try:
        requested = resolve_workspace_path(workspace, requested_path)
        allowed = {
            resolve_workspace_path(workspace, item)
            for item in path_allowlist
        }
    except Exception:
        return False
    return requested in allowed


def envelope_path_allowed(envelope: EngineerTaskEnvelope, workspace: str | Path,
                          requested_path: str | Path) -> bool:
    """Check one exact path against the envelope after workspace-safe resolution."""
    if not isinstance(envelope, EngineerTaskEnvelope):
        return False
    return path_allowlist_allowed(envelope.path_allowlist, workspace, requested_path)


def tool_evidence_refs(envelope: EngineerTaskEnvelope, call: ToolCall,
                       result: ToolResult, workspace: str | Path) -> tuple[str, ...]:
    """Build only deterministic facts directly observable from one tool result.

    The refs intentionally contain no raw output and never claim that a tool
    response is a file digest.  A file hash requires an independent verifier.
    """
    if (not isinstance(envelope, EngineerTaskEnvelope)
            or not isinstance(call, ToolCall)
            or not isinstance(result, ToolResult)):
        return ()
    if call.id != result.call_id or call.name != result.name:
        return ()
    arguments = call.arguments if isinstance(call.arguments, Mapping) else {}
    requested_path = arguments.get("path")
    if "path" in arguments and (
            not isinstance(requested_path, str)
            or not envelope_path_allowed(envelope, workspace, requested_path)):
        return ()
    refs: set[str] = set()
    successful = (
        result.status == "completed"
        and not result.error
        and result.side_effect_unknown is False
        and result.exit_code in (None, 0)
        and call.name in envelope.tool_allowlist
    )
    if successful:
        refs.add("tool_success")
        refs.add(f"tool_success:{call.name}")
        refs.add(f"tool_success:{call.name}:{call.id}")
    if (successful and isinstance(requested_path, str)
            and envelope_path_allowed(envelope, workspace, requested_path)):
        refs.add(f"tool_success:{requested_path}")
        # Keep the concrete path form advertised by the advisor contract.
        # The digest form remains useful for stable cross-workspace evidence,
        # while the path form lets a rubric bind to its authorized path.
        refs.add(f"path_allowlist:{requested_path}")
        path_digest = hashlib.sha256(
            str(resolve_workspace_path(workspace, requested_path)).encode("utf-8")
        ).hexdigest()
        refs.add("path_allowlist")
        refs.add(f"path_allowlist:{path_digest}")
    if successful and isinstance(result.output, str) and result.output:
        output_digest = hashlib.sha256(
            result.output.encode("utf-8", "replace")
        ).hexdigest()
        refs.add("tool_output_sha256")
        refs.add(f"tool_output_sha256:{call.id}")
        refs.add(f"tool_output_sha256:{call.id}:{output_digest}")
        if (isinstance(requested_path, str)
                and envelope_path_allowed(envelope, workspace, requested_path)):
            refs.add(f"tool_output_sha256:{requested_path}")
            output_stem = Path(requested_path).stem
            if (output_stem
                    and all(char.isalnum() or char in "_-"
                            for char in output_stem)
                    and all(char.isalnum() or char in "_-"
                            for char in call.name)):
                refs.add(
                    f"tool_output_sha256:{call.name}_output_{output_stem}")
    return tuple(sorted(refs))


def binary_grade_from_tool_result(envelope: EngineerTaskEnvelope, call: ToolCall,
                                  result: ToolResult,
                                  workspace: str | Path) -> BinaryGrade:
    """Grade one tool result with deterministic evidence and fixed authority."""
    refs = tool_evidence_refs(envelope, call, result, workspace)
    available = set(refs)
    scores = []
    for rubric in envelope.acceptance_rubric:
        evidence = tuple(sorted(ref for ref in refs
                                if ref in rubric.required_evidence))
        score = int(all(
            evidence_ref_satisfies(required, available)
            for required in rubric.required_evidence
        ))
        scores.append(BinaryScore(rubric.rubric_id, score, evidence))
    return BinaryGrade.from_envelope(envelope, tuple(scores), "automated_check")


def engineer_subagent_request(envelope: EngineerTaskEnvelope, *, max_turns: int = 0,
                              max_request_attempts: int | None = None,
                              max_model_tokens: int | None = None):
    """Adapt one envelope to the existing SubagentDispatcher request contract."""
    if not isinstance(envelope, EngineerTaskEnvelope):
        raise EngineerEnvelopeError("envelope must be an EngineerTaskEnvelope")
    from .tasks.subagent import SubagentRequest
    metadata = {
        "goal_id": envelope.goal_id,
        "generation": envelope.generation,
        "envelope_hash": envelope.envelope_hash,
        "tool_allowlist": list(envelope.tool_allowlist),
        "path_allowlist": list(envelope.path_allowlist),
        "report_schema": envelope.report_schema,
    }
    if envelope.prompt_profile is not None:
        metadata["prompt_profile"] = envelope.prompt_profile.to_dict()
    return SubagentRequest(
        task=json.dumps(
            {"engineer_envelope": envelope.to_dict()},
            ensure_ascii=False,
            sort_keys=True,
        ),
        label=envelope.task_id,
        max_turns=max_turns,
        max_request_attempts=max_request_attempts,
        max_model_tokens=max_model_tokens,
        role="engineer",
        metadata=metadata,
    )


def engineer_role_profile(envelope: EngineerTaskEnvelope):
    """Map the envelope tool allowlist to the existing child RoleProfile."""
    if not isinstance(envelope, EngineerTaskEnvelope):
        raise EngineerEnvelopeError("envelope must be an EngineerTaskEnvelope")
    from .tasks.kernel import RoleProfile
    return RoleProfile(
        role="engineer",
        allowed_tools=frozenset(envelope.tool_allowlist),
        max_turns=0,
        omit_context=True,
    )


__all__ = [
    "BinaryGrade", "BinaryRubric", "BinaryScore", "EngineerBudgetContract",
    "EngineerEnvelopeError",
    "EngineerTaskEnvelope", "binary_grade_from_tool_result", "evidence_ref_satisfies",
    "envelope_path_allowed", "path_allowlist_allowed",
    "engineer_role_profile", "engineer_subagent_request", "tool_evidence_refs",
]
