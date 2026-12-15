"""回归：journal 收口统一后，关键写入点失败都以 PERSISTENCE_ERROR 终止。

每个用例对应一个收口形态：begin_run 早退、模型响应提交、工具结果提交、收尾。
失败后不得继续调用模型或执行下一批工具。
"""
from __future__ import annotations

from agent_runtime.contracts import ModelResponse, RunStatus, ToolCall
from agent_runtime.engine import AgentRuntime, RuntimeHooks
from agent_runtime.policy import AllowAllPolicy

from fake_kit import FakeModel, FakeTool, MemoryJournal, assistant


def _tool_response(call):
    return ModelResponse(
        text="", tool_calls=(call,),
        history_items=({"role": "assistant", "content": "calls"},))


def _run(fail_on, script):
    journal = MemoryJournal(fail_on=fail_on)
    model = FakeModel(script)
    tools = FakeTool()
    result = AgentRuntime(
        model, tools, [{"role": "user", "content": "task"}],
        policy=AllowAllPolicy(), hooks=RuntimeHooks(), journal=journal,
    ).run()
    return result, model, tools


def test_begin_run_failure_stops_before_model_call():
    result, model, _ = _run("begin_run", [assistant("done")])
    assert result.status is RunStatus.PERSISTENCE_ERROR
    assert model.complete_calls + model.context_calls == 0


def test_commit_model_response_failure_stops_run():
    result, model, _ = _run("commit_model_response", [assistant("done")])
    assert result.status is RunStatus.PERSISTENCE_ERROR
    assert model.complete_calls + model.context_calls == 1


def test_commit_tool_results_failure_stops_before_next_model_call():
    call = ToolCall("c1", "read_file", {"path": "a"})
    result, model, tools = _run(
        "commit_tool_results",
        [_tool_response(call), assistant("done")],
    )
    assert result.status is RunStatus.PERSISTENCE_ERROR
    assert len(tools.calls) == 1
    assert model.complete_calls + model.context_calls == 1


def test_finish_run_failure_maps_to_persistence_error():
    result, _, _ = _run("finish_run", [assistant("done")])
    assert result.status is RunStatus.PERSISTENCE_ERROR
