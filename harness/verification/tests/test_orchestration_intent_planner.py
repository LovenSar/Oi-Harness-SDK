from __future__ import annotations

import json

import pytest

from oi_core.contracts import PromptProfile
from oi_core.goal import GoalContractBundle
from oi_core.orchestration.intent_planner import AdvisorIntentPlanner, AdvisorPlanError


def _planner(*, allow_verifier_evidence: bool = True) -> AdvisorIntentPlanner:
    return AdvisorIntentPlanner(
        goal_id="goal-1",
        parent_intent_hash="a" * 64,
        generation=2,
        authorized_tools=("read_file", "write_file"),
        authorized_paths=("src/a.txt", "src/b.txt"),
        allow_verifier_evidence=allow_verifier_evidence,
    )


def _step(**overrides):
    value = {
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
    }
    value.update(overrides)
    return value


def _plan(*steps):
    return {
        "schema_version": 1,
        "goal_id": "goal-1",
        "generation": 2,
        "steps": list(steps),
    }


def test_advisor_plan_builds_immutable_contract_bundle_from_json():
    bundles = _planner().parse("```json\n" + json.dumps(_plan(_step())) + "\n```")

    assert len(bundles) == 1
    bundle = bundles[0]
    assert isinstance(bundle, GoalContractBundle)
    assert bundle.intent_slice.parent_goal_id == "goal-1"
    assert bundle.intent_slice.generation == 2
    assert bundle.engineer_envelope.tool_allowlist == ("read_file",)
    assert bundle.engineer_envelope.path_allowlist == ("src/a.txt",)
    assert bundle.engineer_envelope.envelope_hash


def test_explicit_multi_path_contract_rejects_partial_plan():
    planner = AdvisorIntentPlanner(
        goal_id="goal-1", parent_intent_hash="a" * 64, generation=2,
        authorized_tools=("read_file",),
        authorized_paths=("src/a.txt", "src/b.txt"),
        objective="读取src/a.txt和src/b.txt",
        acceptance="必须完成src/a.txt和src/b.txt",
    )
    with pytest.raises(AdvisorPlanError, match="cover all explicitly required paths"):
        planner.parse(_plan(_step()))


def test_path_coverage_guard_is_inactive_without_explicit_multi_path_contract():
    planner = AdvisorIntentPlanner(
        goal_id="goal-1", parent_intent_hash="a" * 64, generation=2,
        authorized_tools=("read_file",),
        authorized_paths=("src/a.txt", "src/b.txt"),
        objective="读取一个授权文件",
        acceptance="返回工具证据",
    )
    assert len(planner.parse(_plan(_step()))) == 1


@pytest.mark.parametrize("omitted", [
    ("goal_id",),
    ("generation",),
    ("goal_id", "generation"),
])
def test_advisor_plan_uses_host_binding_when_echo_fields_are_omitted(omitted):
    plan = _plan(_step())
    for field in omitted:
        plan.pop(field)

    bundle = _planner().parse(plan)[0]

    assert bundle.intent_slice.parent_goal_id == "goal-1"
    assert bundle.intent_slice.generation == 2


def test_advisor_plan_still_rejects_unknown_top_level_fields():
    plan = _plan(_step())
    plan["unexpected"] = True

    with pytest.raises(AdvisorPlanError, match="advisor plan fields") as error:
        _planner().parse(plan)

    assert error.value.category == "schema"


def test_advisor_plan_binds_explicit_engineer_prompt_profile_to_each_envelope():
    profile = PromptProfile(
        prompt_id="engineer.authorization_first",
        prompt_version="1",
        model_id="gpt-6.3-astra",
        task_types=("goal_engineer",),
        template_sha256="c" * 64,
    )
    planner = AdvisorIntentPlanner(
        goal_id="goal-1", parent_intent_hash="a" * 64, generation=2,
        authorized_tools=("read_file", "write_file"),
        authorized_paths=("src/a.txt", "src/b.txt"),
        engineer_prompt_profile=profile,
    )
    bundle = planner.parse(_plan(_step()))[0]
    assert bundle.engineer_envelope.prompt_profile == profile
    assert profile.to_dict() == bundle.engineer_envelope.to_dict()["prompt_profile"]


def test_advisor_plan_rejects_invalid_engineer_prompt_profile():
    with pytest.raises(AdvisorPlanError, match="PromptProfile"):
        AdvisorIntentPlanner(
            goal_id="goal-1", parent_intent_hash="a" * 64, generation=2,
            authorized_tools=("read_file",),
            authorized_paths=("src/a.txt",),
            engineer_prompt_profile="wrong",
        )



