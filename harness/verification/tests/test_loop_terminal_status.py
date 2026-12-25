"""回归：重试类 continue 分支在轮次用尽时不得伪报 COMPLETED。

这些路径的共同点：loop 在 continue 前不设终态，若本轮恰好是最后一轮，
while 条件直接退出，status 保持初值 COMPLETED。此文件锁定「不得伪完成」。
"""
from __future__ import annotations

import pytest

from oi_core.contracts import ModelResponse, ProtocolError, RunResult, RunStatus
from oi_core.engine import AgentRuntime, RuntimeHooks
from oi_core.errors import ModelErrorKind, ModelRequestError
from oi_core.policy import AllowAllPolicy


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


@pytest.mark.parametrize(
    ("failure_usage", "turns", "limit", "expected"),
    [
        ((2, 13, 2), 1, None, (2, 13, 2, None)),
        ((2, 13, 2), 2, None, (3, 23, 6, None)),
        ((2, 13, 2), 2, 3, (2, 23, 6, None)),
        ((2, None, 2), 2, None, (3, None, 6, None)),
        ((2, 13, None), 2, None, (3, 23, None, None)),
        ((0, None, None), 2, None, (1, 10, 4, 3)),
        ((1, 0, 0), 1, None, (1, 0, 0, None)),
        ((2, 0, 2), 2, None, (3, 10, 6, 3)),
    ],
)
def test_context_limit_accounting(failure_usage, turns, limit, expected):
    # 覆盖 usage 完整性、单轮失败、两轮恢复与请求尝试预算。
    failure = ModelRequestError(
        "context length exceeded",
        kind=ModelErrorKind.CONTEXT_LIMIT,
        request_attempts=failure_usage[0],
        input_tokens=failure_usage[1],
        output_tokens=failure_usage[2],
    )
    response = ModelResponse(
        text="ok",
        input_tokens=10,
        output_tokens=4,
        metrics={"cache_read_tokens": 3},
    )

    class Model(_ContextLimitModel):
        def __init__(self):
            self.calls = 0

        def complete_with_context(self, _messages, ctx):
            if ctx.reserve_attempt is not None:
                assert ctx.reserve_attempt()
            self.calls += 1
            if self.calls == 1:
                raise failure
            return response

    events = []
    result = AgentRuntime(
        Model(),
        _Tools(),
        [{"role": "user", "content": "task"}],
        policy=AllowAllPolicy(),
        hooks=RuntimeHooks(on_event=events.append),
        max_turns=turns,
        context_window_tokens=100000,
        max_request_attempts=limit,
    ).run()
    (summary,) = [event.payload for event in events if event.kind == "run_summary"]

    assert result.status is (
        RunStatus.MODEL_ERROR if turns == 1 else RunStatus.COMPLETED
    )
    assert (
        result.request_attempts,
        result.input_tokens,
        result.output_tokens,
        summary["cache_read_tokens"],
    ) == expected
    assert result.usage_complete is (None not in expected[1:3])
    assert summary["model_calls"] == turns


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


@pytest.mark.parametrize("compaction", [False, True], ids=["run", "compaction"])
@pytest.mark.parametrize(
    ("input_tokens", "cache_tokens", "cache_rate", "usage_complete"),
    [
        (100, None, None, True),
        (0, 80, 0.8, True),
        (None, None, None, False),
    ],
)
def test_cache_usage_error_marks_missing_cache_details_in_both_paths(
    compaction, input_tokens, cache_tokens, cache_rate, usage_complete
):
    class _CacheUsageErrorModel(_ContextLimitModel):
        def __init__(self):
            self.calls = 0

        def complete_with_context(self, _messages, ctx):
            if ctx.reserve_attempt is not None:
                assert ctx.reserve_attempt()
            self.calls += 1
            if self.calls == 1:
                raise ModelRequestError(
                    "temporary",
                    kind=ModelErrorKind.TIMEOUT,
                    retryable=True,
                    retry_after=0,
                    input_tokens=input_tokens,
                    output_tokens=2,
                    request_attempts=1,
                )
            return ModelResponse(
                text="ok",
                input_tokens=100,
                output_tokens=4,
                metrics={"cache_read_tokens": 80},
            )

    model = _CacheUsageErrorModel()
    events = []
    runtime = AgentRuntime(
        model,
        _Tools(),
        [{"role": "user", "content": "task"}],
        policy=AllowAllPolicy(),
        hooks=RuntimeHooks(on_event=events.append),
        max_turns=2,
        max_model_tokens=50000,
        context_window_tokens=100000,
    )

    if compaction:
        from oi_core.engine.loop import _RunTotals

        runtime._active_run_totals = totals = _RunTotals()
        for call_index in range(2):
            try:
                runtime._complete_compaction_model(
                    [{"role": "user", "content": "summary"}],
                    summary_chars=15,
                )
            except ModelRequestError as exc:
                assert call_index == 0
                assert exc.kind == ModelErrorKind.TIMEOUT
            else:
                assert call_index == 1
        summary = runtime._usage_payload(totals, [], 0.1)
    else:
        result = runtime.run()
        assert result.status is RunStatus.COMPLETED
        summary, = [
            event.payload for event in events if event.kind == "run_summary"
        ]

    assert model.calls == 2
    assert summary.get("cache_read_tokens") == cache_tokens
    assert summary.get("cache_hit_rate") == cache_rate
    assert summary.get("usage_complete") is usage_complete
