"""One-shot, fail-closed advisor planning service.

The service is an internal boundary between a trusted Goal host and the
existing :class:`AdvisorIntentPlanner`.  It sends one prose-to-JSON request,
classifies the normalized response, and only then produces bounded engineer
bundles.  It never executes tools, retries a refusal or persists raw output.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import threading
import time
from collections.abc import Mapping, Sequence
from typing import Any

from ..contracts import ModelRequestContext, ModelResponse, PromptProfile
from ..budget import RequestAttemptBudget
from ..errors import ModelErrorKind, ModelRequestError, ModelResponseErrorKind
from ..goal import GoalContractBundle
from .intent_planner import AdvisorIntentPlanner, AdvisorPlanError


_REFUSAL = ModelResponseErrorKind.MODEL_REFUSAL.value
_FILTER = ModelResponseErrorKind.PROVIDER_CONTENT_FILTER.value
_INCOMPLETE = ModelResponseErrorKind.INCOMPLETE_REASONING.value
_BLOCKED_REPLAN_CLASSIFICATIONS = {
    _REFUSAL: "previous model refusal cannot be bypassed by replanning",
    _FILTER: "previous provider content filter cannot be bypassed by replanning",
    ModelResponseErrorKind.MISSING_AUTHORIZATION.value:
        "previous authorization gap must be resolved before replanning",
    ModelResponseErrorKind.AMBIGUOUS_REQUEST.value:
        "previous request ambiguity must be resolved before replanning",
}
_INCOMPLETE_REQUEST = ModelErrorKind.INCOMPLETE_RESPONSE.value
_DEADLINE_REQUEST = ModelErrorKind.DEADLINE_EXCEEDED.value
_BUDGET_REQUEST = ModelErrorKind.BUDGET_EXCEEDED.value
_PLAN_VALIDATION_FAILURES = {
    "format": ("FORMAT_ERROR", "advisor_response_invalid_json"),
    "schema": ("FORMAT_ERROR", "advisor_plan_schema_invalid"),
    "authority": ("ADVISOR_PLAN_INVALID", "advisor_plan_authority_violation"),
    "binding": ("ADVISOR_PLAN_INVALID", "advisor_plan_binding_mismatch"),
    "host": ("ADVISOR_PLAN_INVALID", "host planning contract invalid"),
}

_AUTHORIZATION_SCOPE_CONTRACT = (
    "authorization_scope 是路径字符串数组；每个元素必须逐字复制同一步 "
    "path_allowlist 的元素，且必须是宿主 authorized_paths 中的值。"
    "path_allowlist 是本步的路径白名单，authorization_scope 只能使用其中的路径元素；"
    "禁止写“读取xxx”“修改xxx”这类描述性短语。"
)

_DEFAULT_SYSTEM_PROMPT = (
    "你是受控的技术顾问。请只根据宿主提供的目标、授权范围和验收条件，"
    "输出符合 output_contract 的纯 JSON。字段类型必须严格遵守合同："
    "schema_version 和 generation 是整数，steps 是数组；每个 step 的 "
    "authorization_scope、prohibitions、tool_allowlist、path_allowlist、"
    "required_evidence 是按字典序排列且无重复的字符串数组；"
    "acceptance_rubric 是对象数组，每个对象只含 rubric_id、pass_condition、"
    "required_evidence、rubric_version，其中 rubric_version 为整数1，"
    "required_evidence 同样是按字典序排列且无重复的字符串数组。"
    f"{_AUTHORIZATION_SCOPE_CONTRACT}"
    "不要把数组写成对象或字符串，不要增加合同字段。不要调用工具，不要扩大授权范围，"
    "required_evidence 和 acceptance_rubric.required_evidence 只能使用 "
    "tool_success、tool_output_sha256、path_allowlist，或以 verifier: 开头的引用（仅当 "
    "output_contract.allow_verifier_evidence 为 true）；"
    "不要生成“读取结果”“文件内容”等描述性证据文本。"
    "只拆分完成目标所需的最少步骤；字段使用简洁准确的文本，不重复解释，"
    "不要输出合同外文字。"
    "每个step只处理一个最小可验收闭环；尽量只使用一个path_allowlist元素，"
    "多个授权路径必须拆成多个step，不要把无关路径合并到同一个step。"
    "如果 objective 或 acceptance 明确列出多个具体授权路径或文件，steps 必须覆盖其中每一个被列出的路径；"
    "禁止只返回第一个路径的部分计划。若无法为所有被列出的路径生成完整、可验收的steps，直接返回空响应，"
    "不要提交部分计划。"
    "不要创建没有工具或路径的summary-only step；汇总要求必须附着在最后一个"
    "有授权路径的step中。"
    "每个step的task_id和step_id必须唯一，并按执行顺序区分，不能重复。"
    "重规划时每个step的task_id还必须不同于replan_context.parent_task_id，"
    "不得复用父代任务身份；宿主会拒绝复用父代task_id的提案。"
    "无法形成完整计划时直接返回空响应。"
)


@dataclass(frozen=True)
class AdvisorPlanResult:
    """A safe projection of one advisor attempt.

    ``bundles`` contain only the planner's already bounded engineer contracts.
    The model's response text is intentionally absent.  ``response_sha256``
    allows an external evidence store to correlate a separately retained,
    access-controlled response without putting that response in Goal state.
    """

    accepted: bool
    classification: str
    bundles: tuple[GoalContractBundle, ...] = ()
    prompt_profile: PromptProfile | None = None
    model: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None
    duration_seconds: float | None = None
    response_sha256: str = ""
    reason: str = ""

    def __post_init__(self) -> None:
        if type(self.accepted) is not bool:
            raise TypeError("accepted must be a boolean")
        if not isinstance(self.classification, str) or not self.classification.strip():
            raise TypeError("classification must be non-empty text")
        if not isinstance(self.bundles, tuple) or any(
                not isinstance(item, GoalContractBundle) for item in self.bundles):
            raise TypeError("bundles must be a tuple of GoalContractBundle")
        if not self.accepted and self.bundles:
            raise ValueError("failed advisor result cannot contain bundles")
        if self.accepted and not self.bundles:
            raise ValueError("accepted advisor result must contain bundles")

    def to_dict(self) -> dict[str, Any]:
        """Return metadata and sparse bundles, never the raw model response."""
        return {
            "accepted": self.accepted,
            "classification": self.classification,
            "bundles": [item.engineer_projection() for item in self.bundles],
            "prompt_profile": (None if self.prompt_profile is None
                                else self.prompt_profile.to_dict()),
            "model": self.model,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "duration_seconds": self.duration_seconds,
            "response_sha256": self.response_sha256,
            "reason": self.reason,
        }


class AdvisorPlanService:
    """Call one model adapter and convert its plan through the strict planner."""

    def __init__(self, adapter: Any, prompt_profile: PromptProfile,
                 *, engineer_prompt_profile: PromptProfile | None = None,
                 prompt_profile_resolver: Any | None = None) -> None:
        self.adapter = adapter
        self.prompt_profile = prompt_profile
        self.engineer_prompt_profile = engineer_prompt_profile
        self.prompt_profile_resolver = prompt_profile_resolver

    @staticmethod
    def _request_payload(
            *, goal_id: str, generation: int, objective: str, acceptance: str,
            prohibitions: Sequence[str], authorized_tools: Sequence[str],
            authorized_paths: Sequence[str], report_schema: str,
            allow_verifier_evidence: bool = True,
            replan_context: Mapping[str, Any] | None = None) -> str:
        payload = {
            "schema_version": 1,
            "goal_id": goal_id,
            "generation": generation,
            "objective": objective,
            "acceptance": acceptance,
            "prohibitions": list(prohibitions),
            "authorized_tools": list(authorized_tools),
            "authorized_paths": list(authorized_paths),
            "report_schema": report_schema,
            "output_contract": {
                "schema_version": 1,
                "goal_id": goal_id,
                "generation": generation,
                "allow_verifier_evidence": allow_verifier_evidence,
                "steps": "array of 1-8 exact step objects",
                "step_fields": [
                    "task_id", "step_id", "objective", "authorization_scope",
                    "prohibitions", "acceptance", "tool_allowlist",
                    "path_allowlist", "acceptance_rubric", "required_evidence",
                    "report_schema",
                ],
                "field_constraints": {
                    "authorization_scope": _AUTHORIZATION_SCOPE_CONTRACT,
                    "path_allowlist": (
                        "path_allowlist 是本步的路径白名单，必须使用宿主 "
                        "authorized_paths 中的路径值；authorization_scope 只能使用 "
                        "其中的路径元素。"
                    ),
                    "required_evidence": (
                        "required_evidence 和 acceptance_rubric.required_evidence "
                        "只能使用 tool_success、tool_output_sha256、path_allowlist；"
                        "verifier:* 仅在 allow_verifier_evidence 为 true 时允许。"
                    ),
                },
            },
        }
        if replan_context is not None:
            payload["replan_context"] = dict(replan_context)
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _hash_text(response: Any) -> str:
        text = getattr(response, "text", "")
        if not isinstance(text, str):
            return ""
        return sha256(text.encode("utf-8")).hexdigest()

    @staticmethod
    def _tokens(value: Any) -> int | None:
        return value if type(value) is int and value >= 0 else None

    def _failure(
            self, classification: str, *, started: float, response: Any = None,
            reason: str = "", input_tokens: int | None = None,
            output_tokens: int | None = None,
            profile: PromptProfile | None = None) -> AdvisorPlanResult:
        return AdvisorPlanResult(
            accepted=False,
            classification=classification,
            prompt_profile=(profile if isinstance(profile, PromptProfile)
                            else (self.prompt_profile
                                  if isinstance(self.prompt_profile, PromptProfile)
                                  else None)),
            model=str(getattr(self.adapter, "model", "") or ""),
            input_tokens=self._tokens(input_tokens if input_tokens is not None
                                      else getattr(response, "input_tokens", None)),
            output_tokens=self._tokens(output_tokens if output_tokens is not None
                                       else getattr(response, "output_tokens", None)),
            duration_seconds=round(max(0.0, time.monotonic() - started), 3),
            response_sha256=self._hash_text(response),
            reason=reason,
        )

    @staticmethod
    def _request_error_classification(exc: ModelRequestError) -> tuple[str, str]:
        """Map normalized transport errors without exposing provider text."""
        kind = getattr(exc, "kind", "")
        value = getattr(kind, "value", kind)
        value = str(value or "").strip().lower()
        if value == _INCOMPLETE_REQUEST:
            return "INCOMPLETE_REASONING", "plan_incomplete"
        if value == ModelErrorKind.PROTOCOL.value:
            return "FORMAT_ERROR", "protocol_error"
        if value == ModelErrorKind.INVALID_REQUEST.value:
            return "FORMAT_ERROR", "invalid_request"
        if value in {_DEADLINE_REQUEST, _BUDGET_REQUEST}:
            return "TRANSPORT_ERROR", value
        return "TRANSPORT_ERROR", "model request failed"

    @staticmethod
    def _host_input_classification(
            *, objective: str, acceptance: str,
            authorized_tools: Sequence[str],
            authorized_paths: Sequence[str]) -> tuple[str, str] | None:
        """Classify missing host intent before making a model request.

        This is deliberately deterministic and does not infer authorization
        from prose.  An empty objective or acceptance is ambiguous.  A plan
        with neither an authorized tool nor an authorized path has no concrete
        execution scope and must request authorization instead of asking a
        model to guess one.
        """
        if not str(objective or "").strip() or not str(acceptance or "").strip():
            return "AMBIGUOUS_REQUEST", "objective_and_acceptance_required"
        for scope in (authorized_tools, authorized_paths):
            if (not isinstance(scope, Sequence)
                    or isinstance(scope, (str, bytes))
                    or any(not isinstance(value, str) or not value.strip()
                           for value in scope)):
                return "ADVISOR_PLAN_INVALID", "host planning contract invalid"
        has_tool_scope = any(str(value or "").strip()
                             for value in authorized_tools)
        has_path_scope = any(str(value or "").strip()
                             for value in authorized_paths)
        if not has_tool_scope and not has_path_scope:
            return "MISSING_AUTHORIZATION", "authorized_scope_required"
        return None

    def plan(
            self, *, goal_id: str, parent_intent_hash: str, generation: int,
            authorized_tools: Sequence[str], authorized_paths: Sequence[str],
            report_schema: str, objective: str, acceptance: str,
            prompt_profile: PromptProfile | None = None,
            engineer_prompt_profile: PromptProfile | None = None,
            system_prompt: str | None = None, prohibitions: Sequence[str] = (),
            max_output_tokens: int | None = None,
            response_format: str | None = None,
            allow_verifier_evidence: bool = True,
            cancel_event: Any | None = None, deadline: float | None = None,
            request_budget: RequestAttemptBudget | None = None,
    ) -> AdvisorPlanResult:
        """Generate and validate one plan.  All failures return zero bundles."""
        started = time.monotonic()
        host_classification = self._host_input_classification(
            objective=objective, acceptance=acceptance,
            authorized_tools=authorized_tools,
            authorized_paths=authorized_paths,
        )
        if host_classification is not None:
            classification, reason = host_classification
            return self._failure(classification, started=started, reason=reason)
        profile = prompt_profile if prompt_profile is not None else self.prompt_profile
        engineer_profile = (
            engineer_prompt_profile
            if engineer_prompt_profile is not None
            else self.engineer_prompt_profile
        )
        try:
            planner = AdvisorIntentPlanner(
                goal_id=goal_id, parent_intent_hash=parent_intent_hash,
                generation=generation, authorized_tools=authorized_tools,
                authorized_paths=authorized_paths, report_schema=report_schema,
                engineer_prompt_profile=engineer_profile,
                allow_verifier_evidence=allow_verifier_evidence,
                objective=objective, acceptance=acceptance,
            )
            user_content = self._request_payload(
                goal_id=goal_id, generation=generation, objective=objective,
                acceptance=acceptance, prohibitions=prohibitions,
                authorized_tools=authorized_tools, authorized_paths=authorized_paths,
                report_schema=report_schema,
                allow_verifier_evidence=allow_verifier_evidence,
            )
        except (AdvisorPlanError, TypeError, ValueError, KeyError):
            return self._failure("ADVISOR_PLAN_INVALID", started=started,
                                 reason="host planning contract is invalid", profile=profile)
        return self._execute_plan(
            planner, user_content,
            started=started, profile=profile,
            engineer_profile=engineer_profile,
            system_prompt=system_prompt, max_output_tokens=max_output_tokens,
            response_format=response_format, cancel_event=cancel_event,
            deadline=deadline, request_budget=request_budget,
        )

    def replan(
            self, previous_bundle: GoalContractBundle,
            failure_evidence: Sequence[str], *,
            failure_classification: str,
            objective: str, acceptance: str,
            prohibitions: Sequence[str] | None = None,
            prompt_profile: PromptProfile | None = None,
            engineer_prompt_profile: PromptProfile | None = None,
            system_prompt: str | None = None,
            max_output_tokens: int | None = None,
            response_format: str | None = None,
            allow_verifier_evidence: bool = True,
            cancel_event: Any | None = None,
            deadline: float | None = None,
            request_budget: RequestAttemptBudget | None = None,
    ) -> AdvisorPlanResult:
        """Generate one bounded next-generation proposal without executing it.

        Refusals, provider filters, and unresolved host intent are rejected
        before planner construction or model invocation.  Other failure
        classifications retain the existing bounded request contract.
        """
        started = time.monotonic()
        profile = prompt_profile if prompt_profile is not None else self.prompt_profile
        if not isinstance(previous_bundle, GoalContractBundle):
            return self._failure(
                "ADVISOR_PLAN_INVALID", started=started,
                reason="host replan contract is invalid", profile=profile)
        if (not isinstance(failure_classification, str)
                or not failure_classification.strip()):
            return self._failure(
                "ADVISOR_PLAN_INVALID", started=started,
                reason="host replan contract is invalid", profile=profile)
        normalized_failure = failure_classification.strip().upper()
        blocked_reason = _BLOCKED_REPLAN_CLASSIFICATIONS.get(normalized_failure)
        if blocked_reason is not None:
            return self._failure(
                normalized_failure, started=started,
                reason=blocked_reason, profile=profile)
        previous_intent = previous_bundle.intent_slice
        previous_envelope = previous_bundle.engineer_envelope
        host_classification = self._host_input_classification(
            objective=objective, acceptance=acceptance,
            authorized_tools=previous_envelope.tool_allowlist,
            authorized_paths=previous_envelope.path_allowlist,
        )
        if host_classification is not None:
            classification, reason = host_classification
            return self._failure(
                classification, started=started, reason=reason, profile=profile)
        selected_engineer = (
            engineer_prompt_profile
            if engineer_prompt_profile is not None
            else self.engineer_prompt_profile
        )
        try:
            planner = AdvisorIntentPlanner.for_replan(
                previous_bundle, failure_evidence,
                engineer_prompt_profile=selected_engineer,
                allow_verifier_evidence=allow_verifier_evidence,
                objective=objective, acceptance=acceptance,
            )
            inherited_prohibitions = (
                previous_intent.prohibitions
                if prohibitions is None else prohibitions
            )
            user_content = self._request_payload(
                goal_id=planner.goal_id, generation=planner.generation,
                objective=objective, acceptance=acceptance,
                prohibitions=inherited_prohibitions,
                authorized_tools=previous_envelope.tool_allowlist,
                authorized_paths=previous_envelope.path_allowlist,
                report_schema=planner.report_schema,
                allow_verifier_evidence=allow_verifier_evidence,
                replan_context={
                    "parent_intent_hash": planner.parent_intent_hash,
                    "parent_task_id": previous_envelope.task_id,
                    "failure_evidence": list(failure_evidence),
                    "inherited_evidence_refs": list(planner.inherited_evidence_refs),
                },
            )
        except AdvisorPlanError as exc:
            if exc.category == "authority":
                return self._failure(
                    "ADVISOR_PLAN_INVALID", started=started,
                    reason="advisor_plan_authority_violation", profile=profile)
            return self._failure(
                "ADVISOR_PLAN_INVALID", started=started,
                reason="host replan contract is invalid", profile=profile)
        except (TypeError, ValueError, KeyError):
            return self._failure(
                "ADVISOR_PLAN_INVALID", started=started,
                reason="host replan contract is invalid", profile=profile)
        return self._execute_plan(
            planner, user_content,
            started=started, profile=profile,
            engineer_profile=planner.engineer_prompt_profile,
            system_prompt=system_prompt, max_output_tokens=max_output_tokens,
            response_format=response_format, cancel_event=cancel_event,
            deadline=deadline, request_budget=request_budget,
        )

    def _execute_plan(
            self, planner: AdvisorIntentPlanner, user_content: str, *,
            started: float, profile: PromptProfile | None,
            engineer_profile: PromptProfile | None,
            system_prompt: str | None,
            max_output_tokens: int | None,
            response_format: str | None,
            cancel_event: Any | None,
            deadline: float | None,
            request_budget: RequestAttemptBudget | None,
    ) -> AdvisorPlanResult:
        model = str(getattr(self.adapter, "model", "") or "")
        if (not isinstance(profile, PromptProfile) or
                not callable(getattr(self.adapter, "complete_with_context", None)) or
                not model or profile.model_id != model):
            return self._failure("ADVISOR_PLAN_INVALID", started=started,
                                 reason="adapter and PromptProfile model identity mismatch",
                                 profile=profile)
        if (engineer_profile is not None
                and (not isinstance(engineer_profile, PromptProfile)
                     or "goal_engineer" not in engineer_profile.task_types)):
            return self._failure(
                "ADVISOR_PLAN_INVALID", started=started,
                reason="engineer PromptProfile must include goal_engineer",
                profile=profile)
        if response_format not in (None, "json_object"):
            return self._failure("ADVISOR_PLAN_INVALID", started=started,
                                 reason="unsupported response_format", profile=profile)
        if (response_format is not None
                and not bool(getattr(self.adapter, "supports_response_format", False))):
            return self._failure(
                "ADVISOR_PLAN_INVALID", started=started,
                reason="adapter does not support response_format", profile=profile)
        if system_prompt is None:
            system_prompt = _DEFAULT_SYSTEM_PROMPT
        if not isinstance(system_prompt, str) or not system_prompt.strip():
            return self._failure("ADVISOR_PLAN_INVALID", started=started,
                                 reason="system_prompt must be non-empty", profile=profile)
        if self.prompt_profile_resolver is not None:
            try:
                resolver = getattr(self.prompt_profile_resolver,
                                   "resolve", self.prompt_profile_resolver)
                if not callable(resolver):
                    raise TypeError("prompt profile resolver is not callable")
                template = resolver(profile)
                if not isinstance(template, str) or not template.strip():
                    raise ValueError("prompt profile template is empty")
                if sha256(template.encode("utf-8")).hexdigest() != profile.template_sha256:
                    raise ValueError("prompt profile template hash mismatch")
            except Exception:
                return self._failure(
                    "ADVISOR_PLAN_INVALID", started=started,
                    reason="prompt_profile_template_invalid", profile=profile)
            system_prompt = template + "\n" + system_prompt
        messages = [{"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content}]
        budget_reserved = False
        if request_budget is not None:
            try:
                request_budget.begin_request()
                estimator = getattr(self.adapter, "estimate_request_tokens", None)
                if not callable(estimator):
                    raise TypeError("advisor adapter must provide estimate_request_tokens")
                reservation = estimator(messages, max_output_tokens or 0)
                if type(reservation) is not int or reservation < 0:
                    raise TypeError("advisor token estimate must be a non-negative integer")
                if not request_budget.reserve_attempt(reservation):
                    request_budget.settle_request(None, None)
                    return self._failure(
                        "BUDGET_EXCEEDED", started=started,
                        reason="advisor budget exhausted", profile=profile)
                budget_reserved = True
            except (TypeError, ValueError, RuntimeError):
                request_budget.settle_request(None, None)
                return self._failure(
                    "ADVISOR_PLAN_INVALID", started=started,
                    reason="advisor budget cannot be enforced", profile=profile)
        request_context = ModelRequestContext(
            cancel_event=cancel_event if cancel_event is not None else threading.Event(),
            reserve_attempt=None, deadline=deadline,
            max_output_tokens=max_output_tokens, allow_tool_calls=False,
            response_format=response_format,
        )
        def settle_budget(input_tokens: int | None,
                          output_tokens: int | None) -> bool:
            if request_budget is None or not budget_reserved:
                return False
            request_budget.settle_request(input_tokens, output_tokens)
            return (request_budget.max_tokens is not None
                    and request_budget.tokens_used > request_budget.max_tokens)

        response: ModelResponse | None = None
        try:
            response = self.adapter.complete_with_context(
                messages,
                request_context,
            )
        except ModelRequestError as exc:
            over_budget = settle_budget(exc.input_tokens, exc.output_tokens)
            if over_budget:
                return self._failure(
                    "BUDGET_EXCEEDED", started=started,
                    reason="advisor actual usage exceeded budget", profile=profile,
                    input_tokens=exc.input_tokens, output_tokens=exc.output_tokens)
            classification, reason = self._request_error_classification(exc)
            return self._failure(
                classification, started=started, reason=reason,
                input_tokens=getattr(exc, "input_tokens", None),
                output_tokens=getattr(exc, "output_tokens", None),
                profile=profile,
            )
        except Exception:
            settle_budget(None, None)
            return self._failure("TRANSPORT_ERROR", started=started,
                                 reason="model request failed", profile=profile)
        over_budget = settle_budget(
            getattr(response, "input_tokens", None),
            getattr(response, "output_tokens", None),
        )
        if over_budget:
            return self._failure(
                "BUDGET_EXCEEDED", started=started, response=response,
                reason="advisor actual usage exceeded budget", profile=profile)

        if not isinstance(response, ModelResponse):
            return self._failure("ADVISOR_PLAN_INVALID", started=started,
                                 response=response, reason="adapter returned invalid response",
                                 profile=profile)
        response_kind = (response.error_kind or "").strip()
        finish_reason = (response.finish_reason or "").strip().lower()
        if response_kind == _FILTER or finish_reason == "content_filter":
            return self._failure(_FILTER, started=started, response=response,
                                 reason=_FILTER, profile=profile)
        if response_kind == _REFUSAL or response.blocked or finish_reason == "refusal":
            return self._failure(_REFUSAL, started=started, response=response,
                                 reason=_REFUSAL, profile=profile)
        if (response_kind == _INCOMPLETE or response.incomplete or
                finish_reason in {"length", "max_tokens", "incomplete"} or
                not response.text.strip()):
            return self._failure("INCOMPLETE_REASONING", started=started,
                                 response=response, reason="plan_incomplete", profile=profile)
        if response.tool_calls:
            return self._failure("ADVISOR_PLAN_INVALID", started=started,
                                 response=response, reason="advisor returned tool calls",
                                 profile=profile)
        try:
            bundles = planner.parse(response.text)
        except AdvisorPlanError as exc:
            classification, reason = _PLAN_VALIDATION_FAILURES.get(
                exc.category,
                ("ADVISOR_PLAN_INVALID", "advisor plan failed validation"),
            )
            return self._failure(classification, started=started,
                                 response=response, reason=reason, profile=profile)
        return AdvisorPlanResult(
            accepted=True, classification="accepted", bundles=tuple(bundles),
            prompt_profile=profile, model=model,
            input_tokens=self._tokens(response.input_tokens),
            output_tokens=self._tokens(response.output_tokens),
            duration_seconds=round(max(0.0, time.monotonic() - started), 3),
            response_sha256=self._hash_text(response),
        )


__all__ = ["AdvisorPlanResult", "AdvisorPlanService"]