def test_advisor_plan_rejects_advisor_role_as_engineer_prompt_profile():
    with pytest.raises(AdvisorPlanError, match="goal_engineer"):
        AdvisorIntentPlanner(
            goal_id="goal-1", parent_intent_hash="a" * 64, generation=2,
            authorized_tools=("read_file",),
            authorized_paths=("src/a.txt",),
            engineer_prompt_profile=PromptProfile(
                prompt_id="advisor.test", prompt_version="1",
                model_id="deepseek-v4.1-flash-1214",
                task_types=("goal_advisor",), template_sha256="b" * 64,
            ),
        )


@pytest.mark.parametrize("field,value", [
    ("tool_allowlist", ["bash"]),
    ("path_allowlist", ["src/secret.txt"]),
    ("authorization_scope", ["src/secret.txt"]),
    ("report_schema", "other.schema.v1"),
])
def test_advisor_plan_fails_closed_on_host_boundary_expansion(field, value):
    with pytest.raises(AdvisorPlanError):
        _planner().parse(_plan(_step(**{field: value})))


def test_advisor_plan_rejects_scope_wider_than_step_paths():
    with pytest.raises(AdvisorPlanError):
        _planner().parse(_plan(_step(
            authorization_scope=["src/a.txt", "src/b.txt"])))


def test_advisor_plan_rejects_malformed_or_mixed_generation_steps():
    malformed = _plan(_step())
    malformed["steps"][0].pop("acceptance_rubric")
    with pytest.raises(AdvisorPlanError):
        _planner().parse(malformed)

    wrong_goal = _plan(_step())
    wrong_goal["goal_id"] = "other-goal"
    with pytest.raises(AdvisorPlanError):
        _planner().parse(wrong_goal)

    duplicate = _step(step_id="step-2")
    duplicate["task_id"] = "goal-1:step-1"
    with pytest.raises(AdvisorPlanError):
        _planner().parse(_plan(_step(), duplicate))


def test_advisor_plan_error_categories_separate_format_schema_authority_binding():
    with pytest.raises(AdvisorPlanError) as invalid_json:
        _planner().parse('{"schema_version": 1')
    missing_field = _plan(_step())
    missing_field.pop("steps")
    with pytest.raises(AdvisorPlanError) as schema:
        _planner().parse(missing_field)
    with pytest.raises(AdvisorPlanError) as authority:
        _planner().parse(_plan(_step(tool_allowlist=["bash"])))
    with pytest.raises(AdvisorPlanError) as binding:
        _planner().parse({**_plan(_step()), "generation": 3})
    with pytest.raises(AdvisorPlanError) as host:
        AdvisorIntentPlanner(
            goal_id="goal-1", parent_intent_hash="not-a-digest", generation=2,
            authorized_tools=("read_file",),
            authorized_paths=("src/a.txt",),
        )

    assert invalid_json.value.category == "format"
    assert schema.value.category == "schema"
    assert authority.value.category == "authority"
    assert binding.value.category == "binding"
    assert host.value.category == "host"

    wrong_type = _plan(_step())
    wrong_type["generation"] = "2"
    with pytest.raises(AdvisorPlanError) as schema_type:
        _planner().parse(wrong_type)

    assert schema_type.value.category == "schema"


@pytest.mark.parametrize(("field", "values"), [
    ("tool_allowlist", ["write_file", "bash"]),
    ("tool_allowlist", ["bash", "bash"]),
    ("path_allowlist", ["src/other.txt", "src/a.txt"]),
    ("authorization_scope", ["src/other.txt", "src/a.txt"]),
])
def test_advisor_plan_authority_precedes_canonical_order_checks(field, values):
    step = _step(**{field: values})

    with pytest.raises(AdvisorPlanError) as error:
        _planner().parse(_plan(step))

    assert error.value.category == "authority"


def test_advisor_plan_does_not_call_models_or_execute_tools():
    planner = _planner()
    bundles = planner.parse(_plan(_step()))
    assert len(bundles) == 1
    assert not hasattr(planner, "advise")


@pytest.mark.parametrize("evidence", [
    "read_file_result",
    "workspace/seed.txt_content",
])
@pytest.mark.parametrize("field", ["required_evidence", "acceptance_rubric"])
def test_advisor_plan_rejects_unsupported_evidence_reference(field, evidence):
    if field == "required_evidence":
        step = _step(required_evidence=[evidence])
    else:
        step = _step(acceptance_rubric=[{
            "rubric_id": "content",
            "pass_condition": "工具成功返回文件内容",
            "required_evidence": [evidence],
            "rubric_version": 1,
        }])

    with pytest.raises(AdvisorPlanError, match="unsupported evidence reference"):
        _planner().parse(_plan(step))


