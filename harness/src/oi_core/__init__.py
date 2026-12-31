"""oi-core: the provider-neutral execution kernel.

This package holds the parts of the runtime that do not know which domain
runs on top of them: the turn loop, the model and tool contracts, context
compaction, permissions, storage, and the event ledger.

Everything a domain contributes arrives through one of two doors:

* a ``TaskAdapter`` that builds a runtime and interprets its result, and
* ``DomainCapabilities`` that answers the questions the kernel asks while
  preparing a request.

The kernel imports no domain module.  A domain that needs the kernel to
retain a value across compaction, read a world-state briefing, or score its
own notes supplies a callable; it does not get imported into the kernel.
"""
from __future__ import annotations

from .versions import (
    HARNESS_VERSION,
    SCHEMA_VERSIONS,
    SDK_VERSION,
    version_info,
)

__version__ = SDK_VERSION

from .adapter_contract import assert_adapter_contract, validate_adapter
from .adapter_protocol import AdapterProtocol
from .adapter_registry import (
    ADAPTER_ENTRY_POINT_GROUP,
    AdapterDiscoveryError,
    AdapterLoadError,
    discover_adapters,
    load_adapter,
    validate_discovered,
)
from .artifacts import spill_output
from .budget import RequestAttemptBudget
from .capabilities import (
    DomainCapabilities,
    capabilities_from_parts,
    default_capabilities,
)
from .contracts import (
    DomainOutcome,
    ModelRequestContext,
    ModelResponse,
    PromptProfile,
    NullRetainedValuePolicy,
    ProtocolError,
    RequestStatus,
    RetainedValuePolicy,
    RunRequest,
    RunResult,
    RunStateSnapshot,
    RunStatus,
    TERMINAL_LIFECYCLE_STATES,
    legal_lifecycle_targets,
    RuntimeEvent,
    SessionSpec,
    ToolCall,
    ToolHookContext,
    ToolHookDecision,
    ToolResult,
)
from .task_driver import TaskAdapter, TaskDriver, TurnDecision
from .goal import (
    GoalAdapter, GoalContractBundle, GoalContractBundleSet, GoalController,
    GoalDecision, GoalSpec, GoalState,
)
from .goal_durable import DurableGoalRunner
from .context_handoff import ContextHandoff, ContextHandoffError, can_reuse_provider_cache
from .handoff_confirmation import (
    HandoffConfirmation,
    HandoffConfirmationError,
    HandoffRubricVersion,
)
from .handoff_rollback import HandoffRollbackCheckpoint
from .engineer_envelope import (
    BinaryGrade, BinaryRubric, BinaryScore, EngineerBudgetContract,
    EngineerEnvelopeError, EngineerTaskEnvelope,
    binary_grade_from_tool_result,
    evidence_ref_satisfies,
    envelope_path_allowed, path_allowlist_allowed,
    engineer_role_profile,
    engineer_subagent_request,
    tool_evidence_refs,
)
from .intent_contract import IntentContractError, IntentSlice, can_merge_intent_slice
from .tasks.protocol import (
    SUBTASK_CONTRACT_VERSION,
    SubtaskGrant,
    SubtaskLimits,
    SubtaskReceipt,
    SubtaskUsage,
    outcome_for_run_status,
)
from .worker import (
    WorkerTaskFile,
    run_worker,
    stable_run_id,
    synthesize_receipt,
    write_receipt,
)
from .orchestration.tasks import (
    SUCCESS_OUTCOMES,
    SequentialOrchestrator,
    TaskNode,
    TaskOrchestrator,
    TaskPlan,
)
from .context import compact_messages
from .engine.arbitration import (
    ArbitrationEvidence,
    ArbitrationPlan,
    ArbitrationTrigger,
    IntentArbitrator,
)
from .engine import AgentRuntime, ContextualModelAdapter, RuntimeDeps, RuntimeHooks
from .policy import ApprovalGrant, CapabilityPolicy, PolicyAction, PolicyDecision
from .settings import (
    SETTINGS_LAYER_ORDER,
    SettingsError,
    SettingsLayer,
    SettingsSnapshot,
    load_settings_file,
    resolve_settings,
)
from .skills import (
    SkillCard,
    SkillDefinition,
    SkillIndexEntry,
    SkillStep,
    always_loaded_skills,
    build_skill_index,
    discover_skill_roots,
    format_skills,
    load_skill,
    parse_skill_definition,
    render_skill_index,
    select_skill_cards,
    select_skills,
)
from .compaction_levels import (
    CompactionFacts,
    CompactionLevel,
    choose_compaction_level,
    manual_compact,
)
from .plan_artifact import (
    PLAN_ARTIFACT_FILE,
    PlanArtifact,
    PlanRecoveryResult,
    artifact_from_state,
    parse_plan_from_messages,
    read_plan_artifact,
    recover_plan,
    write_plan_artifact,
)
from .reinjection import (
    ReinjectionBudget,
    SUMMARY_SECTIONS,
    apply_reinjection_budget,
    normalize_summary_sections,
    render_reinjection_block,
    summary_structure_report,
)
from .lazy import LazyExports, LazyModule
from .memory import (
    MEMORY_SCOPES,
    MemoryEntry,
    MemoryRejected,
    MemoryStore,
    check_save_principle,
    render_memory_index,
)
from .prefetch import ParallelPrefetcher, PrefetchBatch, PrefetchItem
from .state import PlanStep, RuntimeState
from .storage import RuntimeStoreError, SQLiteRuntimeStore
from .tools import (
    TOOL_SPECS,
    ToolEffect,
    ToolInputContract,
    ToolCatalog,
    ToolContextPatch,
    ToolPresentation,
    ToolSpec,
    default_presentation,
    format_catalog,
    micro_compactable_tool_names,
    read_only_tool_names,
    validate_tool_call,
)
from .verifier import (
    COMPLETION_LABELS,
    LocalVerifier,
    ReproductionVerifier,
    Verifier,
    VerifierDecision,
    answer_error,
    completion_label,
    normalize_answer,
    select_verifier,
)

