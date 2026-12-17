"""The kernel's half of intent arbitration: trigger, budget, and the run path.

The kernel sees a repeated failing call, bounds how often a domain judge may
be asked, and routes the run either to "ask the model for a new direction"
or to the original terminal status. It never writes the question itself: the
message in the plan is exactly what the injected judge returned.
"""
from __future__ import annotations

import threading

import pytest

from oi_core.budget import RequestAttemptBudget
from oi_core.contracts import ModelResponse, RunStatus, ToolCall, ToolResult
from oi_core.engine.arbitration import (
    ArbitrationEvidence,
    ArbitrationTrigger,
    plan_arbitration,
)
from oi_core.engine.control import (
    ControlEvent,
    ControlState,
    NextAction,
    decide_next,
)
from oi_core.engine.runtime import AgentRuntime, RuntimeHooks
from oi_core.policy import AllowAllPolicy
from oi_core.tools import ToolSpec

PROBE = ToolSpec(name="probe", read_only=True, parallel_safe=True)
SPECS = {"probe": PROBE}
QUESTION = "[Direction check] state your goal and pick the better reading"


def _evidence(**overrides) -> ArbitrationEvidence:
    base = dict(trigger=ArbitrationTrigger.REPEATED_CALL, tool_name="probe",
                status="failed", error="Error: probe refused")
    base.update(overrides)
    return ArbitrationEvidence(**base)


class _AskingJudge:
    """A domain judge that always asks, and records what it was shown."""

    def __init__(self, message: str = QUESTION):
        self.message = message
        self.seen: list[ArbitrationEvidence] = []

    def arbitrate(self, evidence: ArbitrationEvidence) -> str | None:
        self.seen.append(evidence)
        return self.message


class _SilentJudge:
    """A domain judge that judges every repeat unrecoverable."""

    def arbitrate(self, evidence: ArbitrationEvidence) -> str | None:
        return None


class _RepeatModel:
    """Issues the same failing call until the run tells it to stop."""

    output_token_limit = 100

    def __init__(self, repeats: int = 99):
        self.calls = 0
        self.repeats = repeats
        self.requests: list[list[dict]] = []

    def estimate_request_tokens(self, messages, output_tokens=0):
        return 10

    def complete(self, messages):
        self.requests.append(list(messages))
        self.calls += 1
        if self.calls <= self.repeats:
            return ModelResponse(
                text="",
                tool_calls=(ToolCall(f"c{self.calls}", "probe", {}),),
                history_items=({"role": "assistant", "content": ""},))
        return ModelResponse(
            text="done",
            history_items=({"role": "assistant", "content": "done"},))

    def complete_with_context(self, messages, request_context):
        return self.complete(messages)

    def format_tool_results(self, results):
        return ({"role": "user", "content": "result"},)


class _FailingTools:
    def __init__(self, error: str = "Error: probe refused") -> None:
        self.error = error

    def execute(self, call: ToolCall) -> ToolResult:
        return ToolResult(call.id, call.name, self.error,
                          status="failed", error=self.error)


def _run(model, messages, *, events=None, **kwargs):
    hooks = RuntimeHooks(on_event=(lambda event: events.append(event))
                         if events is not None else (lambda event: None))
    kwargs.setdefault("policy", AllowAllPolicy())
    return AgentRuntime(model, _FailingTools(), messages, tool_specs=SPECS,
                         hooks=hooks, **kwargs).run()


# ── the contract ────────────────────────────────────────────────────────────


def test_the_budget_bounds_how_often_the_judge_may_be_asked():
    judge = _AskingJudge()
    assert plan_arbitration(judge, _evidence(), attempt=1,
                            attempts_allowed=1) is not None
    assert plan_arbitration(judge, _evidence(), attempt=2,
                            attempts_allowed=1) is None
    assert plan_arbitration(judge, _evidence(), attempt=0,
                            attempts_allowed=1) is None
    assert plan_arbitration(judge, _evidence(), attempt=1,
                            attempts_allowed=0) is None


