from __future__ import annotations

from agent_runtime.domains.ctf_router.strategy import build_plan


def test_web_plan_has_a_goal_technique_and_success_signal():
    plan = build_plan("W1", category="web", mode="interactive", flag_count=1)
    assert "web surface" in plan.objective.lower()
    assert plan.technique == "web-surface"
    assert plan.technique_for(1) == "web-surface"
    assert "platform accepts" in plan.mission().lower()


def test_local_reverse_plan_says_not_to_hold_a_live_slot():
    plan = build_plan("R1", category="reverse", mode="local")
    assert plan.mode == "local"
    assert "do not hold a live slot" in plan.objective.lower()
    assert "artifact" in plan.success_signal.lower()


def test_unknown_category_falls_back_to_misc_protocol_plan():
    plan = build_plan("X1", category="", mode="interactive")
    assert plan.category == "misc"
    assert "protocol" in plan.objective.lower()
