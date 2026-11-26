"""A1：输出截断分级续作（escalate 一次，再断点续作，上限 2）。"""
from __future__ import annotations

import unittest

from agent_runtime.budget import RequestAttemptBudget
from agent_runtime.contracts import ModelResponse, RunStatus
from agent_runtime.domains.ctf import CTFModelAdapter
from agent_runtime.domains.ctf_model_client import ModelClient
from agent_runtime.domains.ctf_usage import UsageMeter
from agent_runtime.engine import AgentRuntime
from agent_runtime.errors import ModelRequestError
from agent_runtime.policy import AllowAllPolicy


def _response(text="", finish_reason="stop"):
    return ModelResponse(
        text=text,
        history_items=({"role": "assistant", "content": text},),
        finish_reason=finish_reason,
    )


class _Scripted:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def complete(self, messages):
        self.requests.append(list(messages))
        return self.responses.pop(0)


class _ContextScripted(_Scripted):
    output_token_limit = 80

    def __init__(self, *responses, output_token_limit=80):
        super().__init__(*responses)
        self.output_token_limit = output_token_limit
        self.contexts = []

    def complete_with_context(self, messages, request_context):
        self.requests.append(list(messages))
        self.contexts.append(request_context)
        if request_context.reserve_attempt is not None and not request_context.reserve_attempt():
            raise ModelRequestError(
                "model request attempt budget exhausted",
                kind="budget_exceeded", request_attempts=0)
        return self.responses.pop(0)


def _run(model, messages, **kwargs):
    kwargs.setdefault("policy", AllowAllPolicy())
    return AgentRuntime(model, _Tools(), messages, **kwargs).run()


class _Tools:
    def execute(self, call):
        return "ok"


def _continuation_count(messages):
    return sum(
        1 for item in messages
        if item.get("role") == "user"
        and "从断点继续" in str(item.get("content") or "")
        and "不要重复已输出内容" in str(item.get("content") or "")
    )


class OutputTruncationRecoveryTests(unittest.TestCase):
    def test_continuation_then_complete_text(self):
        messages = [{"role": "user", "content": "solve"}]
        model = _Scripted(
            _response("partial", "length"),
            _response("done"),
        )
        result = _run(model, messages)
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(len(model.requests), 2)
        self.assertEqual(_continuation_count(messages), 1)
        self.assertEqual(messages[0]["content"], "solve")

    def test_two_continuations_then_incomplete(self):
        messages = [{"role": "user", "content": "solve"}]
        model = _Scripted(
            _response("a", "length"),
            _response("b", "max_tokens"),
            _response("c", "length"),
        )
        result = _run(model, messages)
        self.assertEqual(result.status, RunStatus.INCOMPLETE)
        self.assertLessEqual(_continuation_count(messages), 2)
        self.assertEqual(_continuation_count(messages), 2)
        self.assertLessEqual(result.turns, 4)
        self.assertEqual(len(model.requests), 3)
        self.assertFalse(model.responses)

    def test_continuation_consumes_attempts_and_budget_stops(self):
        messages = [{"role": "user", "content": "solve"}]
        model = _ContextScripted(
            _response("a", "length"),
            _response("b", "length"),
            _response("done"),
            output_token_limit=None,
        )
        runtime = AgentRuntime(
            model, _Tools(), messages, policy=AllowAllPolicy(), max_request_attempts=5)
        result = runtime.run()
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(runtime.request_budget.attempts_used, 3)
        self.assertEqual(len(model.requests), 3)

        blocked = [{"role": "user", "content": "solve"}]
        limited = _ContextScripted(
            _response("a", "length"),
            _response("should-not-run"),
            output_token_limit=None,
        )
        stopped = AgentRuntime(
            limited, _Tools(), blocked, policy=AllowAllPolicy(), max_request_attempts=1).run()
        self.assertEqual(stopped.status, RunStatus.BUDGET_EXCEEDED)
        self.assertEqual(limited.contexts[0].reserve_attempt is not None, True)
        self.assertEqual(len(limited.requests), 1)
        self.assertIn("attempt", stopped.error)

    def test_escalate_retries_same_request_once(self):
        messages = [{"role": "user", "content": "solve"}]
        model = _ContextScripted(
            _response("partial", "length"),
            _response("done"),
        )
        result = _run(model, messages, max_request_attempts=4)
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(len(model.requests), 2)
        self.assertEqual(model.requests[0], model.requests[1])
        self.assertIsNone(model.contexts[0].max_output_tokens)
        self.assertEqual(model.contexts[1].max_output_tokens, 160)
        self.assertEqual(_continuation_count(messages), 0)

    def test_adapter_passes_finish_reason(self):
        seen = {}

        def transport(url, key, method, payload, timeout, headers=None):
            seen["payload"] = payload
            return {
                "choices": [{
                    "finish_reason": "length",
                    "message": {"role": "assistant", "content": "partial"},
                }],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            }

        meter = UsageMeter()
        client = ModelClient(
            meter=meter,
            transport=transport,
            environ={
                "LLM_API_KEY": "test-key",
                "LLM_MODEL": "m",
                "LLM_BASE_URL": "https://example.test/v1",
            },
        )
        text, err = client.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(text, "partial")
        self.assertIsNone(err)
        self.assertEqual(client.last_finish_reason, "length")
        self.assertEqual(meter.snapshot()["finish_reason"], "length")
        adapter = CTFModelAdapter(
            lambda _messages, **_kwargs: ("partial", None),
            lambda _text: [],
            read_only_tools=frozenset(),
            usage_snapshot=lambda: {"finish_reason": "length", "request_attempts": 1,
                                    "input_tokens": 3, "output_tokens": 2},
        )
        response = adapter.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(response.finish_reason, "length")
        self.assertFalse(response.incomplete)

    def test_exhausted_budget_does_not_skip_admission(self):
        budget = RequestAttemptBudget(max_attempts=1)
        self.assertTrue(budget.reserve_attempt())
        self.assertFalse(budget.reserve_attempt())
        self.assertEqual(budget.exhausted_reason, "request_attempts")


if __name__ == "__main__":
    unittest.main()
