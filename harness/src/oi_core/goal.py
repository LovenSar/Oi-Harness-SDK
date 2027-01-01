"""场景无关的 SDK Goal 控制器。

Goal 只保存跨 beat 的策略快照，不复制 TaskDriver 的 SQLite 任务表，也不保存
runtime 或工具原始输出。每个 beat 都由适配器重新装配一个 runtime。
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import time
import inspect
from typing import Any, Callable, Mapping, Protocol, Sequence, runtime_checkable

from .context import summary_engineer_evidence
from .context_handoff import ContextHandoff
from .engineer_envelope import BinaryGrade, EngineerTaskEnvelope
from .handoff_confirmation import HandoffConfirmation
from .handoff_rollback import HandoffRollbackCheckpoint
from .intent_contract import IntentSlice


_ALLOWED_STATUSES = frozenset({
    "running",
    "completed",
    "paused",
    "waiting_approval",
    "needs_reconciliation",
    "recovery_required",
    "failed",
    "cancelled",
    "deadline",
    "budget_exhausted",
})
_TERMINAL_STATUSES = frozenset({
    "completed", "failed", "cancelled", "deadline", "budget_exhausted",
})
_PAUSE_STATUSES = frozenset({
    "paused", "waiting_approval", "needs_reconciliation", "recovery_required",
})
_HANDOFF_CONFIRMABLE_STATUSES = frozenset({
    "running", "paused", "needs_reconciliation", "recovery_required",
})
_MAX_EVIDENCE_REFS = 64
_MAX_EVIDENCE_REF_LENGTH = 1024
_MAX_CLASSIFICATION_LENGTH = 64
_CONTEXT_TEXT_FIELDS = (
    "objective", "acceptance", "phase", "next_action", "checkpoint_ref",
)
_ADVISOR_ENGINEER_HANDOFF_PREFIX = "[ADVISOR ENGINEER HANDOFF] "
_GOAL_STATE_FIELDS = frozenset({
    "status", "goal_id", "objective", "acceptance", "phase", "next_action",
    "beat_count", "progress_revision", "stagnation_count", "failure_count",
    "evidence_refs", "checkpoint_ref", "last_verified_at", "reason",
    "failure_classification", "revision",
    "intent_hash", "envelope_hash", "handoff_id", "context_handoff",
    "handoff_confirmed", "handoff_confirmation_sha256",
    "handoff_rollback",
    "task_id", "task_generation", "last_grade",
})
_PREVIOUS_GOAL_STATE_FIELDS = _GOAL_STATE_FIELDS - {"handoff_rollback"}
_PREVIOUS_CONFIRMATION_GOAL_STATE_FIELDS = (
    _PREVIOUS_GOAL_STATE_FIELDS - {"handoff_confirmation_sha256"}
)
_LEGACY_GOAL_STATE_FIELDS = (
    _PREVIOUS_CONFIRMATION_GOAL_STATE_FIELDS - {"failure_classification"}
)
_LEGACY_FAILURE_GOAL_STATE_FIELDS = (
    _PREVIOUS_GOAL_STATE_FIELDS - {"failure_classification"}
)
_CONFIRMATION_FAILURE_REASONS = frozenset({
    "handoff_confirmation_response_missing",
    "handoff_confirmation_tools_forbidden",
    "handoff_confirmation_invalid",
    "handoff_confirmation_contract_missing",
    "handoff_confirmation_contract_mismatch",
    "handoff_confirmation_binding_mismatch",
    "handoff confirmation binding mismatch",
})
_PENDING_TASK_COMMIT_FIELDS = frozenset({
    "task_id", "generation", "task_status", "checkpoint_ref", "desired_state",
})
_PENDING_TASK_START_FIELDS = frozenset({
    "task_id", "generation", "checkpoint_ref", "reason",
})
_PENDING_TASK_START_REASON = "runtime_start_intent"
_PENDING_TASK_STATUSES = frozenset({
    "running", "waiting_approval", "needs_reconciliation",
    "completed", "cancelled", "failed",
})


class GoalStateRevisionConflictError(RuntimeError):
    """拒绝用旧内存快照覆盖磁盘上的新代次。"""


@dataclass(frozen=True)
class GoalContractBundle:
    """顾问为一个工程师闭环绑定的最小契约集合。"""

    intent_slice: IntentSlice
    engineer_envelope: EngineerTaskEnvelope
    context_handoff: ContextHandoff | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.intent_slice, IntentSlice):
            raise TypeError("intent_slice must be an IntentSlice")
        if not isinstance(self.engineer_envelope, EngineerTaskEnvelope):
            raise TypeError("engineer_envelope must be an EngineerTaskEnvelope")
        envelope = self.engineer_envelope
        intent = self.intent_slice
        if envelope.goal_id != intent.parent_goal_id:
            raise ValueError("engineer envelope goal_id must match intent parent_goal_id")
        if envelope.generation != intent.generation:
            raise ValueError("engineer envelope generation must match intent generation")
        if envelope.intent_slice.intent_hash != intent.intent_hash:
            raise ValueError("engineer envelope must bind the bundle intent hash")
        if self.context_handoff is not None:
            if not isinstance(self.context_handoff, ContextHandoff):
                raise TypeError("context_handoff must be a ContextHandoff or None")
            if self.context_handoff.sparse_intent_hash != intent.intent_hash:
                raise ValueError("context handoff must bind the active intent hash")
            if self.context_handoff.source_generation != intent.generation:
                raise ValueError("context handoff source_generation must match intent generation")
            context_digest_text = self.context_handoff.context_digest_text
            if context_digest_text.startswith(_ADVISOR_ENGINEER_HANDOFF_PREFIX):
                manifest_text = context_digest_text[
                    len(_ADVISOR_ENGINEER_HANDOFF_PREFIX):]
                try:
                    manifest = json.loads(manifest_text)
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        "advisor engineer handoff manifest must be valid JSON"
                    ) from exc
                if not isinstance(manifest, dict):
                    raise ValueError(
                        "advisor engineer handoff manifest must be a JSON object"
                    )
                if "envelope_hash" not in manifest:
                    raise ValueError(
                        "advisor engineer handoff manifest is missing envelope_hash"
                    )
                if manifest["envelope_hash"] != envelope.envelope_hash:
                    raise ValueError(
                        "advisor engineer handoff manifest envelope_hash does not match"
                    )

    @property
    def intent_hash(self) -> str:
        return self.intent_slice.intent_hash

    @property
    def envelope_hash(self) -> str:
        return self.engineer_envelope.envelope_hash

    @property
    def handoff_id(self) -> str:
        return "" if self.context_handoff is None else self.context_handoff.handoff_id

    def to_dict(self) -> dict[str, Any]:
        """Return the complete canonical bundle for trusted persistence.

        This is intentionally separate from :meth:`engineer_projection`.
        The latter is a sparse view for an engineer or UI, while this payload
        retains the parent intent and handoff hashes needed to re-bind a
        proposal after a process restart.
        """
        return {
            "intent_slice": self.intent_slice.to_dict(),
            "engineer_envelope": self.engineer_envelope.to_dict(),
            "context_handoff": (
                None if self.context_handoff is None
                else self.context_handoff.to_dict()
            ),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "GoalContractBundle":
        """Rebuild a bundle only from its complete canonical contract."""
        if not isinstance(value, Mapping):
            raise ValueError("goal contract bundle must be an object")
        if set(value) != {"intent_slice", "engineer_envelope", "context_handoff"}:
            raise ValueError("goal contract bundle fields do not match its contract")
        intent = IntentSlice.from_dict(value["intent_slice"])
        envelope = EngineerTaskEnvelope.from_dict(value["engineer_envelope"])
        handoff_value = value["context_handoff"]
        handoff = (
            None if handoff_value is None
            else ContextHandoff.from_persisted_dict(handoff_value)
        )
        return cls(intent, envelope, handoff)

    def engineer_projection(self) -> dict[str, Any]:
        """只返回当前闭环的稀疏授权和验收边界。"""
        envelope = self.engineer_envelope
        payload: dict[str, Any] = {
            "task_id": envelope.task_id,
            "goal_id": envelope.goal_id,
            "generation": envelope.generation,
            "schema_version": envelope.schema_version,
            "intent": envelope.intent_slice.sparse_projection(),
            "tool_allowlist": list(envelope.tool_allowlist),
            "path_allowlist": list(envelope.path_allowlist),
            "acceptance_rubric": [
                {
                    "rubric_id": item.rubric_id,
                    "rubric_version": item.rubric_version,
                    "pass_condition": item.pass_condition,
                    "required_evidence": list(item.required_evidence),
                }
                for item in envelope.acceptance_rubric
            ],
            "required_evidence": list(envelope.required_evidence),
            "report_schema": envelope.report_schema,
            "envelope_hash": envelope.envelope_hash,
        }
        if envelope.prompt_profile is not None:
            payload["prompt_profile"] = envelope.prompt_profile.to_dict()
        if self.context_handoff is not None:
            handoff = self.context_handoff
            retained_evidence = summary_engineer_evidence(
                handoff.context_digest_text,
                allowed_tools=envelope.tool_allowlist,
                allowed_paths=envelope.path_allowlist,
            )
            engineer_context_payload = {
                "intent_hash": self.intent_slice.intent_hash,
                "generation": self.intent_slice.generation,
                "step_id": self.intent_slice.step_id,
                "checkpoint_ref": self.intent_slice.checkpoint_ref,
                "next_action": self.intent_slice.next_action,
                "source_context_digest_sha256": handoff.context_digest_sha256,
                "retained_tool_names": retained_evidence["tool_names"],
                "retained_authorized_paths": retained_evidence["authorized_paths"],
                "retained_tool_result_digests": (
                    retained_evidence["tool_result_digests"]
                ),
            }
            engineer_context_digest_text = (
                "[ENGINEER CONTEXT HANDOFF] "
                + json.dumps(
                    engineer_context_payload,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
            payload["handoff"] = {
                "handoff_id": handoff.handoff_id,
                "source_provider": handoff.source_provider,
                "source_model_id": handoff.source_model_id,
                "target_provider": handoff.target_provider,
                "target_model_id": handoff.target_model_id,
                "source_generation": handoff.source_generation,
                "sparse_intent_hash": handoff.sparse_intent_hash,
                "context_digest_sha256": handoff.context_digest_sha256,
                "source_context_digest_sha256": handoff.context_digest_sha256,
                "engineer_context_digest_text": engineer_context_digest_text,
                "engineer_context_digest_sha256": hashlib.sha256(
                    engineer_context_digest_text.encode("utf-8")
                ).hexdigest(),
                "engineer_context_digest_chars": len(engineer_context_digest_text),
                "handoff_mode": handoff.handoff_mode,
                "cached_input_tokens": handoff.cached_input_tokens,
                "uncached_input_tokens": handoff.uncached_input_tokens,
                "context_window_tokens": handoff.context_window_tokens,
                "observed_ratio": handoff.observed_ratio,
                "threshold_ratio": handoff.threshold_ratio,
            }
        return payload


_MAX_BUNDLE_SET_SIZE = 8


@dataclass(frozen=True)
class GoalContractBundleSet:
    """Immutable ordered collection of advisor-approved engineer bundles.

    This is a contract container only. Execution, grading and persistence
    remain owned by the existing Goal and task layers.
    """

    bundles: tuple[GoalContractBundle, ...]
    schema_version: int = 1
    bundle_set_hash: str = ""

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise ValueError("unsupported GoalContractBundleSet schema_version")
        if (not isinstance(self.bundles, tuple)
                or not 0 < len(self.bundles) <= _MAX_BUNDLE_SET_SIZE):
            raise ValueError(
                f"bundles must be a non-empty tuple of at most {_MAX_BUNDLE_SET_SIZE} items"
            )
        for bundle in self.bundles:
            if not isinstance(bundle, GoalContractBundle):
                raise TypeError("bundles must contain GoalContractBundle values")
        first = self.bundles[0].intent_slice
        seen: dict[str, set[str]] = {
            "task_id": set(), "step_id": set(),
            "intent_hash": set(), "envelope_hash": set(),
        }
        for bundle in self.bundles:
            intent = bundle.intent_slice
            if (intent.parent_goal_id != first.parent_goal_id
                    or intent.generation != first.generation
                    or intent.parent_intent_hash != first.parent_intent_hash):
                raise ValueError(
                    "all bundles must share goal, generation and parent intent hash"
                )
            values = {
                "task_id": bundle.engineer_envelope.task_id,
                "step_id": intent.step_id,
                "intent_hash": bundle.intent_hash,
                "envelope_hash": bundle.envelope_hash,
            }
            for name, value in values.items():
                if value in seen[name]:
                    raise ValueError(f"duplicate bundle {name}: {value}")
                seen[name].add(value)
        computed = self._compute_hash()
        if not isinstance(self.bundle_set_hash, str):
            raise ValueError("bundle_set_hash must be text")
        if self.bundle_set_hash:
            if (len(self.bundle_set_hash) != 64
                    or any(char not in "0123456789abcdef"
                           for char in self.bundle_set_hash)
                    or self.bundle_set_hash != computed):
                raise ValueError("bundle_set_hash does not match bundles")
        else:
            object.__setattr__(self, "bundle_set_hash", computed)

    def _compute_hash(self) -> str:
        payload = {
            "schema_version": self.schema_version,
            "bundles": [bundle.to_dict() for bundle in self.bundles],
        }
        canonical = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "bundles": [bundle.to_dict() for bundle in self.bundles],
            "bundle_set_hash": self.bundle_set_hash,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "GoalContractBundleSet":
        if not isinstance(value, Mapping):
            raise ValueError("GoalContractBundleSet must be an object")
        if set(value) != {"schema_version", "bundles", "bundle_set_hash"}:
            raise ValueError("GoalContractBundleSet fields do not match its contract")
        raw_bundles = value["bundles"]
        if not isinstance(raw_bundles, list):
            raise ValueError("GoalContractBundleSet bundles must be a list")
        bundles = tuple(GoalContractBundle.from_dict(item) for item in raw_bundles)
        return cls(
            bundles=bundles,
            schema_version=value["schema_version"],
            bundle_set_hash=value["bundle_set_hash"],
        )

    def for_task(self, task_id: str) -> GoalContractBundle:
        for bundle in self.bundles:
            if bundle.engineer_envelope.task_id == task_id:
                return bundle
        raise KeyError(task_id)


@contextmanager
def _sidecar_lock(lock_path: Path):
    """在同目录 sidecar 文件上持有跨进程互斥锁。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _refs(value: Sequence[str] | None) -> tuple[str, ...]:
    """把证据引用固定成可持久化的 tuple。"""
    if value is None:
        return ()
    if isinstance(value, (str, bytes)):
        raise TypeError("evidence_refs must be a sequence of strings")
    result = tuple(value)
    if len(result) > _MAX_EVIDENCE_REFS:
        raise ValueError(
            f"evidence_refs must contain at most {_MAX_EVIDENCE_REFS} items"
        )
    if any(not isinstance(item, str) for item in result):
        raise TypeError("evidence_refs must contain strings")
    if any(not item.strip() for item in result):
        raise ValueError("evidence_refs must contain non-empty strings")
    if any(len(item) > _MAX_EVIDENCE_REF_LENGTH for item in result):
        raise ValueError(
            "evidence_refs items must be at most "
            f"{_MAX_EVIDENCE_REF_LENGTH} characters"
        )
    return result


