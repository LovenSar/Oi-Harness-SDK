"""回归：未预期异常不得穿透 run()，适配器契约缺口在构造期报错。

run() 的契约是返回 RunResult；循环内的分类处理覆盖了模型、工具与钩子异常，
但注入实现抛错、内核自身 ProtocolError 等路径此前会直接抛给调用方。
"""
from __future__ import annotations

import pytest

from agent_runtime.contracts import ModelResponse, RunStatus
from agent_runtime.engine import AgentRuntime, RuntimeHooks
from agent_runtime.policy import AllowAllPolicy


def _response(text="done"):
    return ModelResponse(text=text, tool_calls=(),
                         history_items=({"role": "assistant", "content": text},))


class _OkModel:
    def complete(self, _messages):
        return _response()

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": "ok"},)


class _NoOutputLimitModel:
    """有上下文调用与估算器，但缺 output_token_limit。"""

    def complete_with_context(self, _messages, _ctx):
        return _response()

    def estimate_request_tokens(self, _messages, _max_output_tokens):
        return 100

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": "ok"},)


class _Tools:
    def execute(self, call):
        return "ok"


def _boom(_messages, **_kwargs):
    raise RuntimeError("injected compaction boom")


def test_unhandled_exception_returns_runtime_error():
    runtime = AgentRuntime(
        _OkModel(), _Tools(), [{"role": "user", "content": "task"}],
        policy=AllowAllPolicy(), hooks=RuntimeHooks(),
        micro_compact=_boom, micro_compact_min_chars=1,
    )
    result = runtime.run()
    assert result.status is RunStatus.RUNTIME_ERROR
    assert "injected compaction boom" in result.error
    assert result.error_kind == "unhandled"
    # 注入点在 turns += 1 之前，进度应为 0。
    assert result.turns == 0
    assert result.messages[0]["content"] == "task"


def test_crash_after_first_turn_reports_progress():
    runtime = AgentRuntime(
        _OkModel(), _Tools(), [{"role": "user", "content": "task"}],
        policy=AllowAllPolicy(), hooks=RuntimeHooks(),
    )

    def boom(_items):
        raise RuntimeError("append failed")

    # _append 在模型成功之后、turns 已递增时调用，用于验证崩溃路径的进度字段。
    runtime._append = boom
    result = runtime.run()
    assert result.status is RunStatus.RUNTIME_ERROR
    assert result.turns == 1
    assert result.error_kind == "unhandled"
    assert result.messages[0]["content"] == "task"


def test_context_window_requires_output_limit_at_construction():
    with pytest.raises(ValueError, match="output_token_limit"):
        AgentRuntime(
            _NoOutputLimitModel(), _Tools(), [{"role": "user", "content": "task"}],
            policy=AllowAllPolicy(), context_window_tokens=100000,
        )
