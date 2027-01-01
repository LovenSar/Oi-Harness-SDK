from __future__ import annotations

import json
import threading
import time
from hashlib import sha256

import pytest

from oi_core.contracts import ModelResponse, PromptProfile, ToolCall
from oi_core.errors import ModelErrorKind, ModelRequestError, ModelResponseErrorKind
from oi_core.orchestration import AdvisorIntentPlanner, AdvisorPlanService


PARENT_HASH = "a" * 64


def _profile(model: str = "deepseek-v4.1-flash-1214") -> PromptProfile:
    return PromptProfile(
        prompt_id="advisor.test",
        prompt_version="1",
        model_id=model,
        task_types=("goal_decomposition",),
        template_sha256="b" * 64,
    )


def _engineer_profile() -> PromptProfile:
    return PromptProfile(
        prompt_id="engineer.test",
        prompt_version="1",
        model_id="gpt-6.3-astra",
        task_types=("goal_engineer",),
        template_sha256="c" * 64,
    )


def _profile_with_template(template: str) -> PromptProfile:
    return PromptProfile(
        prompt_id="advisor.resolved",
        prompt_version="1",
        model_id="deepseek-v4.1-flash-1214",
        task_types=("goal_decomposition",),
        template_sha256=sha256(template.encode("utf-8")).hexdigest(),
    )


def _plan() -> dict:
    return {
        "schema_version": 1,
        "goal_id": "goal-1",
        "generation": 2,
        "steps": [{
            "task_id": "goal-1:step-1",
            "step_id": "step-1",
            "objective": "读取一个授权文件",
            "authorization_scope": ["src/a.txt"],
            "prohibitions": ["不得读取其他路径"],
            "acceptance": "返回文件内容和工具证据",
            "tool_allowlist": ["read_file"],
            "path_allowlist": ["src/a.txt"],
            "acceptance_rubric": [{
                "rubric_id": "content",
                "pass_condition": "工具成功返回文件内容",
                "required_evidence": ["tool_success:read_file"],
                "rubric_version": 1,
            }],
            "required_evidence": ["tool_success:read_file"],
            "report_schema": "oi.engineer.report.v1",
        }],
    }


def _next_plan(generation: int = 3) -> dict:
    value = _plan()
    value["generation"] = generation
    value["steps"][0]["task_id"] = "goal-1:step-2"
    value["steps"][0]["step_id"] = "step-2"
    return value


def _previous_bundle(engineer_profile: PromptProfile | None = None):
    profile = engineer_profile if engineer_profile is not None else _engineer_profile()
    return AdvisorIntentPlanner(
        goal_id="goal-1", parent_intent_hash=PARENT_HASH, generation=2,
        authorized_tools=("read_file", "write_file"),
        authorized_paths=("src/a.txt", "src/b.txt"),
        engineer_prompt_profile=profile,
    ).parse(_plan())[0]


class _FakeAdapter:
    def __init__(self, response=None, error: Exception | None = None):
        self.model = "deepseek-v4.1-flash-1214"
        self.response = response
        self.error = error
        self.calls: list[tuple[list[dict], object]] = []

    def complete_with_context(self, messages, request_context):
        self.calls.append((list(messages), request_context))
        if self.error is not None:
            raise self.error
        return self.response


def _service(adapter: _FakeAdapter,
             engineer_profile: PromptProfile | None = _engineer_profile()) \
        -> AdvisorPlanService:
    return AdvisorPlanService(
        adapter, _profile(), engineer_prompt_profile=engineer_profile)


def _run(service: AdvisorPlanService, **overrides):
    args = {
        "goal_id": "goal-1",
        "parent_intent_hash": PARENT_HASH,
        "generation": 2,
        "authorized_tools": ("read_file",),
        "authorized_paths": ("src/a.txt",),
        "report_schema": "oi.engineer.report.v1",
        "objective": "把大目标拆成一个文件闭环",
        "acceptance": "得到一个受限的工程师计划",
        "system_prompt": "只输出计划JSON",
    }
    args.update(overrides)
    return service.plan(**args)


