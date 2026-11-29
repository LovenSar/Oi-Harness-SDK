"""回归：重试类 continue 分支在轮次用尽时不得伪报 COMPLETED。

这些路径的共同点：loop 在 continue 前不设终态，若本轮恰好是最后一轮，
while 条件直接退出，status 保持初值 COMPLETED。此文件锁定「不得伪完成」。
"""
from __future__ import annotations

import pytest

from agent_runtime.contracts import ModelResponse, ProtocolError, RunResult, RunStatus
from agent_runtime.engine import AgentRuntime, RuntimeHooks
from agent_runtime.errors import ModelErrorKind, ModelRequestError
from agent_runtime.policy import AllowAllPolicy


def _response(text="done", finish_reason="stop"):
    return ModelResponse(text=text, tool_calls=(),
                         history_items=({"role": "assistant", "content": text},),
                         finish_reason=finish_reason)


class _TimeoutModel:
    def complete(self, _messages):
        raise ModelRequestError("simulated timeout", kind=ModelErrorKind.TIMEOUT,
                                retryable=True)

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": "ok"},)


class _OkModel:
    def complete(self, _messages):
        return _response("fallback answer")

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": "ok"},)


class _FlakyModel:
    """第一次超时，第二次成功。"""

    def __init__(self):
        self.calls = 0

    def complete(self, _messages):
        self.calls += 1
        if self.calls == 1:
            raise ModelRequestError("simulated timeout",
                                    kind=ModelErrorKind.TIMEOUT, retryable=True)
        return _response("recovered")

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": "ok"},)


class _ContextLimitModel:
    output_token_limit = 4096

    def complete_with_context(self, _messages, _ctx):
        raise ModelRequestError("context length exceeded",
                                kind=ModelErrorKind.CONTEXT_LIMIT)

    def complete(self, _messages):
        raise ModelRequestError("context length exceeded",
                                kind=ModelErrorKind.CONTEXT_LIMIT)

    def estimate_request_tokens(self, _messages, _max_output_tokens):
        return 100

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": "ok"},)


class _TruncatingModel:
    output_token_limit = 256

    def complete(self, _messages):
        return _response("partial", finish_reason="length")

    def complete_with_context(self, _messages, _ctx):
        return _response("partial", finish_reason="length")

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": "ok"},)


class _Tools:
    def execute(self, call):
        return "ok"


def _run(model, *, max_turns=1, **kwargs):
    return AgentRuntime(model, _Tools(), [{"role": "user", "content": "task"}],
                        policy=AllowAllPolicy(), hooks=RuntimeHooks(),
                        max_turns=max_turns, **kwargs).run()


def test_retry_at_turn_limit_is_model_error():
    result = _run(_TimeoutModel(), fallback_model=_OkModel(),
                  fallback_threshold=3)
    assert result.status is RunStatus.MODEL_ERROR
    assert result.error


def test_fallback_switch_at_turn_limit_is_model_error():
    result = _run(_TimeoutModel(), fallback_model=_OkModel(),
                  fallback_threshold=1)
    assert result.status is RunStatus.MODEL_ERROR
    assert result.error


def test_compaction_retry_at_turn_limit_is_model_error():
    result = _run(_ContextLimitModel(), context_window_tokens=100000)
    assert result.status is RunStatus.MODEL_ERROR
    assert result.error


def test_truncation_escalation_at_turn_limit_is_incomplete():
    result = _run(_TruncatingModel())
    assert result.status is RunStatus.INCOMPLETE
    assert result.error


def test_truncation_continuation_at_turn_limit_is_incomplete():
    result = _run(_TruncatingModel(), max_turns=2)
    assert result.status is RunStatus.INCOMPLETE
    assert result.error


def test_plain_text_at_turn_limit_stays_completed():
    result = _run(_OkModel())
    assert result.status is RunStatus.COMPLETED
    assert result.error == ""


def test_completed_result_with_error_is_rejected():
    with pytest.raises(ProtocolError):
        RunResult(RunStatus.COMPLETED, [], 0, (), (), "leftover failure text")


def test_success_after_retry_clears_error_fields():
    result = _run(_FlakyModel(), max_turns=2, fallback_model=_OkModel(),
                  fallback_threshold=3)
    assert result.status is RunStatus.COMPLETED
    assert result.error == ""
    assert result.error_kind == ""
    assert result.retryable is None
