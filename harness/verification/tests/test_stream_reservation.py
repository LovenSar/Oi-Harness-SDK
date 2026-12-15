"""D8：流式协议签名预留——默认整响应，不向请求体写 stream:true。"""
from __future__ import annotations

import inspect
import unittest

from agent_runtime.domains.ctf_model_client import ModelClient
from agent_runtime.engine import AgentRuntime
from agent_runtime.engine.tool_batch import ToolExecutionMixin
from agent_runtime.policy import AllowAllPolicy


class _Model:
    def complete(self, _messages):
        from agent_runtime.contracts import ModelResponse
        return ModelResponse(text="done", tool_calls=(), history_items=())


class _Tools:
    def execute(self, call):
        return "ok"


class StreamReservationTests(unittest.TestCase):
    def test_signatures_reserve_stream_default_false(self):
        for fn in (ModelClient.complete, ToolExecutionMixin._execute_calls,
                   ToolExecutionMixin._execute_batch):
            param = inspect.signature(fn).parameters.get("stream")
            self.assertIsNotNone(param, fn.__qualname__)
            self.assertIs(param.default, False)

    def test_complete_stream_true_sends_whole_response_no_stream_flag(self):
        captured = {}

        def transport(url, key, method, payload, timeout, headers=None):
            captured.update(payload)
            return {"choices": [{"message": {"content": "hi"},
                                 "finish_reason": "stop"}]}

        client = ModelClient(transport=transport, environ={
            "LLM_API_KEY": "k", "LLM_MODEL": "m",
            "LLM_BASE_URL": "https://example.invalid/v1"})
        text, failure = client.complete([{"role": "user", "content": "t"}],
                                        stream=True)
        self.assertIsNone(failure)
        self.assertEqual(text, "hi")
        self.assertNotIn("stream", captured)

    def test_execute_calls_stream_flag_keeps_batch_semantics(self):
        rt = AgentRuntime(_Model(), _Tools(), [{"role": "user", "content": "t"}],
                          policy=AllowAllPolicy(), max_turns=1)
        self.assertEqual(rt._execute_calls([], stream=True),
                         rt._execute_calls([]))


if __name__ == "__main__":
    unittest.main()