def test_advisor_service_returns_bounded_bundle_and_disables_tools():
    raw = json.dumps(_plan(), ensure_ascii=False, indent=2)
    adapter = _FakeAdapter(ModelResponse(
        text=raw, input_tokens=11, output_tokens=23, finish_reason="stop"))
    cancel_event = threading.Event()
    result = _run(_service(adapter), cancel_event=cancel_event,
                  deadline=time.monotonic() + 10, max_output_tokens=512)

    assert result.accepted is True
    assert result.classification == "accepted"
    assert len(result.bundles) == 1
    assert result.bundles[0].engineer_envelope.path_allowlist == ("src/a.txt",)
    assert result.bundles[0].engineer_envelope.prompt_profile == _engineer_profile()
    assert result.bundles[0].engineer_envelope.prompt_profile != _profile()
    assert result.input_tokens == 11
    assert result.output_tokens == 23
    assert len(result.response_sha256) == 64
    assert len(adapter.calls) == 1
    messages, context = adapter.calls[0]
    assert messages[0]["role"] == "system"
    assert messages[0]["content"] == "只输出计划JSON"
    request = json.loads(messages[1]["content"])
    assert request["authorized_paths"] == ["src/a.txt"]
    assert request["output_contract"]["allow_verifier_evidence"] is True
    assert context.allow_tool_calls is False
    assert context.cancel_event is cancel_event
    assert context.max_output_tokens == 512
    assert context.deadline is not None
    assert raw not in json.dumps(result.to_dict(), ensure_ascii=False)


def test_advisor_service_resolves_and_injects_profile_template():
    template = "你是经过校验的顾问模板。"
    profile = _profile_with_template(template)
    adapter = _FakeAdapter(ModelResponse(
        text=json.dumps(_plan()), finish_reason="stop"))
    service = AdvisorPlanService(
        adapter, profile, prompt_profile_resolver=lambda value: template)

    result = _run(service)

    assert result.accepted is True
    messages, _ = adapter.calls[0]
    assert messages[0] == {
        "role": "system",
        "content": template + "\n只输出计划JSON",
    }
    assert [message["role"] for message in messages].count("system") == 1


def test_advisor_service_rejects_resolved_template_hash_before_adapter():
    template = "你是经过校验的顾问模板。"
    profile = _profile_with_template(template)
    adapter = _FakeAdapter(ModelResponse(text=json.dumps(_plan())))
    service = AdvisorPlanService(
        adapter, profile, prompt_profile_resolver=lambda value: template + "篡改")

    result = _run(service)

    assert result.accepted is False
    assert result.classification == "ADVISOR_PLAN_INVALID"
    assert result.reason == "prompt_profile_template_invalid"
    assert adapter.calls == []
    assert "篡改" not in json.dumps(result.to_dict(), ensure_ascii=False)


def test_advisor_service_rejects_resolver_exception_before_adapter():
    template = "不可泄露的顾问模板。"
    profile = _profile_with_template(template)
    adapter = _FakeAdapter(ModelResponse(text=json.dumps(_plan())))

    def resolver(_profile):
        raise RuntimeError("sensitive resolver failure")

    service = AdvisorPlanService(
        adapter, profile, prompt_profile_resolver=resolver)

    result = _run(service)

    assert result.accepted is False
    assert result.classification == "ADVISOR_PLAN_INVALID"
    assert result.reason == "prompt_profile_template_invalid"
    assert adapter.calls == []
    assert "sensitive resolver failure" not in json.dumps(
        result.to_dict(), ensure_ascii=False)


def test_default_advisor_prompt_spells_out_json_field_types_without_changing_gate():
    raw = json.dumps(_plan(), ensure_ascii=False)
    adapter = _FakeAdapter(ModelResponse(
        text=raw, input_tokens=3, output_tokens=4, finish_reason="stop"))
    result = _run(_service(adapter), system_prompt=None)

    assert result.accepted is True
    messages, context = adapter.calls[0]
    prompt = messages[0]["content"]
    assert "字段类型必须严格遵守合同" in prompt
    assert "不要把数组写成对象或字符串" in prompt
    assert "tool_success、tool_output_sha256、path_allowlist" in prompt
    assert "不要生成“读取结果”“文件内容”等描述性证据文本" in prompt
    assert "只拆分完成目标所需的最少步骤" in prompt
    assert "字段使用简洁准确的文本，不重复解释" in prompt
    assert "不要输出合同外文字" in prompt
    assert "每个step只处理一个最小可验收闭环" in prompt
    assert "多个授权路径必须拆成多个step" in prompt
    assert "禁止只返回第一个路径的部分计划" in prompt
    assert "无法为所有被列出的路径生成完整" in prompt
    assert "不要创建没有工具或路径的summary-only step" in prompt
    assert "汇总要求必须附着在最后一个" in prompt
    assert "每个step的task_id和step_id必须唯一" in prompt
    assert context.allow_tool_calls is False


