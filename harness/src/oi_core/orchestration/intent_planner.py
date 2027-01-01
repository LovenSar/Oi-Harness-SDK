"""Strict advisor output to IntentSlice and EngineerTaskEnvelope conversion.

The advisor may propose a plan, but the host remains the authority for the
parent Goal hash and the tools and paths that can be delegated.  This module
only validates a completed JSON plan and produces immutable contract bundles.
It does not call a model, execute tools, persist approvals, or attach anything
to the Web API.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from typing import Any

from ..contracts import PromptProfile
from ..engineer_envelope import (
    BinaryRubric,
    EngineerEnvelopeError,
    EngineerTaskEnvelope,
)
from ..goal import GoalContractBundle
from ..intent_contract import IntentContractError, IntentSlice


class AdvisorPlanError(ValueError):
    """The advisor plan is malformed, incomplete, or outside host authority."""

    _CATEGORIES = frozenset({"format", "schema", "authority", "binding", "host"})

    def __init__(self, message: str, *, category: str = "schema") -> None:
        super().__init__(message)
        self.category = category if category in self._CATEGORIES else "schema"


_PLAN_REQUIRED_FIELDS = frozenset({"schema_version", "steps"})
_PLAN_OPTIONAL_BINDING_FIELDS = frozenset({"goal_id", "generation"})
_PLAN_FIELDS = _PLAN_REQUIRED_FIELDS | _PLAN_OPTIONAL_BINDING_FIELDS
_STEP_FIELDS = frozenset({
    "task_id", "step_id", "objective", "authorization_scope", "prohibitions",
    "acceptance", "tool_allowlist", "path_allowlist", "acceptance_rubric",
    "required_evidence", "report_schema",
})
_RUBRIC_FIELDS = frozenset({
    "rubric_id", "pass_condition", "required_evidence", "rubric_version",
})
_EVIDENCE_BASES = frozenset({
    "path_allowlist", "tool_output_sha256", "tool_success",
})
_VERIFIER_PREFIX = "verifier:"
_MAX_STEPS = 8


def _explicit_required_paths(
        objective: str, acceptance: str,
        authorized_paths: frozenset[str],
) -> frozenset[str]:
    """Return authorized paths explicitly named by the host contract text."""
    text = f"{objective}\n{acceptance}"
    return frozenset(path for path in authorized_paths if path in text)


def _validate_allow_verifier_evidence(value: Any) -> bool:
    if type(value) is not bool:
        raise AdvisorPlanError(
            "allow_verifier_evidence must be a boolean", category="host")
    return value


def _replan_evidence(previous: Sequence[str], failure: Sequence[str]) -> tuple[str, ...]:
    """Keep prior evidence in order and append only new failure evidence."""
    if isinstance(failure, (str, bytes)) or not isinstance(failure, Sequence) or not failure:
        raise AdvisorPlanError("failure_evidence must be non-empty", category="host")
    for name, items in (("previous evidence", previous),
                        ("failure evidence", failure)):
        if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
            raise AdvisorPlanError(f"{name} must be a sequence", category="host")
        for item in items:
            if not isinstance(item, str) or not item.strip() or len(item) > 1024:
                raise AdvisorPlanError(
                    f"{name} contains invalid evidence", category="host")
    previous_items = tuple(previous)
    if len(set(previous_items)) != len(previous_items):
        raise AdvisorPlanError(
            "previous evidence must not contain duplicates", category="host")
    known = set(previous_items)
    return previous_items + tuple(
        item for item in sorted(set(failure)) if item not in known
    )


def _text(name: str, value: Any, *, category: str = "schema") -> str:
    if not isinstance(value, str) or not value.strip():
        raise AdvisorPlanError(f"{name} must be non-empty text", category=category)
    if len(value) > 4096:
        raise AdvisorPlanError(f"{name} is too long", category=category)
    return value


def _exact_object(name: str, value: Any, fields: frozenset[str]) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or set(value) != fields:
        raise AdvisorPlanError(
            f"{name} fields do not match the advisor contract", category="schema")
    return value


def _ordered_items(
        name: str, value: Any, *, required: bool,
        category: str = "schema",
        allowed: frozenset[str] | None = None,
        authority_message: str = "") -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise AdvisorPlanError(f"{name} must be an array", category=category)
    if required and not value:
        raise AdvisorPlanError(f"{name} must be non-empty", category=category)
    if allowed is not None and any(
            isinstance(item, str) and item.strip() and item not in allowed
            for item in value):
        raise AdvisorPlanError(
            authority_message or f"{name} exceeds its authorized set",
            category="authority")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise AdvisorPlanError(
            f"{name} must contain non-empty strings", category=category)
    if len(value) > 128 or any(len(item) > 1024 for item in value):
        raise AdvisorPlanError(f"{name} exceeds the item limit", category=category)
    items = tuple(value)
    if len(set(items)) != len(items) or tuple(sorted(items)) != items:
        raise AdvisorPlanError(
            f"{name} must be unique and sorted", category=category)
    return items


def _supported_evidence_reference(item: str) -> bool:
    if item in _EVIDENCE_BASES:
        return True
    if item.startswith(_VERIFIER_PREFIX):
        return bool(item[len(_VERIFIER_PREFIX):].strip())
    base, separator, reference = item.partition(":")
    return (separator == ":" and base in _EVIDENCE_BASES
            and bool(reference.strip()))


def _evidence_items(
        name: str, value: Any, *, allow_verifier_evidence: bool = True,
) -> tuple[str, ...]:
    allow_verifier_evidence = _validate_allow_verifier_evidence(
        allow_verifier_evidence)
    if isinstance(value, (list, tuple)):
        for item in value:
            if (isinstance(item, str) and item.strip()
                    and not allow_verifier_evidence
                    and item.strip().startswith(_VERIFIER_PREFIX)):
                raise AdvisorPlanError(
                    f"{name} contains verifier evidence without host support",
                    category="authority")
            if (isinstance(item, str) and item.strip()
                    and not _supported_evidence_reference(item)):
                raise AdvisorPlanError(
                    f"{name} contains unsupported evidence reference: {item}",
                    category="schema")
    return _ordered_items(name, value, required=True)


def _decode_plan(value: str | Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if not isinstance(value, str) or not value.strip():
        raise AdvisorPlanError(
            "advisor response must be JSON object text", category="format")
    text = value.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) < 3 or not lines[-1].strip().startswith("```"):
            raise AdvisorPlanError("advisor JSON fence is incomplete", category="format")
        text = "\n".join(lines[1:-1]).strip()
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise AdvisorPlanError(
            "advisor response is not valid JSON", category="format") from exc
    if not isinstance(parsed, Mapping):
        raise AdvisorPlanError(
            "advisor response must be a JSON object", category="format")
    return parsed


class AdvisorIntentPlanner:
    """Convert one trusted advisor plan into bounded engineer bundles."""

    def __init__(self, *, goal_id: str, parent_intent_hash: str, generation: int,
                 authorized_tools: Sequence[str], authorized_paths: Sequence[str],
                 report_schema: str = "oi.engineer.report.v1",
                 engineer_prompt_profile: PromptProfile | None = None,
                 allow_verifier_evidence: bool = True,
                 objective: str = "", acceptance: str = "") -> None:
        self.goal_id = _text("goal_id", goal_id, category="host")
        self.parent_intent_hash = _text(
            "parent_intent_hash", parent_intent_hash, category="host")
        if (len(self.parent_intent_hash) != 64
                or any(char not in "0123456789abcdef" for char in self.parent_intent_hash)):
            raise AdvisorPlanError(
                "parent_intent_hash must be a lowercase SHA-256 digest",
                category="host")
        if type(generation) is not int or generation < 0:
            raise AdvisorPlanError(
                "generation must be a non-negative integer", category="host")
        self.generation = generation
        self.authorized_tools = frozenset(_ordered_items(
            "authorized_tools", authorized_tools, required=False, category="host"))
        self.authorized_paths = frozenset(_ordered_items(
            "authorized_paths", authorized_paths, required=True, category="host"))
        self.explicit_required_paths = _explicit_required_paths(
            objective, acceptance, self.authorized_paths)
        self.report_schema = _text("report_schema", report_schema, category="host")
        self.allow_verifier_evidence = _validate_allow_verifier_evidence(
            allow_verifier_evidence)
        self.inherited_evidence_refs: tuple[str, ...] = ()
        if (engineer_prompt_profile is not None
                and not isinstance(engineer_prompt_profile, PromptProfile)):
            raise AdvisorPlanError(
                "engineer_prompt_profile must be a PromptProfile or None",
                category="host")
        if (engineer_prompt_profile is not None
                and "goal_engineer" not in engineer_prompt_profile.task_types):
            raise AdvisorPlanError(
                "engineer_prompt_profile task_types must include goal_engineer",
                category="host")
        self.engineer_prompt_profile = engineer_prompt_profile

    @classmethod
    def for_replan(
            cls, previous_bundle: GoalContractBundle,
            failure_evidence: Sequence[str],
            *, engineer_prompt_profile: PromptProfile | None = None,
            allow_verifier_evidence: bool = True,
            objective: str = "", acceptance: str = "",
    ) -> "AdvisorIntentPlanner":
        """Create a next-generation planner from one failed engineer bundle.

        This pure contract helper never persists or executes a plan. Its output
        remains a pending proposal until the host explicitly approves it.
        """
        if not isinstance(previous_bundle, GoalContractBundle):
            raise AdvisorPlanError(
                "previous_bundle must be a GoalContractBundle", category="host")
        intent = previous_bundle.intent_slice
        envelope = previous_bundle.engineer_envelope
        inherited = _replan_evidence(intent.evidence_refs, failure_evidence)
        planner = cls(
            goal_id=intent.parent_goal_id,
            parent_intent_hash=intent.intent_hash,
            generation=intent.generation + 1,
            authorized_tools=envelope.tool_allowlist,
            authorized_paths=envelope.path_allowlist,
            report_schema=envelope.report_schema,
            engineer_prompt_profile=(
                envelope.prompt_profile
                if engineer_prompt_profile is None else engineer_prompt_profile),
            allow_verifier_evidence=allow_verifier_evidence,
            objective=objective, acceptance=acceptance,
        )
        planner.inherited_evidence_refs = inherited
        return planner

    def _bundle(self, step: Mapping[str, Any]) -> GoalContractBundle:
        task_id = _text("task_id", step["task_id"])
        step_id = _text("step_id", step["step_id"])
        tools = _ordered_items(
            "tool_allowlist", step["tool_allowlist"], required=False,
            allowed=self.authorized_tools,
            authority_message=f"{task_id} requests an unauthorized tool")
        paths = _ordered_items(
            "path_allowlist", step["path_allowlist"], required=True,
            allowed=self.authorized_paths,
            authority_message=f"{task_id} requests an unauthorized path")
        authorization_scope = _ordered_items(
            "authorization_scope", step["authorization_scope"], required=True,
            allowed=frozenset(paths),
            authority_message=f"{task_id} scope exceeds its path allowlist")
        step_report_schema = _text("report_schema", step["report_schema"])
        if step_report_schema != self.report_schema:
            raise AdvisorPlanError(
                f"{task_id} changes the report schema", category="authority")
        rubric_payload = step["acceptance_rubric"]
        if not isinstance(rubric_payload, (list, tuple)) or not rubric_payload:
            raise AdvisorPlanError(
                "acceptance_rubric must be a non-empty array", category="schema")
        rubric: list[BinaryRubric] = []
        for item in rubric_payload:
            item = _exact_object("rubric", item, _RUBRIC_FIELDS)
            if item["rubric_version"] != 1:
                raise AdvisorPlanError("unsupported rubric version", category="schema")
            rubric.append(BinaryRubric(
                _text("rubric_id", item["rubric_id"]),
                _text("pass_condition", item["pass_condition"]),
                _evidence_items(
                    "required_evidence", item["required_evidence"],
                    allow_verifier_evidence=self.allow_verifier_evidence),
                1,
            ))
        rubric_ids = tuple(item.rubric_id for item in rubric)
        if len(set(rubric_ids)) != len(rubric_ids) or tuple(sorted(rubric_ids)) != rubric_ids:
            raise AdvisorPlanError(
                "rubric ids must be unique and sorted", category="schema")
        try:
            intent = IntentSlice(
                intent_id=f"{self.goal_id}:{step_id}",
                parent_goal_id=self.goal_id,
                parent_intent_hash=self.parent_intent_hash,
                step_id=step_id,
                objective=_text("objective", step["objective"]),
                authorization_scope=authorization_scope,
                prohibitions=_ordered_items(
                    "prohibitions", step["prohibitions"], required=True),
                acceptance=_text("acceptance", step["acceptance"]),
                evidence_refs=self.inherited_evidence_refs,
                generation=self.generation,
            )
            envelope = EngineerTaskEnvelope(
                task_id=task_id, goal_id=self.goal_id, generation=self.generation,
                intent_slice=intent, tool_allowlist=tools, path_allowlist=paths,
                acceptance_rubric=tuple(rubric),
                required_evidence=_evidence_items(
                    "required_evidence", step["required_evidence"],
                    allow_verifier_evidence=self.allow_verifier_evidence),
                report_schema=step_report_schema,
                prompt_profile=self.engineer_prompt_profile,
            )
        except (IntentContractError, EngineerEnvelopeError) as exc:
            raise AdvisorPlanError(
                "advisor step violates the contract", category="schema") from exc
        return GoalContractBundle(intent, envelope)

    def parse(self, value: str | Mapping[str, Any]) -> tuple[GoalContractBundle, ...]:
        """Validate one complete plan. Any invalid step rejects the whole plan."""
        plan = _decode_plan(value)
        if (not _PLAN_REQUIRED_FIELDS.issubset(plan)
                or not set(plan).issubset(_PLAN_FIELDS)):
            raise AdvisorPlanError(
                "advisor plan fields do not match the advisor contract",
                category="schema")
        if plan["schema_version"] != 1:
            raise AdvisorPlanError(
                "unsupported advisor plan schema version", category="schema")
        has_goal_id = "goal_id" in plan
        has_generation = "generation" in plan
        if ((has_goal_id and (
                not isinstance(plan["goal_id"], str)
                or not plan["goal_id"].strip()
                or len(plan["goal_id"]) > 4096))
                or (has_generation and (
                    type(plan["generation"]) is not int
                    or plan["generation"] < 0))):
            raise AdvisorPlanError(
                "advisor plan binding fields have invalid types or values",
                category="schema")
        if ((has_goal_id and plan["goal_id"] != self.goal_id)
                or (has_generation and plan["generation"] != self.generation)):
            raise AdvisorPlanError(
                "advisor plan Goal binding does not match the host",
                category="binding")
        steps = plan["steps"]
        if not isinstance(steps, (list, tuple)) or not steps or len(steps) > _MAX_STEPS:
            raise AdvisorPlanError(
                "steps must contain between 1 and 8 items", category="schema")
        bundles = tuple(self._bundle(_exact_object("step", item, _STEP_FIELDS))
                        for item in steps)
        task_ids = tuple(bundle.engineer_envelope.task_id for bundle in bundles)
        step_ids = tuple(bundle.intent_slice.step_id for bundle in bundles)
        if len(set(task_ids)) != len(task_ids) or len(set(step_ids)) != len(step_ids):
            raise AdvisorPlanError(
                "task_id and step_id must be unique", category="schema")
        if len(self.explicit_required_paths) >= 2:
            covered_paths = frozenset(
                path for bundle in bundles
                for path in bundle.engineer_envelope.path_allowlist)
            missing_paths = self.explicit_required_paths - covered_paths
            if missing_paths:
                raise AdvisorPlanError(
                    "advisor steps do not cover all explicitly required paths: "
                    + ", ".join(sorted(missing_paths)), category="schema")
        return bundles


__all__ = ["AdvisorIntentPlanner", "AdvisorPlanError"]
