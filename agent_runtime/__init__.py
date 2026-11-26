"""Small, local runtime primitives for the champion agent.

The shared core runtime is the only production path; v1/v2 loops are retired.
These types are intentionally dependency-free so they can be tested without a model or Docker.
"""
from .artifacts import spill_output
from .approval_resume import ApprovalResumer
from .context import compact_messages
from .contracts import (DomainOutcome, ModelRequestContext, ModelResponse, ProtocolError,
                        RequestStatus, RunRequest, RunResult,
                        RunStatus, RuntimeEvent, SessionSpec, ToolCall, ToolHookContext,
                        ToolHookDecision, ToolResult)
from .budget import RequestAttemptBudget
from .engine import AgentRuntime, ContextualModelAdapter, RuntimeHooks
from .policy import ApprovalGrant, CapabilityPolicy, PolicyAction, PolicyDecision
from .skills import format_skills, select_skills
from .state import PlanStep, RuntimeState
from .storage import RuntimeStoreError, SQLiteRuntimeStore
from .tools import TOOL_SPECS, ToolEffect, ToolSpec, format_catalog, validate_tool_call
from .domains.ctf import receipt_is_correct
from .verifier import (LocalVerifier, ReproductionVerifier, Verifier,
                       VerifierDecision, answer_error, completion_label,
                       COMPLETION_LABELS,
                       normalize_answer, select_verifier, submission_value)
from adapters.ctf.verifier import is_placeholder_flag

__all__ = ["AgentRuntime", "RuntimeHooks", "ContextualModelAdapter", "ModelRequestContext",
           "ModelResponse", "ProtocolError", "DomainOutcome",
           "RunResult", "RunStatus", "RuntimeEvent", "ToolCall", "ToolResult",
           "ToolHookContext", "ToolHookDecision",
           "RequestStatus", "RunRequest", "SessionSpec",
           "RequestAttemptBudget",
           "PlanStep", "RuntimeState", "compact_messages", "spill_output",
           "answer_error", "is_placeholder_flag", "normalize_answer", "submission_value",
           "Verifier", "VerifierDecision", "LocalVerifier", "ReproductionVerifier",
           "select_verifier", "completion_label", "COMPLETION_LABELS",
           "receipt_is_correct",
           "TOOL_SPECS",
           "ToolEffect", "ToolSpec", "format_catalog", "validate_tool_call", "format_skills",
           "select_skills", "RuntimeStoreError", "SQLiteRuntimeStore"]
__all__ += ["ApprovalGrant", "CapabilityPolicy", "PolicyAction", "PolicyDecision"]
__all__ += ["ApprovalResumer"]
