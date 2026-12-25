"""C0 validity atoms: one turn, capability-bound request, budget accounting."""
from __future__ import annotations

from fake_kit import FakeModel, FakeTool, MemoryJournal, assistant

from oi_core.budget import RequestAttemptBudget
from oi_core.contracts import RunStatus
from oi_core.engine.runtime import AgentRuntime


def build(model, *, tools=None, journal=None, max_turns=1, **kwargs):
    return AgentRuntime(
        model=model,
        tools=tools or FakeTool(),
        messages=[{"role": "user", "content": "hi"}],
        journal=journal,
        max_turns=max_turns,
        **kwargs,
    )


def test_single_turn_completes():
    model = FakeModel([assistant("done")])
    journal = MemoryJournal()

    result = build(model, journal=journal, diagnostics=False).run()

    assert result.status is RunStatus.COMPLETED
    assert result.turns == 1
    assert model.complete_calls == 0
    assert model.context_calls == 1
    assert len(result.messages) == 2
    assert result.messages[-1]["role"] == "assistant"
    assert journal.finished and journal.finished[0][0] == "completed"


def test_default_single_turn_keeps_observation_without_adding_a_budget():
    model = FakeModel([assistant("done")])
    journal = MemoryJournal()
    result = build(model, journal=journal).run()

    assert result.status is RunStatus.COMPLETED and result.turns == 1
    assert model.context_calls == 1 and model.complete_calls == 0
    context = model.requests[0]["context"]
    assert callable(context.on_observation)
    assert context.max_output_tokens is None and context.reserve_attempt is None
    assert journal.finished and journal.finished[0][0] == "completed"


def test_output_limit_is_bound_by_model_capability():
    model = FakeModel([assistant("ok")], output_token_limit=64)
    budget = RequestAttemptBudget(None, 4096)

    result = build(model, request_budget=budget).run()

    assert result.status is RunStatus.COMPLETED
    assert model.context_calls == 1
    context = model.requests[0]["context"]
    assert context.max_output_tokens is not None
    assert 1 <= context.max_output_tokens <= 64


def test_token_budget_is_exhausted_before_request():
    model = FakeModel([assistant("ok")], output_token_limit=64)
    budget = RequestAttemptBudget(None, 1)

    result = build(model, request_budget=budget).run()

    assert result.status is RunStatus.BUDGET_EXCEEDED
    assert model.context_calls == 0