def test_advisor_service_keeps_descriptive_evidence_fail_closed():
    plan = _plan()
    plan["steps"][0]["acceptance_rubric"][0]["required_evidence"] = [
        "读取结果"
    ]
    plan["steps"][0]["required_evidence"] = ["文件内容"]
    adapter = _FakeAdapter(ModelResponse(
        text=json.dumps(plan, ensure_ascii=False), finish_reason="stop"))

    result = _run(_service(adapter))

    assert result.accepted is False
    assert result.classification == "FORMAT_ERROR"
    assert result.reason == "advisor_plan_schema_invalid"
    assert result.bundles == ()


def test_default_advisor_prompt_and_output_contract_require_literal_authorized_paths():
    adapter = _FakeAdapter(ModelResponse(text=json.dumps(_plan())))

    result = _run(_service(adapter), system_prompt=None)

    assert result.accepted is True
    messages, _ = adapter.calls[0]
    prompt = messages[0]["content"]
    output_contract = json.loads(messages[1]["content"])["output_contract"]
    contract_text = json.dumps(output_contract, ensure_ascii=False)
    for fragment in (
        "authorization_scope 是路径字符串数组",
        "逐字复制同一步 path_allowlist 的元素",
        "必须是宿主 authorized_paths 中的值",
        "禁止写“读取xxx”“修改xxx”这类描述性短语",
    ):
        assert fragment in prompt
        assert fragment in contract_text
    assert "authorization_scope 只能使用其中的路径元素" in contract_text


def test_advisor_service_rejects_verifier_evidence_when_host_disallows_it():
    plan = _plan()
    plan["steps"][0]["required_evidence"] = ["verifier:content-marker-check"]
    plan["steps"][0]["acceptance_rubric"][0]["required_evidence"] = [
        "verifier:content-marker-check"
    ]
    adapter = _FakeAdapter(ModelResponse(
        text=json.dumps(plan, ensure_ascii=False), finish_reason="stop"))

    result = _run(_service(adapter), allow_verifier_evidence=False)

    assert result.accepted is False
    assert result.classification == "ADVISOR_PLAN_INVALID"
    assert result.reason == "advisor_plan_authority_violation"
    request = json.loads(adapter.calls[0][0][1]["content"])
    assert request["output_contract"]["allow_verifier_evidence"] is False


@pytest.mark.parametrize(("error_kind", "expected"), [
    (ModelResponseErrorKind.MODEL_REFUSAL.value, "MODEL_REFUSAL"),
    (ModelResponseErrorKind.PROVIDER_CONTENT_FILTER.value, "PROVIDER_CONTENT_FILTER"),
])
def test_advisor_service_preserves_refusal_and_provider_filter(error_kind, expected):
    adapter = _FakeAdapter(ModelResponse(
        text="blocked response", error_kind=error_kind, finish_reason="stop"))
    result = _run(_service(adapter))

    assert result.accepted is False
    assert result.classification == expected
    assert result.bundles == ()
    assert len(adapter.calls) == 1


def test_advisor_service_classifies_incomplete_plan_without_retry():
    adapter = _FakeAdapter(ModelResponse(
        text='{"schema_version": 1', incomplete=True, finish_reason="length"))
    result = _run(_service(adapter))

    assert result.classification == "INCOMPLETE_REASONING"
    assert result.reason == "plan_incomplete"
    assert result.bundles == ()
    assert len(adapter.calls) == 1