@pytest.mark.parametrize("evidence", [
    "tool_success:read_file",
    "verifier:seed-content",
])
def test_advisor_plan_accepts_canonical_evidence_references(evidence):
    step = _step(
        acceptance_rubric=[{
            "rubric_id": "content",
            "pass_condition": "工具成功返回文件内容",
            "required_evidence": [evidence],
            "rubric_version": 1,
        }],
        required_evidence=[evidence],
    )

    bundle = _planner().parse(_plan(step))[0]

    assert bundle.engineer_envelope.required_evidence == (evidence,)
    assert bundle.engineer_envelope.acceptance_rubric[0].required_evidence == (evidence,)


@pytest.mark.parametrize("field", ["required_evidence", "acceptance_rubric"])
def test_advisor_plan_rejects_verifier_evidence_without_host_support(field):
    evidence = "verifier:content-marker-check"
    if field == "required_evidence":
        step = _step(required_evidence=[evidence])
    else:
        step = _step(acceptance_rubric=[{
            "rubric_id": "content",
            "pass_condition": "工具成功返回文件内容",
            "required_evidence": [evidence],
            "rubric_version": 1,
        }])

    with pytest.raises(AdvisorPlanError) as error:
        _planner(allow_verifier_evidence=False).parse(_plan(step))

    assert error.value.category == "authority"


def test_replan_increments_generation_binds_previous_intent_and_keeps_evidence():
    previous = _planner().parse(_plan(_step()))[0]
    replanner = AdvisorIntentPlanner.for_replan(
        previous, ("verifier:read-failed", "tool_output_sha256:call-1"))
    step = _step(
        task_id="goal-1:step-2", step_id="step-2",
        objective="在原授权范围内核对失败原因",
        acceptance="保留失败证据并完成核对",
    )
    bundle = replanner.parse({**_plan(step), "generation": 3})[0]
    assert replanner.generation == previous.intent_slice.generation + 1
    assert replanner.parent_intent_hash == previous.intent_hash
    assert replanner.authorized_tools == frozenset(
        previous.engineer_envelope.tool_allowlist)
    assert replanner.authorized_paths == frozenset(
        previous.engineer_envelope.path_allowlist)
    assert bundle.intent_slice.generation == 3
    assert bundle.intent_slice.parent_intent_hash == previous.intent_hash
    assert bundle.intent_slice.evidence_refs == (
        "tool_output_sha256:call-1", "verifier:read-failed")
    assert bundle.engineer_envelope.path_allowlist == previous.engineer_envelope.path_allowlist


def test_replan_uses_host_generation_when_model_omits_binding_echo():
    previous = _planner().parse(_plan(_step()))[0]
    replanner = AdvisorIntentPlanner.for_replan(
        previous, ("tool_output_sha256:call-1",))
    step = _step(
        task_id="goal-1:step-2", step_id="step-2",
        objective="在原授权范围内核对失败原因",
        acceptance="保留失败证据并完成核对",
    )
    plan = _plan(step)
    plan.pop("goal_id")
    plan.pop("generation")

    bundle = replanner.parse(plan)[0]

    assert bundle.intent_slice.parent_goal_id == "goal-1"
    assert bundle.intent_slice.generation == 3
    assert bundle.intent_slice.parent_intent_hash == previous.intent_hash
    assert bundle.engineer_envelope.tool_allowlist == previous.engineer_envelope.tool_allowlist


def test_replan_preserves_prior_evidence_order_and_appends_only_new_refs():
    first = _planner().parse(_plan(_step()))[0]
    second_planner = AdvisorIntentPlanner.for_replan(
        first, ("verifier:third-failure", "verifier:first-failure",
                "verifier:third-failure"))
    second = second_planner.parse({
        **_plan(_step(
            task_id="goal-1:step-2", step_id="step-2",
            objective="核对第一次失败",
            acceptance="保留第一次失败证据",
        )),
        "generation": 3,
    })[0]
    third_planner = AdvisorIntentPlanner.for_replan(second, (
        "verifier:second-failure",
        "verifier:first-failure",
    ))
    third = third_planner.parse({
        **_plan(_step(
            task_id="goal-1:step-3", step_id="step-3",
            objective="核对第二次失败",
            acceptance="保留历次失败证据",
        )),
        "generation": 4,
    })[0]

    assert third.intent_slice.evidence_refs == (
        "verifier:first-failure",
        "verifier:third-failure",
        "verifier:second-failure",
    )