__all__ = [
    "__version__",
    "SDK_VERSION", "HARNESS_VERSION", "SCHEMA_VERSIONS", "version_info",
    "AdapterProtocol", "validate_adapter", "assert_adapter_contract",
    "ADAPTER_ENTRY_POINT_GROUP", "discover_adapters", "load_adapter",
    "validate_discovered", "AdapterDiscoveryError", "AdapterLoadError",
    "AgentRuntime", "RuntimeDeps", "RuntimeHooks", "ContextualModelAdapter",
    "ArbitrationEvidence", "ArbitrationPlan", "ArbitrationTrigger",
    "IntentArbitrator",
    "ModelRequestContext", "ModelResponse", "PromptProfile", "ProtocolError", "DomainOutcome",
    "RunResult", "RunStatus", "RunStateSnapshot", "TERMINAL_LIFECYCLE_STATES",
    "legal_lifecycle_targets", "RuntimeEvent", "ToolCall", "ToolResult",
    "ToolHookContext", "ToolHookDecision",
    "RequestStatus", "RunRequest", "SessionSpec",
    "RequestAttemptBudget",
    "ParallelPrefetcher", "PrefetchBatch", "PrefetchItem",
    "LazyModule", "LazyExports",
    "PlanStep", "RuntimeState", "compact_messages", "spill_output",
    "answer_error", "normalize_answer",
    "Verifier", "VerifierDecision", "LocalVerifier", "ReproductionVerifier",
    "select_verifier", "completion_label", "COMPLETION_LABELS",
    "TaskAdapter", "TaskDriver", "TurnDecision",
    "GoalAdapter", "GoalContractBundle", "GoalContractBundleSet", "GoalController", "GoalDecision",
    "GoalSpec", "GoalState", "DurableGoalRunner",
    "ContextHandoff", "ContextHandoffError", "can_reuse_provider_cache",
    "HandoffConfirmation", "HandoffConfirmationError",
    "HandoffRubricVersion", "HandoffRollbackCheckpoint",
    "BinaryGrade", "BinaryRubric", "BinaryScore", "EngineerBudgetContract",
    "EngineerEnvelopeError", "EngineerTaskEnvelope",
    "binary_grade_from_tool_result",
    "evidence_ref_satisfies",
    "envelope_path_allowed", "path_allowlist_allowed",
    "engineer_role_profile",
    "engineer_subagent_request",
    "tool_evidence_refs",
    "IntentContractError", "IntentSlice", "can_merge_intent_slice",
    "SUBTASK_CONTRACT_VERSION", "SubtaskGrant", "SubtaskLimits",
    "SubtaskReceipt", "SubtaskUsage", "outcome_for_run_status",
    "WorkerTaskFile", "run_worker", "stable_run_id",
    "synthesize_receipt", "write_receipt",
    "SUCCESS_OUTCOMES", "SequentialOrchestrator", "TaskNode",
    "TaskOrchestrator", "TaskPlan",
    "DomainCapabilities", "capabilities_from_parts",
    "default_capabilities", "RetainedValuePolicy", "NullRetainedValuePolicy",
    "TOOL_SPECS",
    "ToolEffect", "ToolInputContract", "ToolCatalog", "ToolSpec",
    "ToolPresentation", "ToolContextPatch", "default_presentation",
    "format_catalog", "validate_tool_call",
    "micro_compactable_tool_names", "read_only_tool_names",
    "format_skills", "select_skills", "SkillCard", "SkillStep",
    "select_skill_cards", "SkillDefinition", "SkillIndexEntry",
    "parse_skill_definition", "build_skill_index", "render_skill_index",
    "load_skill", "always_loaded_skills", "discover_skill_roots",
    "SETTINGS_LAYER_ORDER", "SettingsLayer", "SettingsError", "SettingsSnapshot",
    "resolve_settings", "load_settings_file",
    "RuntimeStoreError", "SQLiteRuntimeStore",
    "ApprovalGrant", "CapabilityPolicy", "PolicyAction", "PolicyDecision",
]