def test_advisor_service_classifies_transport_error_without_retry():
    adapter = _FakeAdapter(error=ModelRequestError("connection failed"))
    result = _run(_service(adapter))

    assert result.classification == "TRANSPORT_ERROR"
    assert result.bundles == ()
    assert len(adapter.calls) == 1


@pytest.mark.parametrize(("error_kind", "reason"), [
    (ModelErrorKind.PROTOCOL, "protocol_error"),
    (ModelErrorKind.INVALID_REQUEST, "invalid_request"),
])
def test_advisor_service_classifies_protocol_request_errors_as_format_without_retry(
        error_kind, reason):
    adapter = _FakeAdapter(error=ModelRequestError(
        "provider rejected the request", kind=error_kind))

    result = _run(_service(adapter))

    assert result.accepted is False
    assert result.classification == "FORMAT_ERROR"
    assert result.reason == reason
    assert result.bundles == ()
    assert len(adapter.calls) == 1


def test_advisor_service_classifies_missing_authorization_before_model_call():
    adapter = _FakeAdapter(ModelResponse(text=json.dumps(_plan())))
    result = _run(_service(adapter), authorized_tools=(), authorized_paths=())

    assert result.accepted is False
    assert result.classification == "MISSING_AUTHORIZATION"
    assert result.reason == "authorized_scope_required"
    assert result.bundles == ()
    assert adapter.calls == []


def test_advisor_service_classifies_ambiguous_intent_before_model_call():
    adapter = _FakeAdapter(ModelResponse(text=json.dumps(_plan())))
    result = _run(_service(adapter), objective="", acceptance="")

    assert result.accepted is False
    assert result.classification == "AMBIGUOUS_REQUEST"
    assert result.reason == "objective_and_acceptance_required"
    assert result.bundles == ()
    assert adapter.calls == []


def test_advisor_service_rejects_invalid_scope_type_before_model_call():
    adapter = _FakeAdapter(ModelResponse(text=json.dumps(_plan())))
    result = _run(_service(adapter), authorized_tools=None)

    assert result.accepted is False
    assert result.classification == "ADVISOR_PLAN_INVALID"
    assert result.reason == "host planning contract invalid"
    assert result.bundles == ()
    assert adapter.calls == []


def test_advisor_service_rejects_invalid_plan_and_model_profile_before_execution():
    invalid = _FakeAdapter(ModelResponse(text="{}"))
    invalid_result = _run(_service(invalid))
    assert invalid_result.classification == "FORMAT_ERROR"
    assert invalid_result.reason == "advisor_plan_schema_invalid"
    assert invalid_result.bundles == ()
    assert len(invalid.calls) == 1

    mismatch = _FakeAdapter(ModelResponse(text=json.dumps(_plan())))
    mismatch_result = _run(
        AdvisorPlanService(mismatch, _profile("other-model")))
    assert mismatch_result.classification == "ADVISOR_PLAN_INVALID"
    assert mismatch_result.bundles == ()
    assert mismatch.calls == []


def test_advisor_service_distinguishes_invalid_json_from_schema_error():
    invalid_json = _FakeAdapter(ModelResponse(
        text='{"schema_version": 1', finish_reason="stop"))
    missing_field = _FakeAdapter(ModelResponse(
        text=json.dumps({key: value for key, value in _plan().items()
                         if key != "steps"}), finish_reason="stop"))

    json_result = _run(_service(invalid_json))
    schema_result = _run(_service(missing_field))

    assert json_result.classification == "FORMAT_ERROR"
    assert json_result.reason == "advisor_response_invalid_json"
    assert schema_result.classification == "FORMAT_ERROR"
    assert schema_result.reason == "advisor_plan_schema_invalid"
    assert json_result.bundles == schema_result.bundles == ()


def test_advisor_service_binds_plan_when_model_omits_host_binding_echo():
    payload = _plan()
    payload.pop("goal_id")
    payload.pop("generation")
    adapter = _FakeAdapter(ModelResponse(
        text=json.dumps(payload), finish_reason="stop"))

    result = _run(_service(adapter))

    assert result.accepted is True
    assert result.bundles[0].intent_slice.parent_goal_id == "goal-1"
    assert result.bundles[0].intent_slice.generation == 2