def test_the_judge_sees_the_budget_facts():
    judge = _AskingJudge()
    plan = plan_arbitration(judge, _evidence(), attempt=1, attempts_allowed=2)
    assert plan is not None
    assert plan.message == QUESTION
    assert judge.seen[0].attempt == 1
    assert judge.seen[0].attempts_allowed == 2
    assert judge.seen[0].tool_name == "probe"


def test_the_judge_may_judge_a_repeat_unrecoverable():
    assert plan_arbitration(_SilentJudge(), _evidence(), attempt=1,
                            attempts_allowed=1) is None


def test_an_empty_question_is_not_a_question():
    assert plan_arbitration(_AskingJudge("   "), _evidence(), attempt=1,
                            attempts_allowed=1) is None


# ── the decision table ──────────────────────────────────────────────────────


def test_a_prepared_question_outranks_the_repeat_guard():
    decision = decide_next(ControlEvent.TOOLS_COMPLETED, ControlState(
        repeated_failing_call=True, arbitration_available=True))
    assert decision.action is NextAction.ARBITRATE
    assert decision.status is None


def test_without_a_judge_the_repeat_guard_still_stops_the_run():
    decision = decide_next(ControlEvent.TOOLS_COMPLETED,
                            ControlState(repeated_failing_call=True))
    assert decision.action is NextAction.STOP
    assert decision.status is RunStatus.RUNTIME_ERROR


def test_the_turn_cap_beats_the_question():
    decision = decide_next(ControlEvent.TOOLS_COMPLETED, ControlState(
        repeated_failing_call=True, arbitration_available=True,
        turn=3, max_turns=3, needs_followup=True))
    assert decision.action is NextAction.STOP
    assert decision.status is RunStatus.RUNTIME_ERROR


def test_cancellation_beats_the_question():
    decision = decide_next(ControlEvent.TOOLS_COMPLETED, ControlState(
        repeated_failing_call=True, arbitration_available=True, cancelled=True))
    assert decision.action is NextAction.STOP
    assert decision.status is RunStatus.CANCELLED


# ── the run path ────────────────────────────────────────────────────────────


def test_a_repeat_asks_the_model_and_keeps_running():
    messages = [{"role": "user", "content": "solve"}]
    judge = _AskingJudge()
    model = _RepeatModel(repeats=2)
    events: list = []
    result = _run(model, messages, events=events, intent_arbitrator=judge)
    assert result.status is RunStatus.COMPLETED
    assert len(judge.seen) == 1
    asked = [item for item in messages
             if item.get("role") == "user" and QUESTION in str(item.get("content"))]
    assert asked, "the question must be put back to the model"
    assert QUESTION in str(model.requests[-1][-1].get("content"))
    assert any(event.kind == "intent_arbitration" for event in events)


def test_without_a_judge_the_run_still_ends_on_the_repeat():
    messages = [{"role": "user", "content": "solve"}]
    model = _RepeatModel()
    result = _run(model, messages)
    assert result.status is RunStatus.RUNTIME_ERROR
    assert "repeated a tool call that already failed" in result.error
    assert model.calls == 2


def test_a_judge_that_refuses_keeps_the_old_terminal_behaviour():
    messages = [{"role": "user", "content": "solve"}]
    model = _RepeatModel()
    result = _run(model, messages, intent_arbitrator=_SilentJudge())
    assert result.status is RunStatus.RUNTIME_ERROR
    assert model.calls == 2


def test_no_budget_means_no_question():
    messages = [{"role": "user", "content": "solve"}]
    judge = _AskingJudge()
    model = _RepeatModel()
    result = _run(model, messages, intent_arbitrator=judge, max_arbitrations=0)
    assert result.status is RunStatus.RUNTIME_ERROR
    assert judge.seen == []


