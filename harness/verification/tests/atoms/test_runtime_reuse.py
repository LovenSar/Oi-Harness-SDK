"""Runtime 复用契约：一次实例只跑一次 run，终态后重入立即失败且不调模型。"""
from __future__ import annotations

from oi_core.contracts import RunStatus
from oi_core.engine.runtime import AgentRuntime
from oi_core.policy import AllowAllPolicy

from fake_kit import FakeModel, FakeTool, assistant


def _runtime(model: FakeModel, messages: list[dict]) -> AgentRuntime:
    return AgentRuntime(model, FakeTool(), messages,
                        policy=AllowAllPolicy(), tool_specs={})


def test_second_run_on_a_completed_runtime_fails_without_a_model_call():
    model = FakeModel([assistant("ok")])
    runtime = _runtime(model, [{"role": "user", "content": "go"}])
    assert runtime.run().status is RunStatus.COMPLETED
    calls_after_first = model.complete_calls + model.context_calls

    second = runtime.run()

    assert second.status is RunStatus.RUNTIME_ERROR
    assert second.error_kind == "lifecycle"
    assert "already finished" in second.error
    assert "Completed" in second.error
    assert model.complete_calls + model.context_calls == calls_after_first


def test_a_fresh_runtime_continues_the_session_messages():
    model = FakeModel([assistant("first"), assistant("second")])
    first = _runtime(model, [{"role": "user", "content": "go"}])
    assert first.run().status is RunStatus.COMPLETED

    second = _runtime(model, first.messages)
    result = second.run()

    assert result.status is RunStatus.COMPLETED
    roles = [message["role"] for message in result.messages]
    assert roles == ["user", "assistant", "assistant"]
