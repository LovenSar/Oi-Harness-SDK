"""D5：运行期模型 fallback——连续连接失败达阈值切换，未配置保持现状。"""
from __future__ import annotations

import unittest

from oi_core.contracts import ModelResponse, RunStatus
from oi_core.engine import AgentRuntime, RuntimeHooks
from oi_core.errors import ModelErrorKind, ModelRequestError
from oi_core.model_capabilities import resolve_model_capabilities
from oi_core.policy import AllowAllPolicy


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


class _WindowModel(_OkModel):
    output_token_limit = 128

    def __init__(self, window, fail=False):
        self.window = window
        self.fail = fail
        self.discoveries = 0
        self.requests = []

    def discover(self):
        self.discoveries += 1
        return resolve_model_capabilities(catalog={"context_window_tokens": self.window})

    def estimate_request_tokens(self, messages, max_output_tokens):
        return 50 + max_output_tokens

    def complete_with_context(self, messages, context):
        self.requests.append(context)
        if self.fail:
            return _FailModel().complete(messages)
        return _response()


def _run(fallback, threshold=2):
    events = []
    rt = AgentRuntime(_FailModel(), _Tools(), [{"role": "user", "content": "t"}],
                      policy=AllowAllPolicy(), max_turns=6,
                      fallback_model=fallback, fallback_threshold=threshold,
                      hooks=RuntimeHooks(on_event=events.append))
    result = rt.run()
    return result, events


class ModelFallbackTests(unittest.TestCase):
    def test_automatic_window_follows_fallback_and_recalculates_output_room(self):
        primary, secondary = _WindowModel(4096, fail=True), _WindowModel(100)
        rt = AgentRuntime(primary, _Tools(), [{"role": "user", "content": "hi"}],
                          policy=AllowAllPolicy(), fallback_model=secondary, fallback_threshold=1,
                          max_turns=4, micro_compact_window_ratio=0.5)
        self.assertEqual(rt.context_window_tokens, 4096)
        self.assertEqual(secondary.discoveries, 0)
        self.assertEqual(rt.run().status, RunStatus.COMPLETED)
        self.assertEqual((rt.context_window_tokens, rt.compact_budget_tokens), (100, 100))
        self.assertEqual(rt._micro_compact_min_tokens, 50)
        self.assertEqual(secondary.requests[0].capabilities.context_window_tokens, 100)
        self.assertEqual(secondary.requests[0].max_output_tokens, 50)
        self.assertEqual((primary.discoveries, secondary.discoveries), (1, 1))

    def test_snapshot_and_explicit_window_do_not_query_the_catalog(self):
        model = _WindowModel(5000)
        caps = resolve_model_capabilities(catalog={"context_window_tokens": 3000})
        for kwargs, expected in [
            ({"model_capabilities": caps}, (3000, 3000)),
            ({"context_window_tokens": 2000, "compact_budget_tokens": 900}, (2000, 900)),
            ({"context_window_tokens": 2000, "model_capabilities": caps}, (2000, 2000)),
        ]:
            rt = AgentRuntime(model, _Tools(), [], **kwargs)
            self.assertEqual((rt.context_window_tokens, rt.compact_budget_tokens), expected)
        self.assertEqual(model.discoveries, 0)
        class Legacy(_OkModel):
            @property
            def output_token_limit(self):
                raise AssertionError("no context hooks")

        self.assertIsNone(AgentRuntime(Legacy(), _Tools(), [], model_capabilities=caps).context_window_tokens)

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
