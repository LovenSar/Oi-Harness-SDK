from __future__ import annotations

import json

import pytest

from oi_core.contracts import PromptProfile
from oi_core.goal import GoalContractBundle
from oi_core.orchestration.intent_planner import AdvisorIntentPlanner, AdvisorPlanError


def _planner() -> AdvisorIntentPlanner:
    return AdvisorIntentPlanner(
        goal_id="goal-1",
        parent_intent_hash="a" * 64,
        generation=2,
        authorized_tools=("read_file", "write_file"),
        authorized_paths=("src/a.txt", "src/b.txt"),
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