def _check_counter(name: str, value: Any) -> None:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")


def _optional_digest(name: str, value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be text")
    if value and (len(value) != 64
                  or any(char not in "0123456789abcdef" for char in value)):
        raise ValueError(f"{name} must be a lowercase SHA-256 digest or empty")
    return value


@dataclass
class GoalSpec:
    """一个 Goal 的稳定目标和 beat 级限制。"""

    goal_id: str
    objective: str
    acceptance: str
    max_beats: int = 100
    max_failures: int = 3
    stagnation_limit: int = 4
    deadline: float | None = None
    max_tokens: int | None = None
    context_char_limit: int = 12000
    intent_hash: str = ""
    envelope_hash: str = ""
    handoff_id: str = ""
    contract_bundle: GoalContractBundle | None = None

    def __post_init__(self) -> None:
        for name in ("goal_id", "objective", "acceptance"):
            if not isinstance(getattr(self, name), str):
                raise TypeError(f"{name} must be a string")
            if not getattr(self, name).strip():
                raise ValueError(f"{name} must be non-empty")
        for name in ("max_beats", "max_failures", "stagnation_limit"):
            _check_counter(name, getattr(self, name))
        if self.max_tokens is not None:
            _check_counter("max_tokens", self.max_tokens)
        _check_counter("context_char_limit", self.context_char_limit)
        if self.context_char_limit == 0:
            raise ValueError("context_char_limit must be positive")
        _optional_digest("intent_hash", self.intent_hash)
        _optional_digest("envelope_hash", self.envelope_hash)
        if not isinstance(self.handoff_id, str):
            raise TypeError("handoff_id must be text")
        if self.contract_bundle is not None:
            if not isinstance(self.contract_bundle, GoalContractBundle):
                raise TypeError("contract_bundle must be a GoalContractBundle or None")
            if self.contract_bundle.intent_slice.parent_goal_id != self.goal_id:
                raise ValueError("contract bundle must bind the GoalSpec goal_id")
            if self.intent_hash and self.intent_hash != self.contract_bundle.intent_hash:
                raise ValueError("intent_hash does not match contract_bundle")
            if self.envelope_hash and self.envelope_hash != self.contract_bundle.envelope_hash:
                raise ValueError("envelope_hash does not match contract_bundle")
            if self.handoff_id and self.handoff_id != self.contract_bundle.handoff_id:
                raise ValueError("handoff_id does not match contract_bundle")
            self.intent_hash = self.contract_bundle.intent_hash
            self.envelope_hash = self.contract_bundle.envelope_hash
            self.handoff_id = self.contract_bundle.handoff_id
        if self.deadline is not None:
            if (isinstance(self.deadline, bool)
                    or not isinstance(self.deadline, (int, float))
                    or not math.isfinite(float(self.deadline))):
                raise ValueError("deadline must be a finite timestamp or None")


@dataclass
class GoalState:
    """Goal 的受限持久化快照，不包含 runtime 或原始工具输出。"""

    status: str
    goal_id: str
    objective: str
    acceptance: str
    phase: str = ""
    next_action: str = ""
    beat_count: int = 0
    progress_revision: int = 0
    stagnation_count: int = 0
    failure_count: int = 0
    evidence_refs: tuple[str, ...] = ()
    checkpoint_ref: str = ""
    last_verified_at: float | None = None
    reason: str = ""
    failure_classification: str = ""
    revision: int = 0
    intent_hash: str = ""
    envelope_hash: str = ""
    handoff_id: str = ""
    context_handoff: ContextHandoff | None = None
    handoff_confirmed: bool = False
    handoff_confirmation_sha256: str = ""
    handoff_rollback: HandoffRollbackCheckpoint | None = None
    task_id: str = ""
    task_generation: int | None = None
    last_grade: BinaryGrade | None = None
    pending_task_start: dict[str, Any] | None = None
    pending_task_commit: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.status not in _ALLOWED_STATUSES:
            raise ValueError(f"unsupported goal status: {self.status!r}")
        for name in (
            "goal_id", "objective", "acceptance", "phase", "next_action",
            "checkpoint_ref", "reason",
        ):
            if not isinstance(getattr(self, name), str):
                raise TypeError(f"{name} must be a string")
        self.failure_classification = _normalize_failure_classification(
            self.failure_classification)
        self.evidence_refs = _refs(self.evidence_refs)
        for name in (
            "beat_count", "progress_revision", "stagnation_count", "failure_count",
            "revision",
        ):
            _check_counter(name, getattr(self, name))
        if self.last_verified_at is not None:
            if (isinstance(self.last_verified_at, bool)
                    or not isinstance(self.last_verified_at, (int, float))
                    or not math.isfinite(float(self.last_verified_at))):
                raise ValueError("last_verified_at must be a finite timestamp or None")
        _optional_digest("intent_hash", self.intent_hash)
        _optional_digest("envelope_hash", self.envelope_hash)
        if not isinstance(self.handoff_id, str):
            raise TypeError("handoff_id must be text")
        if type(self.handoff_confirmed) is not bool:
            raise TypeError("handoff_confirmed must be boolean")
        _optional_digest(
            "handoff_confirmation_sha256", self.handoff_confirmation_sha256)
        if self.handoff_confirmed != bool(
                self.handoff_confirmation_sha256):
            raise ValueError(
                "handoff_confirmed and handoff_confirmation_sha256 "
                "must agree")
        if (self.context_handoff is not None
                and not isinstance(self.context_handoff, ContextHandoff)):
            raise TypeError("context_handoff must be a ContextHandoff or None")
        if (self.handoff_rollback is not None
                and not isinstance(
                    self.handoff_rollback, HandoffRollbackCheckpoint)):
            raise TypeError(
                "handoff_rollback must be a HandoffRollbackCheckpoint or None"
            )
        if self.handoff_rollback is not None:
            if self.handoff_confirmed:
                raise ValueError(
                    "confirmed handoff cannot retain a rollback checkpoint"
                )
            if (self.context_handoff is None
                    or self.handoff_rollback.for_handoff_id != self.handoff_id
                    or self.handoff_id != self.context_handoff.handoff_id):
                raise ValueError(
                    "handoff_rollback must bind the current pending handoff"
                )
            if (self.handoff_rollback.intent_hash != self.intent_hash
                    or self.handoff_rollback.envelope_hash
                    != self.envelope_hash):
                raise ValueError(
                    "handoff_rollback must bind the current intent and envelope"
                )
            prior = self.handoff_rollback.context_handoff
            if not self.handoff_rollback.handoff_confirmed:
                raise ValueError(
                    "handoff_rollback must hold a confirmed handoff"
                )
            if prior.sparse_intent_hash != self.intent_hash:
                raise ValueError(
                    "handoff_rollback prior handoff must bind the current intent"
                )
            if prior.handoff_id != self.handoff_rollback.handoff_id:
                raise ValueError(
                    "handoff_rollback handoff_id must match prior handoff"
                )
            if prior.handoff_id == self.context_handoff.handoff_id:
                raise ValueError(
                    "handoff_rollback must refer to a different handoff"
                )
        if not isinstance(self.task_id, str):
            raise TypeError("task_id must be text")
        if self.task_generation is not None and (
                type(self.task_generation) is not int or self.task_generation < 1):
            raise ValueError("task_generation must be a positive integer or None")
        if bool(self.task_id) != (self.task_generation is not None):
            raise ValueError("task_id and task_generation must be bound together")
        if self.last_grade is not None and not isinstance(self.last_grade, BinaryGrade):
            raise TypeError("last_grade must be a BinaryGrade or None")
        if self.last_grade is not None:
            _refs(self.last_grade.evidence_refs)
            for score in self.last_grade.item_scores:
                _refs(score.evidence_refs)
        self.pending_task_start = _normalize_pending_task_start(
            self.pending_task_start
        )
        self.pending_task_commit = _normalize_pending_task_commit(
            self.pending_task_commit
        )

    def to_dict(self) -> dict[str, Any]:
        """只导出受限快照字段，避免把 raw output 写入状态文件。"""
        payload = {
            "status": self.status,
            "goal_id": self.goal_id,
            "objective": self.objective,
            "acceptance": self.acceptance,
            "phase": self.phase,
            "next_action": self.next_action,
            "beat_count": self.beat_count,
            "progress_revision": self.progress_revision,
            "stagnation_count": self.stagnation_count,
            "failure_count": self.failure_count,
            "evidence_refs": list(self.evidence_refs),
            "checkpoint_ref": self.checkpoint_ref,
            "last_verified_at": self.last_verified_at,
            "reason": self.reason,
            "failure_classification": self.failure_classification,
            "revision": self.revision,
            "intent_hash": self.intent_hash,
            "envelope_hash": self.envelope_hash,
            "handoff_id": self.handoff_id,
            "context_handoff": (
                None if self.context_handoff is None
                else self.context_handoff.to_dict()
            ),
            "handoff_confirmed": self.handoff_confirmed,
            "handoff_confirmation_sha256": self.handoff_confirmation_sha256,
            "task_id": self.task_id,
            "task_generation": self.task_generation,
            "last_grade": None if self.last_grade is None else self.last_grade.to_dict(),
        }
        if self.pending_task_start is not None:
            pending = _normalize_pending_task_start(self.pending_task_start)
            if pending is None:
                raise RuntimeError("pending_task_start normalization lost a value")
            payload["pending_task_start"] = {
                "task_id": pending["task_id"],
                "generation": pending["generation"],
                "checkpoint_ref": pending["checkpoint_ref"],
                "reason": pending["reason"],
            }
        if self.pending_task_commit is not None:
            pending = _normalize_pending_task_commit(self.pending_task_commit)
            if pending is None:
                raise RuntimeError("pending_task_commit normalization lost a value")
            payload["pending_task_commit"] = {
                "task_id": pending["task_id"],
                "generation": pending["generation"],
                "task_status": pending["task_status"],
                "checkpoint_ref": pending["checkpoint_ref"],
                "desired_state": pending["desired_state"],
            }
        if self.handoff_rollback is not None:
            payload["handoff_rollback"] = self.handoff_rollback.to_dict()
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "GoalState":
        """严格恢复快照，格式不完整或夹带未知字段都视为损坏。"""
        if not isinstance(payload, Mapping):
            raise ValueError("state payload must be an object")
        required_fields = {
            "status", "goal_id", "objective", "acceptance", "phase", "next_action",
            "beat_count", "progress_revision", "stagnation_count", "failure_count",
            "evidence_refs", "checkpoint_ref", "last_verified_at", "reason",
        }
        allowed_fields = required_fields | {
            "failure_classification", "revision", "intent_hash", "envelope_hash",
            "handoff_id",
            "context_handoff",
            "handoff_confirmed",
            "handoff_confirmation_sha256",
            "handoff_rollback",
            "task_id", "task_generation",
            "last_grade",
            "pending_task_start",
            "pending_task_commit",
        }
        if (not required_fields.issubset(payload)
                or not set(payload).issubset(allowed_fields)):
            raise ValueError("state fields do not match GoalState")
        handoff_confirmed = payload.get("handoff_confirmed", False)
        phase = payload["phase"]
        next_action = payload["next_action"]
        if ("handoff_confirmation_sha256" not in payload
                and handoff_confirmed is True):
            # Older snapshots could persist a boolean without a response
            # contract digest. Keep them readable, but require a fresh
            # response-level confirmation instead of trusting the legacy bit.
            handoff_confirmed = False
            if payload.get("context_handoff") is not None:
                phase = "context_handoff"
                next_action = "recover"
        return cls(
            status=payload["status"],
            goal_id=payload["goal_id"],
            objective=payload["objective"],
            acceptance=payload["acceptance"],
            phase=phase,
            next_action=next_action,
            beat_count=payload["beat_count"],
            progress_revision=payload["progress_revision"],
            stagnation_count=payload["stagnation_count"],
            failure_count=payload["failure_count"],
            evidence_refs=payload["evidence_refs"],
            checkpoint_ref=payload["checkpoint_ref"],
            last_verified_at=payload["last_verified_at"],
            reason=payload["reason"],
            failure_classification=payload.get("failure_classification", ""),
            revision=payload.get("revision", 0),
            intent_hash=payload.get("intent_hash", ""),
            envelope_hash=payload.get("envelope_hash", ""),
            handoff_id=payload.get("handoff_id", ""),
            context_handoff=(
                None if payload.get("context_handoff") is None
                else ContextHandoff.from_persisted_dict(payload["context_handoff"])
            ),
            handoff_confirmed=handoff_confirmed,
            handoff_confirmation_sha256=payload.get(
                "handoff_confirmation_sha256", ""),
            handoff_rollback=(
                None if payload.get("handoff_rollback") is None
                else HandoffRollbackCheckpoint.from_dict(
                    payload["handoff_rollback"])
            ),
            task_id=payload.get("task_id", ""),
            task_generation=payload.get("task_generation"),
            last_grade=(None if payload.get("last_grade") is None
                        else BinaryGrade.from_dict(payload["last_grade"])),
            pending_task_start=payload.get("pending_task_start"),
            pending_task_commit=payload.get("pending_task_commit"),
        )


def _normalize_pending_task_start(value: Any) -> dict[str, Any] | None:
    """严格规范 runtime 启动前意图，只允许安全绑定字段。"""
    if value is None:
        return None
    if not isinstance(value, Mapping) or set(value) != _PENDING_TASK_START_FIELDS:
        raise ValueError("pending_task_start fields do not match its contract")
    task_id = value["task_id"]
    generation = value["generation"]
    checkpoint_ref = value["checkpoint_ref"]
    reason = value["reason"]
    if (not isinstance(task_id, str) or not task_id.strip()
            or len(task_id) > 256
            or any(char.isspace() for char in task_id)):
        raise ValueError("pending task start task_id must be non-empty whitespace-free text")
    if type(generation) is not int or generation < 1:
        raise ValueError("pending task start generation must be a positive integer")
    if (not isinstance(checkpoint_ref, str)
            or len(checkpoint_ref) > _MAX_EVIDENCE_REF_LENGTH):
        raise ValueError("pending task start checkpoint_ref must be bounded text")
    if reason != _PENDING_TASK_START_REASON:
        raise ValueError("pending task start reason is not safe")
    return {
        "task_id": task_id,
        "generation": generation,
        "checkpoint_ref": checkpoint_ref,
        "reason": reason,
    }


def _normalize_pending_task_commit(value: Any) -> dict[str, Any] | None:
    """严格规范跨介质任务提交意图，只允许受限 Goal 快照。"""
    if value is None:
        return None
    if not isinstance(value, Mapping) or set(value) != _PENDING_TASK_COMMIT_FIELDS:
        raise ValueError("pending_task_commit fields do not match its contract")
    task_id = value["task_id"]
    generation = value["generation"]
    task_status = value["task_status"]
    checkpoint_ref = value["checkpoint_ref"]
    desired_payload = value["desired_state"]
    if (not isinstance(task_id, str) or not task_id.strip()
            or len(task_id) > 256
            or any(char.isspace() for char in task_id)):
        raise ValueError("pending task_id must be non-empty whitespace-free text")
    if type(generation) is not int or generation < 1:
        raise ValueError("pending generation must be a positive integer")
    if (type(task_status) is not str
            or task_status not in _PENDING_TASK_STATUSES):
        raise ValueError("pending task_status is not supported")
    if not isinstance(checkpoint_ref, str) or len(checkpoint_ref) > _MAX_EVIDENCE_REF_LENGTH:
        raise ValueError("pending checkpoint_ref must be bounded text")
    if (not isinstance(desired_payload, Mapping)
            or set(desired_payload) not in {
                _GOAL_STATE_FIELDS, _PREVIOUS_GOAL_STATE_FIELDS,
                    _PREVIOUS_CONFIRMATION_GOAL_STATE_FIELDS,
                    _LEGACY_GOAL_STATE_FIELDS,
                    _LEGACY_FAILURE_GOAL_STATE_FIELDS}):
        raise ValueError("pending desired_state must be a complete GoalState snapshot")
    if "pending_task_commit" in desired_payload:
        raise ValueError("pending desired_state cannot contain pending_task_commit")
    if "pending_task_start" in desired_payload:
        raise ValueError("pending desired_state cannot contain pending_task_start")
    desired_state = GoalState.from_dict(desired_payload)
    if (desired_state.task_id != task_id
            or desired_state.task_generation != generation
            or desired_state.checkpoint_ref != checkpoint_ref):
        raise ValueError("pending task binding does not match desired_state")
    return {
        "task_id": task_id,
        "generation": generation,
        "task_status": task_status,
        "checkpoint_ref": checkpoint_ref,
        "desired_state": desired_state.to_dict(),
    }


def _normalize_failure_classification(value: Any) -> str:
    """Validate one bounded uppercase classification identifier."""
    if not isinstance(value, str):
        raise TypeError("failure_classification must be a string")
    if not value:
        return value
    if (len(value) > _MAX_CLASSIFICATION_LENGTH
            or not value[0].isascii()
            or not value[0].isupper()
            or any(not char.isascii()
                   or not (char.isupper() or char.isdigit() or char == "_")
                   for char in value)):
        raise ValueError("failure_classification must be a bounded uppercase identifier")
    return value


@dataclass
class GoalDecision:
    """适配器对一个 beat 的受限决策。"""

    stop: bool
    status: str
    reason: str = ""
    phase: str = ""
    next_action: str = ""
    progress: bool = False
    verified: bool = False
    evidence_refs: tuple[str, ...] = ()
    checkpoint_ref: str = ""
    failure: bool = False
    binary_grade: BinaryGrade | None = None
    failure_classification: str = ""
    handoff_confirmation: HandoffConfirmation | None = None

    def __post_init__(self) -> None:
        self.evidence_refs = _refs(self.evidence_refs)
        if self.binary_grade is not None and not isinstance(self.binary_grade, BinaryGrade):
            raise TypeError("binary_grade must be a BinaryGrade or None")
        if (self.handoff_confirmation is not None
                and not isinstance(
                    self.handoff_confirmation, HandoffConfirmation)):
            raise TypeError(
                "handoff_confirmation must be a HandoffConfirmation or None"
            )
        self.failure_classification = _normalize_failure_classification(
            self.failure_classification)


@runtime_checkable
class GoalAdapter(Protocol):
    """Goal 领域适配器协议；每次 build_runtime 只应代表一个 beat。"""

    def build_runtime(self, *, cancel_event: Any = None,
                      goal_context: str | None = None,
                      engineer_context: str | None = None,
                      handoff_confirmation_required: bool = False) -> Any:
        ...

    def handle_result(self, result: Any) -> GoalDecision:
        ...

    def handle_skip(self) -> GoalDecision:
        ...


class GoalController:
    """在受限状态快照上驱动跨 beat Goal。"""

    def __init__(self, store_path: str | os.PathLike[str], spec: GoalSpec,
                 adapter: GoalAdapter, cancel_event: Any = None,
                 clock: Callable[[], float] = time.time) -> None:
        if not isinstance(spec, GoalSpec):
            raise TypeError("spec must be a GoalSpec")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self.store_path = Path(store_path)
        self.state_path = self.store_path
        self.spec = spec
        self.adapter = adapter
        self.cancel_event = cancel_event
        self.clock = clock
        self._state: GoalState | None = None
        self._cancel_callback_done = False
        self._handoff_failed = False
        self._handoff_triggered = False
        self._handoff_repeat_blocked = False
        self._active_runtime: Any | None = None
        self._handoff_confirmed_during_runtime = False

    @property
    def contract_bundle(self) -> GoalContractBundle | None:
        """返回已校验的当前工程师闭环契约。"""
        return self.spec.contract_bundle

    def engineer_context(self) -> str:
        """返回仅供显式支持该参数的工程师适配器使用的稀疏上下文。"""
        bundle = self.contract_bundle
        if bundle is None:
            raise ValueError("engineer context requires a contract_bundle")
        encoded = self._encode_context(bundle.engineer_projection())
        if len(encoded) > self.spec.context_char_limit:
            raise ValueError("engineer context exceeds context_char_limit")
        return encoded

    @staticmethod
    def _accepts_keyword(adapter: Any, name: str) -> bool:
        try:
            signature = inspect.signature(adapter.build_runtime)
        except (TypeError, ValueError):
            return False
        parameter = signature.parameters.get(name)
        if parameter is not None:
            return parameter.kind in {
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            }
        return any(
            item.kind is inspect.Parameter.VAR_KEYWORD
            for item in signature.parameters.values()
        )

    def _active_compaction_digest(self, source_digest: str) -> str:
        """按事件哈希提取当前Runtime的有界摘要，不读取完整历史。"""
        if (not isinstance(source_digest, str) or len(source_digest) != 64 or
                any(char not in "0123456789abcdef" for char in source_digest)):
            return ""
        runtime = self._active_runtime
        messages = getattr(runtime, "messages", ()) if runtime is not None else ()
        if not isinstance(messages, Sequence):
            return ""
        for message in reversed(messages):
            if not isinstance(message, Mapping):
                continue
            content = message.get("content")
            if (message.get("role") != "user" or
                    not isinstance(content, str) or
                    not content.startswith("[COMPACTED CONTEXT]") or
                    hashlib.sha256(content.encode("utf-8")).hexdigest()
                    != source_digest):
                continue
            if len(content) <= 4096:
                return content
            suffix = "\n[TRUNCATED]"
            limit = 4096 - len(suffix)
            cut = content.rfind("\n", 0, limit)
            if cut <= len("[COMPACTED CONTEXT]"):
                cut = limit
            return content[:cut] + suffix
        return ""

    def _new_state(self) -> GoalState:
        pending_handoff = (
            self.contract_bundle is not None
            and self.contract_bundle.context_handoff is not None
        )
        return GoalState(
            status="running",
            goal_id=self.spec.goal_id,
            objective=self.spec.objective,
            acceptance=self.spec.acceptance,
            phase="context_handoff" if pending_handoff else "",
            next_action="takeover" if pending_handoff else "",
            intent_hash=self.spec.intent_hash,
            envelope_hash=self.spec.envelope_hash,
            handoff_id=self.spec.handoff_id,
            context_handoff=(
                None if self.contract_bundle is None
                else self.contract_bundle.context_handoff
            ),
        )

    def _lock_path(self) -> Path:
        return self.state_path.with_name(self.state_path.name + ".lock")

    def _validate_state_contract(
            self, state: GoalState, *, source: str = "corrupt goal state",
            spec_error: str | None = None) -> None:
        """Apply the persisted-state contract checks to any recovery authority."""
        candidate_bundle = self.contract_bundle
        rebind_handoff = (
            state.context_handoff is not None
            and self.contract_bundle is not None
        )
        if state.context_handoff is not None and self.contract_bundle is not None:
            try:
                candidate_bundle = GoalContractBundle(
                    self.contract_bundle.intent_slice,
                    self.contract_bundle.engineer_envelope,
                    state.context_handoff,
                )
            except Exception as exc:
                raise ValueError(
                    f"{source}: context handoff does not match contract"
                ) from exc
        expected_handoff_id = (
            state.context_handoff.handoff_id
            if rebind_handoff and state.context_handoff is not None
            else self.spec.handoff_id
        )
        if (state.goal_id != self.spec.goal_id
                or state.objective != self.spec.objective
                or state.acceptance != self.spec.acceptance
                or (self.spec.intent_hash and state.intent_hash != self.spec.intent_hash)
                or (self.spec.envelope_hash and state.envelope_hash != self.spec.envelope_hash)
                or (self.spec.handoff_id and state.handoff_id != expected_handoff_id)):
            raise ValueError(spec_error or f"{source}: spec does not match snapshot")
        if state.last_grade is not None:
            try:
                self._validate_grade(state.last_grade)
            except Exception as exc:
                raise ValueError(
                    f"{source}: binary grade does not match contract"
                ) from exc
        if state.handoff_confirmed:
            handoff = (
                None if candidate_bundle is None
                else candidate_bundle.context_handoff
            )
            if state.context_handoff is None or handoff is None:
                raise ValueError(
                    f"{source}: confirmed handoff is missing its contract")
            try:
                expected_confirmation = HandoffConfirmation.for_contract(
                    handoff,
                    candidate_bundle.intent_slice,
                    candidate_bundle.engineer_envelope,
                ).confirmation_sha256
            except Exception as exc:
                raise ValueError(
                    f"{source}: handoff confirmation does not match contract"
                ) from exc
            if state.handoff_confirmation_sha256 != expected_confirmation:
                raise ValueError(
                    f"{source}: handoff confirmation does not match contract")
        if state.handoff_rollback is not None:
            rollback = state.handoff_rollback
            if candidate_bundle is None:
                raise ValueError(
                    f"{source}: rollback requires a contract bundle"
                )
            if not rollback.handoff_confirmed:
                raise ValueError(
                    f"{source}: rollback handoff must be confirmed"
                )
            prior = rollback.context_handoff
            try:
                GoalContractBundle(
                    candidate_bundle.intent_slice,
                    candidate_bundle.engineer_envelope,
                    prior,
                )
                expected_prior = HandoffConfirmation.for_contract(
                    prior,
                    candidate_bundle.intent_slice,
                    candidate_bundle.engineer_envelope,
                ).confirmation_sha256
            except Exception as exc:
                raise ValueError(
                    f"{source}: rollback handoff does not match contract"
                ) from exc
            if rollback.handoff_confirmation_sha256 != expected_prior:
                raise ValueError(
                    f"{source}: rollback confirmation does not match contract"
                )
        if candidate_bundle is not None and state.status == "completed":
            intent = candidate_bundle.intent_slice
            if not self._accepted_grade_verifies_intent(
                    intent, state.last_grade):
                raise ValueError(
                    f"{source}: completed requires an accepted binary grade"
                )
        if rebind_handoff and candidate_bundle is not None:
            self.spec.contract_bundle = candidate_bundle
            self.spec.handoff_id = expected_handoff_id

    def load_state(self) -> GoalState:
        """读取磁盘快照；文件不存在时返回新的 running 快照。"""
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        with _sidecar_lock(self._lock_path()):
            if not self.state_path.exists():
                if self._state is None:
                    self._state = self._new_state()
                return self._state
            try:
                with self.state_path.open("r", encoding="utf-8") as handle:
                    payload = json.load(handle)
                state = GoalState.from_dict(payload)
            except Exception as exc:
                raise ValueError(
                    f"corrupt goal state at {self.state_path}: {exc}"
                ) from exc
            self._validate_state_contract(state)
            self._state = state
            return state

    def resume(self) -> GoalState:
        """显式恢复最近一次原子快照。"""
        return self.load_state()

    def confirm_handoff(
            self, *, confirmation: HandoffConfirmation,
            persist: Callable[[Mapping[str, Any]], bool] | None = None,
    ) -> GoalState:
        """Persist a structured response acknowledgement for the current handoff."""
        return self._confirm_handoff_state(
            self.load_state(), confirmation, persist=persist,
        )

    def _confirm_handoff_state(
            self, state: GoalState,
            confirmation: HandoffConfirmation,
            *,
            persist: Callable[[Mapping[str, Any]], bool] | None = None,
    ) -> GoalState:
        if not isinstance(confirmation, HandoffConfirmation):
            raise TypeError("confirmation must be a HandoffConfirmation")
        bundle = self.contract_bundle
        handoff = None if bundle is None else bundle.context_handoff
        if handoff is None:
            raise ValueError("no pending context handoff")
        expected = HandoffConfirmation.for_contract(
            handoff, bundle.intent_slice, bundle.engineer_envelope)
        matches = confirmation.same_contract(expected)
        if persist is not None and not callable(persist):
            raise TypeError("handoff persistence callback must be callable")
        if state.handoff_confirmed:
            if (not matches
                    or state.handoff_confirmation_sha256
                    != expected.confirmation_sha256):
                raise ValueError("handoff confirmation binding mismatch")
            return state
        if state.status in _TERMINAL_STATUSES:
            raise ValueError(
                f"terminal goal state cannot confirm a handoff: {state.status}"
            )
        if (state.status not in _HANDOFF_CONFIRMABLE_STATUSES
                or state.phase != "context_handoff"
                or state.next_action not in {"takeover", "recover"}):
            raise ValueError(
                "goal state is not awaiting handoff confirmation"
            )
        if not matches:
            if persist is not None:
                # 有配对持久化回调时，错误绑定不得单方面改写侧车或 SQLite；
                # 保持两个介质原样，交由调用方重新读取权威绑定后重试。
                raise ValueError("handoff confirmation binding mismatch")
            state.status = "recovery_required"
            state.phase = "context_handoff"
            state.next_action = "recover"
            state.reason = "handoff confirmation binding mismatch"
            state.handoff_confirmed = False
            state.handoff_confirmation_sha256 = ""
            self._write_state()
            raise ValueError("handoff confirmation binding mismatch")
        candidate = GoalState.from_dict(state.to_dict())
        candidate.handoff_confirmed = True
        candidate.handoff_confirmation_sha256 = (
            expected.confirmation_sha256
        )
        candidate.handoff_rollback = None
        candidate.status = "running"
        candidate.phase = "takeover_confirmed"
        candidate.next_action = "continue"
        candidate.reason = ""
        candidate.failure_classification = ""
        if persist is None:
            self._state = candidate
            self._write_state()
            return self._require_state()
        candidate.revision = state.revision + 1
        try:
            committed = persist(candidate.to_dict())
        except Exception as exc:
            raise ValueError(
                "handoff confirmation persistence failed"
            ) from exc
        if not committed:
            raise ValueError("handoff confirmation persistence failed")
        # SQLite snapshot is the transactional authority. Only project the
        # confirmed sidecar after that paired commit succeeded.
        self._state = candidate
        self._replace_state_projection()
        return candidate

    def rollback_handoff(
            self, *,
            persist: Callable[[Mapping[str, Any]], bool] | None = None,
            state: GoalState | None = None,
    ) -> GoalState:
        """Restore the prior confirmed handoff after confirmation failure.

        Rollback only moves continuation fields back to the previously
        confirmed handoff. Counters, evidence, grades, revisions and task
        binding stay in the current GoalState. The candidate is paused so a
        caller must explicitly resume it and no model or tool runs implicitly.
        """
        if persist is not None and not callable(persist):
            raise TypeError("handoff rollback persistence callback must be callable")
        if state is not None:
            if not isinstance(state, GoalState):
                raise TypeError("handoff rollback state must be a GoalState")
            self._validate_state_contract(state, source="handoff rollback state")
        else:
            state = self.load_state()
        if state.handoff_confirmed:
            raise ValueError("confirmed handoff cannot be rolled back")
        if state.status in _TERMINAL_STATUSES:
            raise ValueError(
                f"terminal goal state cannot roll back a handoff: {state.status}"
            )
        if state.status not in {"needs_reconciliation", "recovery_required"}:
            raise ValueError("goal state is not awaiting handoff recovery")
        if (state.pending_task_start is not None
                or state.pending_task_commit is not None):
            raise ValueError("pending task commit blocks handoff rollback")
        if state.reason not in _CONFIRMATION_FAILURE_REASONS:
            raise ValueError("goal failure is not a handoff confirmation failure")
        if state.failure_classification not in {"", "FORMAT_ERROR"}:
            raise ValueError("failure classification cannot roll back a handoff")
        checkpoint = state.handoff_rollback
        if checkpoint is None:
            raise ValueError("no handoff rollback checkpoint")
        bundle = self.contract_bundle
        if bundle is None:
            raise ValueError("handoff rollback requires a contract bundle")
        if (state.context_handoff is None
                or state.handoff_id != state.context_handoff.handoff_id
                or checkpoint.for_handoff_id != state.handoff_id
                or checkpoint.intent_hash != state.intent_hash
                or checkpoint.envelope_hash != state.envelope_hash):
            raise ValueError(
                "handoff rollback checkpoint does not bind the current state"
            )
        prior = checkpoint.context_handoff
        if (not checkpoint.handoff_confirmed
                or prior is None
                or checkpoint.handoff_id != prior.handoff_id
                or prior.handoff_id == state.handoff_id):
            raise ValueError("handoff rollback checkpoint has no prior handoff")
        if (bundle.intent_hash != state.intent_hash
                or bundle.envelope_hash != state.envelope_hash):
            raise ValueError("handoff rollback state does not match contract")
        try:
            prior_bundle = GoalContractBundle(
                bundle.intent_slice, bundle.engineer_envelope, prior)
            expected_prior = HandoffConfirmation.for_contract(
                prior,
                bundle.intent_slice,
                bundle.engineer_envelope,
            ).confirmation_sha256
        except Exception as exc:
            raise ValueError(
                "rollback handoff does not match contract"
            ) from exc
        if checkpoint.handoff_confirmation_sha256 != expected_prior:
            raise ValueError("rollback confirmation does not match contract")

        candidate = GoalState.from_dict(state.to_dict())
        candidate.context_handoff = prior
        candidate.handoff_id = prior.handoff_id
        candidate.handoff_confirmed = True
        candidate.handoff_confirmation_sha256 = (
            checkpoint.handoff_confirmation_sha256
        )
        candidate.handoff_rollback = None
        candidate.phase = checkpoint.phase
        candidate.next_action = checkpoint.next_action
        candidate.checkpoint_ref = checkpoint.checkpoint_ref
        candidate.reason = checkpoint.reason
        candidate.failure_classification = ""
        candidate.status = "paused"
        if persist is None:
            previous_state = self._state
            previous_bundle = self.spec.contract_bundle
            previous_handoff_id = self.spec.handoff_id
            self._state = candidate
            self.spec.contract_bundle = prior_bundle
            self.spec.handoff_id = prior.handoff_id
            try:
                self._write_state()
            except BaseException:
                self._state = previous_state
                self.spec.contract_bundle = previous_bundle
                self.spec.handoff_id = previous_handoff_id
                raise
            return self._require_state()
        candidate.revision = state.revision + 1
        try:
            committed = persist(candidate.to_dict())
        except Exception as exc:
            raise ValueError("handoff rollback persistence failed") from exc
        if not committed:
            raise ValueError("handoff rollback persistence failed")
        self._state = candidate
        self.spec.contract_bundle = prior_bundle
        self.spec.handoff_id = prior.handoff_id
        self._replace_state_projection()
        return candidate

    def _write_state(self) -> None:
        state = self._require_state()
        parent = self.state_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        with _sidecar_lock(self._lock_path()):
            if self.state_path.exists():
                try:
                    with self.state_path.open("r", encoding="utf-8") as handle:
                        disk_state = GoalState.from_dict(json.load(handle))
                except Exception as exc:
                    raise ValueError(
                        f"corrupt goal state at {self.state_path}: {exc}"
                    ) from exc
                if disk_state.revision > state.revision:
                    raise GoalStateRevisionConflictError(
                        "goal state revision conflict: "
                        f"disk revision {disk_state.revision} is newer than "
                        f"memory revision {state.revision}"
                    )
            state.revision += 1
            descriptor, temp_name = tempfile.mkstemp(
                prefix=f".{self.state_path.name}.", suffix=".tmp", dir=str(parent)
            )
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    json.dump(state.to_dict(), handle, ensure_ascii=False, separators=(",", ":"))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp_name, self.state_path)
            except Exception:
                # 失败时保留临时文件，避免在控制器代码中直接删除用户文件。
                raise

    def _replace_state_projection(self) -> None:
        """Rewrite the JSON projection without trusting its current contents."""
        state = self._require_state()
        parent = self.state_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        with _sidecar_lock(self._lock_path()):
            if self.state_path.exists():
                try:
                    current = json.loads(
                        self.state_path.read_text(encoding="utf-8"))
                except (OSError, TypeError, ValueError):
                    current = None
                current_revision = (
                    current.get("revision")
                    if isinstance(current, dict) else None
                )
                if (type(current_revision) is int
                        and current_revision > state.revision):
                    raise GoalStateRevisionConflictError(
                        "goal state revision conflict: "
                        f"disk revision {current_revision} is newer than "
                        f"memory revision {state.revision}"
                    )
            descriptor, temp_name = tempfile.mkstemp(
                prefix=f".{self.state_path.name}.", suffix=".tmp", dir=str(parent)
            )
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    json.dump(state.to_dict(), handle, ensure_ascii=False,
                              separators=(",", ":"))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp_name, self.state_path)
            except Exception:
                raise

    def _require_state(self) -> GoalState:
        if self._state is None:
            self._state = self._new_state()
        return self._state

    def _on_runtime_event(self, event: Any) -> None:
        """Turn a threshold-crossing compaction event into a replay handoff.

        The runtime remains responsible for compaction.  The Goal controller
        only records a provider-neutral handoff after the runtime has emitted
        its authoritative ``context_compacted`` event.
        """
        kind = getattr(event, "kind", "")
        # model_started only observes the outgoing request. It does not prove
        # that the receiving model acknowledged the goal, remaining work,
        # next action or rubric, so it must never confirm a handoff.
        if kind != "context_compacted":
            return
        payload = getattr(event, "payload", {})
        if not isinstance(payload, Mapping):
            return
        window = payload.get("context_window_tokens")
        trigger = payload.get(
            "trigger_estimated_tokens",
            payload.get(
                "trigger_tokens",
                payload.get("original_estimated_request_tokens"),
            ),
        )
        if type(window) is not int or window <= 0 or type(trigger) is not int:
            return
        if self._handoff_confirmed_during_runtime:
            # The execution runtime immediately following a response-level
            # confirmation already acknowledged this handoff contract. Its own
            # first compaction belongs to that confirmed beat. Consume this
            # one-shot guard so a later fresh compaction in the same runtime
            # can create the next handoff instead of running unboundedly on
            # the confirmed generation.
            self._handoff_confirmed_during_runtime = False
            return
        # context_window_tokens 始终表示模型物理上限；只有合法且不超过物理
        # 上限的压缩预算才可作为 auto/to_fit 的比例尺，旧事件继续按物理窗口算。
        compact_budget = payload.get("compact_budget_tokens")
        ratio_basis = (
            compact_budget
            if type(compact_budget) is int and 0 < compact_budget <= window
            else window
        )
        observed = min(1.0, max(0.0, trigger / ratio_basis))
        threshold_tokens = payload.get("trigger_threshold_tokens")
        threshold = (
            float(threshold_tokens) / ratio_basis
            if type(threshold_tokens) is int and threshold_tokens > 0
            else float(payload.get("auto_compact_ratio", 0.8))
        )
        if observed < threshold:
            return
        bundle = self.contract_bundle
        prior = None if bundle is None else bundle.context_handoff
        seeded = False
        try:
            digest = str(payload.get("summary_sha256") or "")
            context_digest_text = self._active_compaction_digest(digest)
            valid_digest = (
                len(digest) == 64 and
                not any(char not in "0123456789abcdef" for char in digest)
            )
            if not valid_digest:
                raw_summary = payload.get("summary")
                if (not isinstance(raw_summary, str) or
                        not raw_summary.startswith("[COMPACTED CONTEXT]")):
                    self._handoff_failure("context_handoff_missing_summary_digest")
                    return
                digest = hashlib.sha256(raw_summary.encode("utf-8")).hexdigest()
            if context_digest_text:
                digest = hashlib.sha256(
                    context_digest_text.encode("utf-8")).hexdigest()
            state = self._require_state()
            prior_handoff = state.context_handoff
            if (state.handoff_confirmed
                    and isinstance(prior_handoff, ContextHandoff)
                    and prior_handoff.context_digest_sha256 == digest):
                state.status = "paused"
                state.phase = "context_handoff"
                state.next_action = "takeover"
                state.reason = "context_handoff_repeated_digest"
                self._handoff_repeat_blocked = True
                self._handoff_triggered = True
                self._write_state()
                self._stop_runtime_after_handoff()
                return
            if prior is None:
                seed_hook = getattr(self.adapter, "seed_context_handoff", None)
                profile = getattr(
                    getattr(bundle, "engineer_envelope", None),
                    "prompt_profile", None,
                )
                if not callable(seed_hook):
                    reason = (
                        "context_handoff_seed_hook_missing"
                        if profile is not None
                        else "context_handoff_missing_prior_contract"
                    )
                    self._handoff_failure(reason)
                    return
                try:
                    prior = seed_hook(
                        context_digest_sha256=digest,
                        context_digest_text=context_digest_text,
                        trigger_tokens=trigger,
                        context_window_tokens=window,
                        observed_ratio=observed,
                        threshold_ratio=min(1.0, max(0.000001, threshold)),
                        beat_count=self._require_state().beat_count,
                    )
                except Exception as exc:
                    self._handoff_failure(
                        f"context_handoff_seed_hook_failed:{type(exc).__name__}"[:200]
                    )
                    return
                if not isinstance(prior, ContextHandoff):
                    self._handoff_failure("context_handoff_seed_hook_invalid")
                    return
                seeded = True
            if seeded:
                handoff_id = prior.handoff_id
            else:
                handoff_id = hashlib.sha256(
                    f"{prior.handoff_id}:{digest}:"
                    f"{self._require_state().beat_count}".encode()
                ).hexdigest()[:32]
            confirmed_target = self._require_state().handoff_confirmed
            rollback_checkpoint = None
            if (not seeded and confirmed_target
                    and isinstance(prior_handoff, ContextHandoff)
                    and prior_handoff.handoff_id == prior.handoff_id
                    and prior_handoff.handoff_mode != "provider_cache"
                    and prior_handoff.handoff_id != handoff_id):
                rollback_checkpoint = HandoffRollbackCheckpoint.capture(
                    state, for_handoff_id=handoff_id)
            handoff = replace(
                prior,
                handoff_id=handoff_id,
                source_provider=(
                    prior.target_provider
                    if confirmed_target else prior.source_provider
                ),
                source_model_id=(
                    prior.target_model_id
                    if confirmed_target else prior.source_model_id
                ),
                target_provider=prior.target_provider,
                target_model_id=prior.target_model_id,
                handoff_mode="replay_prefix",
                cache_handle="",
                provider_cache_binding_sha256="",
                cached_input_tokens=0,
                uncached_input_tokens=trigger,
                context_window_tokens=window,
                observed_ratio=observed,
                threshold_ratio=min(1.0, max(0.000001, threshold)),
                context_digest_sha256=digest,
                reason="runtime context_compacted threshold reached",
                context_digest_text=context_digest_text,
            )
            self.spec.contract_bundle = GoalContractBundle(
                bundle.intent_slice, bundle.engineer_envelope, handoff)
            self.spec.handoff_id = handoff.handoff_id
            state = self._require_state()
            state.handoff_id = handoff.handoff_id
            state.context_handoff = handoff
            state.handoff_confirmed = False
            state.handoff_confirmation_sha256 = ""
            state.handoff_rollback = rollback_checkpoint
            state.phase = "context_handoff"
            state.next_action = "takeover"
            state.checkpoint_ref = f"context-handoff:{handoff.handoff_id}"
            self._handoff_triggered = True
            self._write_state()
            self._stop_runtime_after_handoff()
        except Exception as exc:
            self._handoff_failure(
                f"context_handoff_failed:{type(exc).__name__}"[:200])

    def _handoff_failure(self, reason: str) -> None:
        self._handoff_failed = True
        state = self._require_state()
        state.status = "needs_reconciliation"
        state.phase = "context_handoff"
        state.next_action = "recover"
        state.reason = reason[:200]
        try:
            self._write_state()
        except Exception:
            pass

    def _stop_runtime_after_handoff(self) -> None:
        """Request the current runtime to stop without invalidating the handoff."""
        cancel = self.cancel_event
        if cancel is not None:
            try:
                cancel.set()
            except Exception:
                pass
        runtime = self._active_runtime
        model = getattr(runtime, "model", None)
        interrupt = getattr(model, "interrupt", None)
        if callable(interrupt):
            try:
                interrupt()
            except Exception:
                # The persisted replay handoff remains authoritative even if
                # the provider has no usable interrupt path.
                pass

    def _context_payload(self) -> dict[str, Any]:
        state = self._require_state()
        return {
            "objective": state.objective,
            "acceptance": state.acceptance,
            "phase": state.phase,
            "next_action": state.next_action,
            "evidence_refs": list(state.evidence_refs),
            "counters": {
                "beat_count": state.beat_count,
                "progress_revision": state.progress_revision,
                "stagnation_count": state.stagnation_count,
                "failure_count": state.failure_count,
            },
            "checkpoint_ref": state.checkpoint_ref,
        }

    @staticmethod
    def _encode_context(payload: Mapping[str, Any]) -> str:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    def goal_context(self) -> str:
        """返回固定字段顺序且不超过 spec.context_char_limit 的 JSON。"""
        if self._state is None and self.state_path.exists():
            self.load_state()
        payload = self._context_payload()
        limit = self.spec.context_char_limit
        encoded = self._encode_context(payload)
        while len(encoded) > limit:
            candidates: list[tuple[int, str, int | None]] = []
            for key in _CONTEXT_TEXT_FIELDS:
                value = payload[key]
                if isinstance(value, str) and value:
                    candidates.append((len(value), key, None))
            for index, value in enumerate(payload["evidence_refs"]):
                if value:
                    candidates.append((len(value), "evidence_refs", index))
            if not candidates:
                raise ValueError("context_char_limit is too small for fixed goal fields")
            _, key, index = max(candidates, key=lambda item: (item[0], item[1], item[2] or -1))
            overshoot = max(1, len(encoded) - limit)
            if index is None:
                value = payload[key]
                payload[key] = value[:max(0, len(value) - overshoot)]
            else:
                refs = payload["evidence_refs"]
                value = refs[index]
                kept = value[:max(0, len(value) - overshoot)]
                if kept:
                    refs[index] = kept
                else:
                    refs.pop(index)
            encoded = self._encode_context(payload)
        return encoded

    def context(self) -> str:
        """Web/SSE 层读取上下文的简写入口。"""
        return self.goal_context()

    def _result(self) -> dict[str, Any]:
        state = self._require_state()
        return {
            "status": state.status,
            "phase": state.phase,
            "next_action": state.next_action,
            "goal_id": state.goal_id,
            "beat_count": state.beat_count,
            "progress_revision": state.progress_revision,
            "stagnation_count": state.stagnation_count,
            "failure_count": state.failure_count,
            "evidence_refs": state.evidence_refs,
            "reason": state.reason,
            "failure_classification": state.failure_classification,
            "revision": state.revision,
        }

    def _cancel_requested(self) -> bool:
        return self.cancel_event is not None and self.cancel_event.is_set()

    def _preflight(self, max_beats: int) -> tuple[str, str] | None:
        state = self._require_state()
        if self._cancel_requested():
            return "cancelled", "cancelled"
        if self.spec.deadline is not None and self.clock() >= self.spec.deadline:
            return "deadline", "deadline"
        if state.beat_count >= max_beats:
            return "budget_exhausted", "max_beats"
        if state.failure_count >= self.spec.max_failures:
            return "failed", "failure_limit"
        if state.stagnation_count >= self.spec.stagnation_limit:
            return "failed", "stagnation_limit"
        return None

    def _finish(self, status: str, reason: str) -> None:
        state = self._require_state()
        state.status = status
        state.reason = reason
        state.failure_classification = ""
        if status == "cancelled" and not self._cancel_callback_done:
            self._cancel_callback_done = True
            callback = getattr(self.adapter, "on_cancelled", None)
            if callable(callback):
                try:
                    callback()
                except Exception:
                    pass
        self._write_state()

    @staticmethod
    def _status_value(status: Any) -> str | None:
        if isinstance(status, str):
            value = status
        else:
            value = getattr(status, "value", None)
        return value if isinstance(value, str) and value in _ALLOWED_STATUSES else None

    @staticmethod
    def _merge_refs(current: tuple[str, ...], incoming: tuple[str, ...]) -> tuple[str, ...]:
        merged = list(_refs(current))
        for ref in _refs(incoming):
            if ref not in merged:
                merged.append(ref)
                if len(merged) > _MAX_EVIDENCE_REFS:
                    raise ValueError(
                        f"evidence_refs must contain at most {_MAX_EVIDENCE_REFS} items"
                    )
        return tuple(merged)

    def _validate_grade(self, grade: BinaryGrade) -> None:
        bundle = self.contract_bundle
        if bundle is None:
            raise ValueError("binary grade requires a contract_bundle")
        expected = BinaryGrade.from_envelope(
            bundle.engineer_envelope, grade.item_scores, grade.authority,
        )
        if grade.to_dict() != expected.to_dict():
            raise ValueError("binary grade does not match the current envelope")
        if grade.task_id != bundle.engineer_envelope.task_id:
            raise ValueError("binary grade task_id does not match the envelope")
        if grade.goal_id != self.spec.goal_id:
            raise ValueError("binary grade goal_id does not match the Goal")
        if grade.generation != bundle.intent_slice.generation:
            raise ValueError("binary grade generation does not match the intent")

    def _apply_handoff_confirmation(
            self, state: GoalState,
            confirmation: HandoffConfirmation,
    ) -> None:
        bundle = self.contract_bundle
        handoff = None if bundle is None else bundle.context_handoff
        if bundle is None or handoff is None:
            raise ValueError("no pending context handoff")
        expected = HandoffConfirmation.for_contract(
            handoff, bundle.intent_slice, bundle.engineer_envelope)
        if not confirmation.same_contract(expected):
            raise ValueError("handoff confirmation binding mismatch")
        state.handoff_confirmed = True
        state.handoff_confirmation_sha256 = expected.confirmation_sha256
        state.handoff_rollback = None
        state.failure_classification = ""

    @staticmethod
    def _accepted_grade_verifies_intent(
            intent: IntentSlice, grade: BinaryGrade | None) -> bool:
        """Use an accepted external grade as the effective intent verification.

        The intent and engineer envelope are hash-bound, so changing a pending
        intent in place after the engineer run would invalidate the grade.  A
        validated accepted grade therefore supplies the verification state for
        this controller without rebinding the immutable contract.
        """
        if (grade is None or grade.status != "accepted"
                or not grade.evidence_refs or intent.unresolved):
            return False
        if intent.status == "verified":
            return bool(intent.evidence_refs)
        return intent.status in {"pending", "active"}

    def _apply_decision(self, decision: GoalDecision) -> bool:
        state = self._require_state()
        status = self._status_value(decision.status)
        state.failure_classification = decision.failure_classification
        confirmation_applied = False
        if decision.handoff_confirmation is not None:
            try:
                self._apply_handoff_confirmation(
                    state, decision.handoff_confirmation)
                confirmation_applied = True
            except Exception:
                state.status = "needs_reconciliation"
                state.phase = "context_handoff"
                state.next_action = "recover"
                state.reason = "handoff_confirmation_binding_mismatch"
                state.handoff_confirmed = False
                state.handoff_confirmation_sha256 = ""
                return True
        if decision.binary_grade is not None:
            try:
                self._validate_grade(decision.binary_grade)
            except Exception:
                state.status = "needs_reconciliation"
                state.reason = "binary_grade_mismatch"
                return True
            state.last_grade = decision.binary_grade
            state.evidence_refs = self._merge_refs(
                state.evidence_refs, decision.binary_grade.evidence_refs,
            )
            if decision.binary_grade.status == "needs_reconciliation":
                state.status = "needs_reconciliation"
                state.reason = "binary_grade_needs_reconciliation"
                return True
            if decision.binary_grade.status == "rejected":
                state.status = "needs_reconciliation"
                state.reason = "binary_grade_rejected"
                return True
        state.phase = decision.phase or state.phase
        state.next_action = decision.next_action or state.next_action
        state.checkpoint_ref = decision.checkpoint_ref or state.checkpoint_ref
        state.evidence_refs = self._merge_refs(state.evidence_refs, decision.evidence_refs)
        state.reason = decision.reason
        if decision.progress:
            state.progress_revision += 1
            state.stagnation_count = 0
        elif (not decision.stop and status not in _PAUSE_STATUSES
              and not confirmation_applied):
            state.stagnation_count += 1
        if decision.failure:
            state.failure_count += 1

        if status is None:
            state.status = "failed"
            state.reason = "unknown_status"
            return True
        if status in _PAUSE_STATUSES:
            state.status = status
            return True
        if self.contract_bundle is not None and decision.verified:
            intent = self.contract_bundle.intent_slice
            if not self._accepted_grade_verifies_intent(
                    intent, decision.binary_grade):
                state.status = "needs_reconciliation"
                state.reason = "binary_grade_required"
                return True
        if decision.failure and state.failure_count >= self.spec.max_failures:
            state.status = "failed"
            state.reason = "failure_limit"
            return True
        if (not decision.progress and not decision.stop
                and not confirmation_applied
                and state.stagnation_count >= self.spec.stagnation_limit):
            state.status = "failed"
            state.reason = "stagnation_limit"
            return True
        if decision.verified and status == "completed":
            state.status = "completed"
            state.last_verified_at = self.clock()
            return True
        if status == "completed":
            state.status = "failed"
            state.reason = "unverified_completion"
            return True
        if status == "failed" and decision.verified:
            state.status = "failed"
            state.reason = decision.reason or "failure"
            return True
        state.status = status
        return bool(
            decision.stop
            or status in _TERMINAL_STATUSES
            or status in _PAUSE_STATUSES
        )

    def run(self, max_beats: int | None = None, *, resume: bool = True) -> dict[str, Any]:
        """逐 beat 运行；默认从 state_path 恢复已有快照。"""
        self._handoff_confirmed_during_runtime = False
        if max_beats is not None:
            _check_counter("max_beats", max_beats)
        limit = self.spec.max_beats if max_beats is None else max_beats
        state = self.load_state() if resume else self._require_state()
        if state.status in _TERMINAL_STATUSES:
            return self._result()
        confirmed_for_next_beat = False
        while True:
            boundary = self._preflight(limit)
            if boundary is not None:
                self._finish(*boundary)
                return self._result()
            state.beat_count += 1
            self._handoff_failed = False
            self._handoff_triggered = False
            self._handoff_repeat_blocked = False
            self._handoff_confirmed_during_runtime = confirmed_for_next_beat
            confirmed_for_next_beat = False
            try:
                if self.contract_bundle is not None:
                    if not self._accepts_keyword(self.adapter, "engineer_context"):
                        raise TypeError(
                            "contract-bound GoalAdapter must accept engineer_context"
                        )
                    current_bundle = self.contract_bundle
                    pending_confirmation = (
                        current_bundle is not None
                        and current_bundle.context_handoff is not None
                        and not state.handoff_confirmed
                    )
                    if (pending_confirmation
                            and not self._accepts_keyword(
                                self.adapter,
                                "handoff_confirmation_required",
                            )):
                        raise TypeError(
                            "pending context handoff requires a response-level "
                            "confirmation adapter"
                        )
                    runtime_kwargs = {
                        "cancel_event": self.cancel_event,
                        "goal_context": None,
                        "engineer_context": self.engineer_context(),
                        "handoff_confirmation_required": (
                            pending_confirmation
                        ),
                    }
                else:
                    pending_confirmation = False
                    runtime_kwargs = {
                        "cancel_event": self.cancel_event,
                        "goal_context": self.goal_context(),
                    }
                runtime = self.adapter.build_runtime(
                    **runtime_kwargs,
                )
                if runtime is None:
                    self._handoff_confirmed_during_runtime = False
                    decision = self.adapter.handle_skip()
                else:
                    self._active_runtime = runtime
                    add_listener = getattr(runtime, "add_event_listener", None)
                    remove_listener = getattr(runtime, "remove_event_listener", None)
                    if callable(add_listener):
                        add_listener(self._on_runtime_event)
                    try:
                        result = runtime.run()
                    finally:
                        if callable(remove_listener):
                            remove_listener(self._on_runtime_event)
                        self._active_runtime = None
                        self._handoff_confirmed_during_runtime = False
                    if self._handoff_failed:
                        self._write_state()
                        return self._result()
                    if self._handoff_triggered:
                        state = self._require_state()
                        state.status = "paused"
                        if not self._handoff_repeat_blocked:
                            state.reason = "context handoff requires takeover"
                        self._write_state()
                        return self._result()
                    decision = self.adapter.handle_result(result)
                if not isinstance(decision, GoalDecision):
                    raise TypeError("adapter must return GoalDecision")
            except Exception:
                state.failure_count += 1
                state.status = "failed"
                state.reason = "adapter_error"
                self._write_state()
                return self._result()
            if pending_confirmation:
                confirmation = decision.handoff_confirmation
                if confirmation is None:
                    if decision.failure_classification:
                        self._apply_decision(decision)
                        self._write_state()
                        return self._result()
                    state.status = "needs_reconciliation"
                    state.phase = "context_handoff"
                    state.next_action = "recover"
                    state.reason = "handoff_confirmation_response_missing"
                    state.failure_classification = (
                        decision.failure_classification
                    )
                    state.handoff_confirmed = False
                    state.handoff_confirmation_sha256 = ""
                    self._write_state()
                    return self._result()
                try:
                    self._confirm_handoff_state(state, confirmation)
                except Exception:
                    self._write_state()
                    return self._result()
                # The confirmation beat is transport/contract evidence only,
                # not task progress. Continue with a fresh runtime whose
                # tools are available under the now-confirmed handoff.
                state = self._require_state()
                confirmed_for_next_beat = True
                continue
            should_stop = self._apply_decision(decision)
            if (decision.handoff_confirmation is not None
                    and state.handoff_confirmed):
                confirmed_for_next_beat = True
            if (state.beat_count >= limit
                    and state.status not in _TERMINAL_STATUSES
                    and state.status not in _PAUSE_STATUSES):
                state.status = "budget_exhausted"
                state.reason = "max_beats"
                should_stop = True
            self._write_state()
            if should_stop:
                return self._result()

    def run_durable(self, store: Any, *, session_id: str, task_id: str,
                    request_id: str,
                    task_budget: Mapping[str, Any] | None = None,
                    task_deadline: int | float | None = None,
                    diagnostics: bool = True,
                    max_beats: int | None = None,
                    resume: bool = True,
                    allow_finished: bool = False) -> dict[str, Any]:
        """通过现有 TaskDriver/SQLiteRuntimeStore 逐 beat 持久运行 Goal。"""
        from .goal_durable import DurableGoalRunner

        return DurableGoalRunner(
            self,
            store,
            session_id=session_id,
            task_id=task_id,
            request_id=request_id,
            task_budget=task_budget,
            task_deadline=task_deadline,
            diagnostics=diagnostics,
        ).run(max_beats=max_beats, resume=resume,
              allow_finished=allow_finished)


__all__ = [
    "GoalContractBundle", "GoalContractBundleSet", "GoalSpec", "GoalState",
    "GoalStateRevisionConflictError", "GoalDecision",
    "GoalAdapter", "GoalController",
]
