"""契约自测工具：validate_adapter 的结构检查。"""
from __future__ import annotations

import pytest

from agent_runtime.contracts import RunStatus
from agent_runtime.task_driver import TurnDecision
from oi_core.adapter_contract import (
    assert_adapter_contract,
    is_turn_decision,
    validate_adapter,
)


class _GoodAdapter:
    def __init__(self):
        self.session_id = "s"
        self.task_id = "t"
        self.request_id = "r"

    def task_budget(self):
        return {"max_request_attempts": 1}

    def task_deadline(self):
        return None

    def build_runtime(self, *, cancel_event=None, resume_plan=None):
        return None

    def handle_result(self, result):
        return TurnDecision(True, RunStatus.COMPLETED.value)

    def handle_skip(self):
        return TurnDecision(True, "skipped")


class _MissingMethods:
    def task_budget(self):
        return {}


def test_good_adapter_has_no_violations():
    assert validate_adapter(_GoodAdapter()) == []


@pytest.mark.parametrize("name", ("session_id", "task_id", "request_id"))
def test_missing_task_identity_is_reported(name):
    adapter = _GoodAdapter()
    delattr(adapter, name)

    assert any(name in problem for problem in validate_adapter(adapter))


@pytest.mark.parametrize("value", (None, 17))
def test_non_text_task_identity_is_reported(value):
    adapter = _GoodAdapter()
    adapter.request_id = value

    assert any("request_id" in problem for problem in validate_adapter(adapter))


def test_missing_methods_are_reported():
    problems = validate_adapter(_MissingMethods())
    assert any("missing method: build_runtime" in item for item in problems)


def test_bad_task_budget_is_reported():
    class _Bad(_GoodAdapter):
        def task_budget(self):
            return "not a mapping"

    assert any("task_budget" in item for item in validate_adapter(_Bad()))


def test_bad_subtask_refs_is_reported():
    class _Bad(_GoodAdapter):
        subtask_refs = ["not-a-tuple"]

    assert any("subtask_refs" in item for item in validate_adapter(_Bad()))


def test_assert_adapter_contract_raises_with_details():
    with pytest.raises(AssertionError, match="adapter contract violations"):
        assert_adapter_contract(_MissingMethods())


def test_is_turn_decision_helper():
    assert is_turn_decision(TurnDecision(True, "done"))
    assert not is_turn_decision({"stop": True})