def test_the_budget_is_spent_after_one_question():
    messages = [{"role": "user", "content": "solve"}]
    judge = _AskingJudge()
    model = _RepeatModel()
    result = _run(model, messages, intent_arbitrator=judge, max_arbitrations=1)
    assert result.status is RunStatus.RUNTIME_ERROR
    assert len(judge.seen) == 1
    assert model.calls == 3


def test_the_budget_must_be_a_non_negative_integer():
    with pytest.raises(ValueError, match="max_arbitrations must be a non-negative integer"):
        AgentRuntime(_RepeatModel(), _FailingTools(), [],
                     tool_specs=SPECS, max_arbitrations=-1)
    with pytest.raises(ValueError, match="max_arbitrations must be a non-negative integer"):
        AgentRuntime(_RepeatModel(), _FailingTools(), [],
                     tool_specs=SPECS, max_arbitrations=True)


def test_a_global_stop_never_consults_the_judge():
    """Cancellation outranks the repeat guard, so the judge must not run."""
    messages = [{"role": "user", "content": "solve"}]
    judge = _AskingJudge()
    model = _RepeatModel()
    cancel = threading.Event()
    seen = {"tools": 0}

    def after_tool(context, result):
        seen["tools"] += 1
        if seen["tools"] == 2:
            cancel.set()

    result = AgentRuntime(
        model, _FailingTools(), messages, tool_specs=SPECS,
        hooks=RuntimeHooks(after_tool=after_tool), policy=AllowAllPolicy(),
        cancel_event=cancel, intent_arbitrator=judge).run()
    assert result.status is RunStatus.CANCELLED
    assert judge.seen == []


def test_a_budget_stop_preserves_its_reason_without_consulting_the_judge():
    messages = [{"role": "user", "content": "solve"}]
    judge = _AskingJudge()
    model = _RepeatModel()
    budget = RequestAttemptBudget(max_attempts=10)
    seen = {"tools": 0}

    def after_tool(context, result):
        seen["tools"] += 1
        if seen["tools"] == 2:
            budget.revoke("request_attempts")

    result = AgentRuntime(
        model, _FailingTools(), messages, tool_specs=SPECS,
        hooks=RuntimeHooks(after_tool=after_tool), policy=AllowAllPolicy(),
        request_budget=budget, intent_arbitrator=judge).run()

    assert result.status is RunStatus.BUDGET_EXCEEDED
    assert result.error == "request_attempts"
    assert judge.seen == []


def test_the_turn_cap_never_consults_the_judge():
    """With no turn left, a question could not be answered."""
    messages = [{"role": "user", "content": "solve"}]
    judge = _AskingJudge()
    model = _RepeatModel()
    result = _run(model, messages, intent_arbitrator=judge, max_turns=2)
    assert judge.seen == []
    assert result.status is RunStatus.RUNTIME_ERROR
    assert "repeated a tool call that already failed" in result.error


def test_a_judge_that_raises_keeps_the_old_terminal_behaviour():
    class _BrokenJudge:
        def arbitrate(self, evidence):
            raise RuntimeError("judge exploded")

    messages = [{"role": "user", "content": "solve"}]
    model = _RepeatModel()
    result = _run(model, messages, intent_arbitrator=_BrokenJudge())
    assert result.status is RunStatus.RUNTIME_ERROR
    assert "repeated a tool call that already failed" in result.error
    assert model.calls == 2


def test_the_arbitration_event_is_bounded_and_omits_tool_content():
    messages = [{"role": "user", "content": "solve"}]
    judge = _AskingJudge()
    model = _RepeatModel(repeats=2)
    events: list = []
    result = AgentRuntime(
        model, _FailingTools("x" * 2000), messages, tool_specs=SPECS,
        hooks=RuntimeHooks(on_event=events.append), policy=AllowAllPolicy(),
        intent_arbitrator=judge).run()

    assert result.status is RunStatus.COMPLETED
    event = next(event for event in events
                 if event.kind == "intent_arbitration")
    assert "arguments" not in event.payload
    assert "output" not in event.payload
    assert len(event.payload["error"]) == 500
