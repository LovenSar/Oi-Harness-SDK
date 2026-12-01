"""Unified transient model retries for 429/5xx/timeouts."""
from __future__ import annotations

import unittest

from oi_core.contracts import ModelResponse, RunStatus
from oi_core.engine import AgentRuntime
from oi_core.errors import ModelErrorKind, ModelRequestError
from oi_core.policy import AllowAllPolicy


class _Tools:
    def execute(self, call):
        raise AssertionError("no tool call expected")


class FlakyModel:
    def __init__(self, failures: int, kind=ModelErrorKind.RATE_LIMIT):
        self.failures = failures
        self.kind = kind
        self.calls = 0

    def complete(self, _messages):
        self.calls += 1
        if self.calls <= self.failures:
            raise ModelRequestError(
                "transient failure", kind=self.kind, retryable=True,
                status_code=429)
        return ModelResponse(
            text="done", tool_calls=(),
            history_items=({"role": "assistant", "content": "done"},))

    @staticmethod
    def format_tool_results(_results):
        return ()


class TransientRetryTests(unittest.TestCase):
    def _run(self, model):
        return AgentRuntime(
            model, _Tools(), [{"role": "user", "content": "hi"}],
            policy=AllowAllPolicy()).run()

    def test_rate_limit_failures_are_retried_then_succeed(self):
        model = FlakyModel(failures=2)
        result = self._run(model)
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(model.calls, 3)

    def test_server_failures_stay_with_the_adapter(self):
        # 5xx 由 provider 适配器自行重试；内核不再叠加第二层重试。
        model = FlakyModel(failures=1, kind=ModelErrorKind.SERVER)
        result = self._run(model)
        self.assertEqual(result.status, RunStatus.MODEL_ERROR)
        self.assertEqual(model.calls, 1)

    def test_retry_budget_is_bounded(self):
        model = FlakyModel(failures=10)
        result = self._run(model)
        self.assertEqual(result.status, RunStatus.MODEL_ERROR)
        self.assertEqual(model.calls, 3)


if __name__ == "__main__":
    unittest.main()