@pytest.mark.parametrize(("field", "value"), [
    ("goal_id", 123),
    ("generation", "2"),
])
def test_advisor_service_classifies_binding_field_type_error_as_schema(
        field, value):
    plan = _plan()
    plan[field] = value
    adapter = _FakeAdapter(ModelResponse(
        text=json.dumps(plan), finish_reason="stop"))

    result = _run(_service(adapter))

    assert result.accepted is False
    assert result.classification == "FORMAT_ERROR"
    assert result.reason == "advisor_plan_schema_invalid"
    assert result.bundles == ()


@pytest.mark.parametrize(("case", "classification", "reason"), [
    ("tool", "ADVISOR_PLAN_INVALID", "advisor_plan_authority_violation"),
    ("path", "ADVISOR_PLAN_INVALID", "advisor_plan_authority_violation"),
    ("scope", "ADVISOR_PLAN_INVALID", "advisor_plan_authority_violation"),
    ("goal", "ADVISOR_PLAN_INVALID", "advisor_plan_binding_mismatch"),
    ("generation", "ADVISOR_PLAN_INVALID", "advisor_plan_binding_mismatch"),
])
def test_advisor_service_keeps_model_boundary_violations_non_retryable(
        case, classification, reason):
    plan = _plan()
    if case == "tool":
        plan["steps"][0]["tool_allowlist"] = ["write_file", "read_file"]
    elif case == "path":
        plan["steps"][0]["path_allowlist"] = ["src/b.txt", "src/a.txt"]
    elif case == "scope":
        plan["steps"][0]["authorization_scope"] = ["src/b.txt", "src/a.txt"]
    elif case == "goal":
        plan["goal_id"] = "other-goal"
    else:
        plan["generation"] = 3
    adapter = _FakeAdapter(ModelResponse(
        text=json.dumps(plan), finish_reason="stop"))

    result = _run(_service(adapter))

    assert result.accepted is False
    assert result.classification == classification
    assert result.reason == reason
    assert result.bundles == ()


def test_advisor_service_does_not_execute_tool_calls_from_adapter():
    adapter = _FakeAdapter(ModelResponse(
        text=json.dumps(_plan()),
        tool_calls=(ToolCall(id="call-1", name="read_file", arguments={}),),
        input_tokens=1, output_tokens=1, finish_reason="tool_calls"))
    result = _run(_service(adapter))
    assert result.classification == "ADVISOR_PLAN_INVALID"
    assert result.bundles == ()
    assert len(adapter.calls) == 1


def test_advisor_service_requests_optional_native_json_object_when_supported():
    adapter = _FakeAdapter(ModelResponse(
        text=json.dumps(_plan()), input_tokens=1, output_tokens=2,
        finish_reason="stop"))
    adapter.supports_response_format = True

    result = _run(_service(adapter), response_format="json_object")

    assert result.accepted is True
    assert adapter.calls[0][1].response_format == "json_object"


def test_advisor_service_rejects_native_json_object_without_adapter_support():
    adapter = _FakeAdapter(ModelResponse(text=json.dumps(_plan())))

    result = _run(_service(adapter), response_format="json_object")

    assert result.accepted is False
    assert result.classification == "ADVISOR_PLAN_INVALID"
    assert result.reason == "adapter does not support response_format"
    assert adapter.calls == []


