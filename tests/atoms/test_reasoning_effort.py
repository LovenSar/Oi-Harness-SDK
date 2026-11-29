"""Reasoning effort is a provider-neutral request hint carried by the kernel."""
from __future__ import annotations

import pytest

from oi_core.contracts import ModelRequestContext, ModelResponse
from oi_core.engine.runtime import AgentRuntime
from oi_core.policy import AllowAllPolicy

from fake_kit import FakeTool


class RecordingModel:
    output_token_limit = 4096

    def __init__(self) -> None:
        self.contexts: list[ModelRequestContext] = []

    def complete(self, messages):
        return self._response()

    def complete_with_context(self, messages, request_context):
        self.contexts.append(request_context)
        return self._response()

    @staticmethod
    def _response() -> ModelResponse:
        return ModelResponse(text="ok",
                             history_items=({"role": "assistant", "content": "ok"},))

    def estimate_request_tokens(self, messages, output_tokens: int = 0) -> int:
        return 16

    def format_tool_results(self, results):
        return []


def _run(model: RecordingModel, **kwargs):
    runtime = AgentRuntime(model, FakeTool(), [{"role": "user", "content": "hi"}],
                           tool_specs={}, context_window_tokens=8000,
                           policy=AllowAllPolicy(), **kwargs)
    runtime.run()


def test_runtime_forwards_the_hint_into_the_request_context():
    model = RecordingModel()
    _run(model, reasoning_effort="high")

    assert model.contexts
    assert model.contexts[0].reasoning_effort == "high"


def test_absent_hint_stays_none():
    model = RecordingModel()
    _run(model)

    assert model.contexts[0].reasoning_effort is None


def test_context_rejects_blank_hint():
    with pytest.raises(ValueError, match="reasoning_effort"):
        ModelRequestContext(None, None, reasoning_effort="  ")


def test_runtime_rejects_blank_hint():
    with pytest.raises(ValueError, match="reasoning_effort"):
        AgentRuntime(RecordingModel(), FakeTool(), [], tool_specs={},
                     reasoning_effort="")


def test_unknown_levels_are_not_interpreted_by_the_kernel():
    """The kernel must not whitelist provider values; only shape is checked."""
    context = ModelRequestContext(None, None, reasoning_effort="ultra")
    assert context.reasoning_effort == "ultra"
