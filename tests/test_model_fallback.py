"""D5：运行期模型 fallback——连续连接失败达阈值切换，未配置保持现状。"""
from __future__ import annotations

import unittest

from agent_runtime.contracts import ModelResponse, RunStatus
from agent_runtime.engine import AgentRuntime, RuntimeHooks
from agent_runtime.errors import ModelErrorKind, ModelRequestError
from agent_runtime.policy import AllowAllPolicy


def _response(text="done"):
    return ModelResponse(text=text, tool_calls=(),
                         history_items=({"role": "assistant", "content": text},))


class _FailModel:
    def complete(self, _messages):
        raise ModelRequestError("conn down", kind=ModelErrorKind.CONNECTION,
                                retryable=True)

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": "ok"},)


class _OkModel:
    def complete(self, _messages):
        return _response()

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": "ok"},)


class _Tools:
    def execute(self, call):
        return "ok"


def _run(fallback, threshold=2):
    events = []
    rt = AgentRuntime(_FailModel(), _Tools(), [{"role": "user", "content": "t"}],
                      policy=AllowAllPolicy(), max_turns=6,
                      fallback_model=fallback, fallback_threshold=threshold,
                      hooks=RuntimeHooks(on_event=events.append))
    result = rt.run()
    return result, events


class ModelFallbackTests(unittest.TestCase):
    def test_switches_after_threshold_and_completes(self):
        result, events = _run(_OkModel())
        fb = [e for e in events if e.kind == "model_fallback"]
        self.assertEqual(len(fb), 1)
        self.assertEqual(fb[0].payload["threshold"], 2)
        self.assertEqual(result.status, RunStatus.COMPLETED)

    def test_no_fallback_keeps_current_failure(self):
        result, events = _run(None)
        self.assertEqual([e for e in events if e.kind == "model_fallback"], [])
        self.assertEqual(result.status, RunStatus.MODEL_ERROR)


if __name__ == "__main__":
    unittest.main()