def test_advisor_service_replan_uses_bounded_next_generation_and_shared_gates():
    raw = json.dumps(_next_plan(), ensure_ascii=False, indent=2)
    adapter = _FakeAdapter(ModelResponse(
        text=raw, input_tokens=17, output_tokens=29, finish_reason="stop"))
    previous = _previous_bundle()
    cancel_event = threading.Event()

    result = _service(adapter).replan(
        previous, ("verifier:prior-read-failure",),
        failure_classification="TOOL_FAILURE",
        objective="只核对失败原因并保留证据",
        acceptance="返回当前授权范围内的确定性证据",
        system_prompt="只输出计划JSON",
        cancel_event=cancel_event, max_output_tokens=512,
    )

    assert result.accepted is True
    assert result.classification == "accepted"
    assert len(result.bundles) == 1
    bundle = result.bundles[0]
    assert bundle.intent_slice.generation == previous.intent_slice.generation + 1
    assert bundle.intent_slice.parent_intent_hash == previous.intent_hash
    assert bundle.intent_slice.evidence_refs == (
        "verifier:prior-read-failure",)
    assert bundle.engineer_envelope.tool_allowlist == ("read_file",)
    assert bundle.engineer_envelope.path_allowlist == ("src/a.txt",)
    assert bundle.engineer_envelope.prompt_profile == _engineer_profile()
    assert result.input_tokens == 17
    assert result.output_tokens == 29
    assert len(adapter.calls) == 1
    messages, context = adapter.calls[0]
    request = json.loads(messages[1]["content"])
    assert request["generation"] == 3
    assert request["authorized_tools"] == ["read_file"]
    assert request["authorized_paths"] == ["src/a.txt"]
    assert request["prohibitions"] == ["不得读取其他路径"]
    assert request["replan_context"] == {
        "parent_intent_hash": previous.intent_hash,
        "parent_task_id": previous.engineer_envelope.task_id,
        "failure_evidence": ["verifier:prior-read-failure"],
        "inherited_evidence_refs": ["verifier:prior-read-failure"],
    }
    assert context.allow_tool_calls is False
    assert context.cancel_event is cancel_event
    assert raw not in json.dumps(result.to_dict(), ensure_ascii=False)


def test_advisor_service_replan_inherits_or_explicitly_rebinds_engineer_profile():
    inherited = _engineer_profile()
    replacement = PromptProfile(
        prompt_id="engineer.replacement",
        prompt_version="1",
        model_id="gpt-6.3-astra",
        task_types=("goal_engineer",),
        template_sha256="d" * 64,
    )
    previous = _previous_bundle(inherited)
    inherited_adapter = _FakeAdapter(ModelResponse(
        text=json.dumps(_next_plan()), finish_reason="stop"))
    inherited_result = AdvisorPlanService(
        inherited_adapter, _profile()).replan(
            previous, ("verifier:prior-read-failure",),
            failure_classification="TOOL_FAILURE",
            objective="复核失败", acceptance="返回证据",
        )
    replaced_adapter = _FakeAdapter(ModelResponse(
        text=json.dumps(_next_plan()), finish_reason="stop"))
    replaced_result = _service(replaced_adapter).replan(
        previous, ("verifier:prior-read-failure",),
        failure_classification="TOOL_FAILURE",
        objective="复核失败", acceptance="返回证据",
        engineer_prompt_profile=replacement,
    )

    assert inherited_result.bundles[0].engineer_envelope.prompt_profile == inherited
    assert replaced_result.bundles[0].engineer_envelope.prompt_profile == replacement


@pytest.mark.parametrize(("case", "reason"), [
    ("tool", "advisor_plan_authority_violation"),
    ("path", "advisor_plan_authority_violation"),
    ("generation", "advisor_plan_binding_mismatch"),
])
def test_advisor_service_replan_fails_closed_on_model_boundary_violation(
        case, reason):
    plan = _next_plan()
    if case == "tool":
        plan["steps"][0]["tool_allowlist"] = ["read_file", "write_file"]
    elif case == "path":
        plan["steps"][0]["path_allowlist"] = ["src/a.txt", "src/b.txt"]
        plan["steps"][0]["authorization_scope"] = ["src/a.txt", "src/b.txt"]
    else:
        plan["generation"] = 2
    adapter = _FakeAdapter(ModelResponse(
        text=json.dumps(plan), finish_reason="stop"))

    result = _service(adapter).replan(
        _previous_bundle(), ("verifier:prior-read-failure",),
        failure_classification="TOOL_FAILURE",
        objective="复核失败", acceptance="返回证据",
    )

    assert result.accepted is False
    assert result.classification == "ADVISOR_PLAN_INVALID"
    assert result.reason == reason
    assert result.bundles == ()
    assert len(adapter.calls) == 1