@pytest.mark.parametrize("generation", [2, 4])
def test_replan_rejects_previous_or_skipped_generation(generation):
    previous = _planner().parse(_plan(_step()))[0]
    replanner = AdvisorIntentPlanner.for_replan(
        previous, ("verifier:read-failed",))

    with pytest.raises(AdvisorPlanError, match="Goal binding"):
        replanner.parse({**_plan(_step()), "generation": generation})


def test_replan_accepts_narrowed_tool_and_path_allowlists():
    previous = _planner().parse(_plan(_step(
        tool_allowlist=["read_file", "write_file"],
        path_allowlist=["src/a.txt", "src/b.txt"],
        authorization_scope=["src/a.txt"],
    )))[0]
    replanner = AdvisorIntentPlanner.for_replan(
        previous, ("verifier:write-failed",))
    narrowed = _step(
        task_id="goal-1:step-2", step_id="step-2",
        tool_allowlist=["read_file"],
        path_allowlist=["src/a.txt"],
        authorization_scope=["src/a.txt"],
    )
    bundle = replanner.parse({**_plan(narrowed), "generation": 3})[0]

    assert bundle.engineer_envelope.tool_allowlist == ("read_file",)
    assert bundle.engineer_envelope.path_allowlist == ("src/a.txt",)


def test_replan_rejects_tool_expansion_beyond_previous_envelope():
    previous = _planner().parse(_plan(_step()))[0]
    replanner = AdvisorIntentPlanner.for_replan(
        previous, ("verifier:read-failed",))

    with pytest.raises(AdvisorPlanError, match="unauthorized tool"):
        replanner.parse({**_plan(_step(
            task_id="goal-1:step-2", step_id="step-2",
            tool_allowlist=["read_file", "write_file"],
        )), "generation": 3})


def test_replan_rejects_path_expansion_and_missing_failure_evidence():
    previous = _planner().parse(_plan(_step()))[0]
    replanner = AdvisorIntentPlanner.for_replan(
        previous, ("verifier:read-failed",))
    expanded = _step(
        task_id="goal-1:step-2", step_id="step-2",
        path_allowlist=["src/a.txt", "src/b.txt"],
        authorization_scope=["src/a.txt", "src/b.txt"],
    )
    with pytest.raises(AdvisorPlanError, match="unauthorized path"):
        replanner.parse({**_plan(expanded), "generation": 3})
    with pytest.raises(AdvisorPlanError, match="failure_evidence"):
        AdvisorIntentPlanner.for_replan(previous, ())


def test_replan_carries_or_explicitly_rebinds_engineer_prompt_profile():
    original = PromptProfile(
        prompt_id="engineer.authorization_first",
        prompt_version="1",
        model_id="gpt-6.3-astra",
        task_types=("goal_engineer",),
        template_sha256="c" * 64,
    )
    replacement = PromptProfile(
        prompt_id="engineer.privacy_first",
        prompt_version="1",
        model_id="claude-fable-5-2",
        task_types=("goal_engineer",),
        template_sha256="d" * 64,
    )
    previous = AdvisorIntentPlanner(
        goal_id="goal-1", parent_intent_hash="a" * 64, generation=2,
        authorized_tools=("read_file",), authorized_paths=("src/a.txt",),
        engineer_prompt_profile=original,
    ).parse(_plan(_step()))[0]
    step = _step(
        task_id="goal-1:step-2", step_id="step-2",
        objective="原授权范围内复核失败",
        acceptance="保留证据并完成复核",
    )
    carried = AdvisorIntentPlanner.for_replan(
        previous, ("verifier:read-failed",),
    ).parse({**_plan(step), "generation": 3})[0]
    rebound = AdvisorIntentPlanner.for_replan(
        previous, ("verifier:read-failed",),
        engineer_prompt_profile=replacement,
    ).parse({**_plan(step), "generation": 3})[0]

    assert carried.engineer_envelope.prompt_profile == original
    assert rebound.engineer_envelope.prompt_profile == replacement


@pytest.mark.parametrize("failure_evidence", ["verifier:read-failed", [""], [1]])
def test_replan_rejects_malformed_failure_evidence(failure_evidence):
    previous = _planner().parse(_plan(_step()))[0]

    with pytest.raises(AdvisorPlanError, match="failure.?evidence"):
        AdvisorIntentPlanner.for_replan(previous, failure_evidence)


def test_replan_is_only_a_pending_contract_proposal():
    previous = _planner().parse(_plan(_step()))[0]
    replanner = AdvisorIntentPlanner.for_replan(
        previous, ("verifier:read-failed",))

    assert not hasattr(replanner, "persist")
    assert not hasattr(replanner, "execute")
    assert not hasattr(replanner, "approve")