@pytest.mark.parametrize(("error_kind", "expected"), [
    (ModelResponseErrorKind.MODEL_REFUSAL.value, "MODEL_REFUSAL"),
    (ModelResponseErrorKind.PROVIDER_CONTENT_FILTER.value, "PROVIDER_CONTENT_FILTER"),
])
def test_advisor_service_replan_preserves_refusal_and_provider_filter(
        error_kind, expected):
    adapter = _FakeAdapter(ModelResponse(
        text="blocked response", error_kind=error_kind, finish_reason="stop"))

    result = _service(adapter).replan(
        _previous_bundle(), ("verifier:prior-read-failure",),
        failure_classification="TOOL_FAILURE",
        objective="复核失败", acceptance="返回证据",
    )

    assert result.accepted is False
    assert result.classification == expected
    assert result.bundles == ()
    assert len(adapter.calls) == 1


def test_advisor_service_replan_rejects_bad_host_inputs_before_model_call():
    adapter = _FakeAdapter(ModelResponse(
        text=json.dumps(_next_plan()), finish_reason="stop"))
    service = _service(adapter)
    previous = _previous_bundle()

    invalid_previous = service.replan(
        "not-a-bundle", ("verifier:prior-read-failure",),
        failure_classification="TOOL_FAILURE",
        objective="复核失败", acceptance="返回证据",
    )
    missing_failure = service.replan(
        previous, (), failure_classification="TOOL_FAILURE",
        objective="复核失败", acceptance="返回证据",
    )
    ambiguous = service.replan(
        previous, ("verifier:prior-read-failure",),
        failure_classification="TOOL_FAILURE",
        objective="", acceptance="",
    )
    missing_classification = service.replan(
        previous, ("verifier:prior-read-failure",),
        failure_classification=" ",
        objective="复核失败", acceptance="返回证据",
    )
    invalid_classification = service.replan(
        previous, ("verifier:prior-read-failure",),
        failure_classification=None,
        objective="复核失败", acceptance="返回证据",
    )

    assert invalid_previous.classification == "ADVISOR_PLAN_INVALID"
    assert invalid_previous.reason == "host replan contract is invalid"
    assert missing_failure.classification == "ADVISOR_PLAN_INVALID"
    assert missing_failure.reason == "host replan contract is invalid"
    assert ambiguous.classification == "AMBIGUOUS_REQUEST"
    assert ambiguous.reason == "objective_and_acceptance_required"
    assert missing_classification.classification == "ADVISOR_PLAN_INVALID"
    assert missing_classification.reason == "host replan contract is invalid"
    assert invalid_classification.classification == "ADVISOR_PLAN_INVALID"
    assert invalid_classification.reason == "host replan contract is invalid"
    assert adapter.calls == []


@pytest.mark.parametrize(("failure_classification", "expected", "reason"), [
    (
        "MODEL_REFUSAL",
        "MODEL_REFUSAL",
        "previous model refusal cannot be bypassed by replanning",
    ),
    (
        "PROVIDER_CONTENT_FILTER",
        "PROVIDER_CONTENT_FILTER",
        "previous provider content filter cannot be bypassed by replanning",
    ),
    (
        "MISSING_AUTHORIZATION",
        "MISSING_AUTHORIZATION",
        "previous authorization gap must be resolved before replanning",
    ),
    (
        "AMBIGUOUS_REQUEST",
        "AMBIGUOUS_REQUEST",
        "previous request ambiguity must be resolved before replanning",
    ),
    (
        " model_refusal ",
        "MODEL_REFUSAL",
        "previous model refusal cannot be bypassed by replanning",
    ),
])
def test_advisor_service_replan_blocks_unsafe_failures_before_model_call(
        failure_classification, expected, reason, monkeypatch):
    def unexpected_planner(*args, **kwargs):
        raise AssertionError("blocked replan must not construct a planner")

    monkeypatch.setattr(
        AdvisorIntentPlanner, "for_replan", staticmethod(unexpected_planner))
    adapter = _FakeAdapter(ModelResponse(
        text=json.dumps(_next_plan()), finish_reason="stop"))

    result = _service(adapter).replan(
        _previous_bundle(), ("verifier:prior-read-failure",),
        failure_classification=failure_classification,
        objective="复核失败", acceptance="返回证据",
    )

    assert result.accepted is False
    assert result.classification == expected
    assert result.reason == reason
    assert result.bundles == ()
    assert result.prompt_profile == _profile()
    assert result.input_tokens is None
    assert result.output_tokens is None
    assert adapter.calls == []
