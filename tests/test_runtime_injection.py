"""A4：压缩回调与 uuid 工厂可注入，默认实现不变。"""
from __future__ import annotations

import json
import unittest

from agent_runtime.contracts import ModelResponse, RunStatus
from agent_runtime.engine import AgentRuntime, RuntimeHooks
from oi_core.engine import loop as run_loop_module
from agent_runtime.policy import AllowAllPolicy


def _done():
    return ModelResponse(text="done", history_items=({"role": "assistant", "content": "done"},))


class _Model:
    output_token_limit = 80

    def complete(self, _messages):
        return _done()

    @staticmethod
    def estimate_request_tokens(messages, max_output_tokens=0):
        encoded = json.dumps(list(messages), ensure_ascii=False).encode("utf-8")
        return len(encoded) + 16 + int(max_output_tokens or 0)

    def complete_with_context(self, _messages, _context):
        return _done()


class _Tools:
    def execute(self, _call):
        return "ok"


class RuntimeInjectionTests(unittest.TestCase):
    def test_uuid_factory_is_used_for_run_and_turn_ids(self):
        values = []

        def factory():
            value = f"id-{len(values)}"
            values.append(value)
            return value

        seen = []
        runtime = AgentRuntime(
            _Model(), _Tools(), [{"role": "user", "content": "task"}],
            policy=AllowAllPolicy(), session_id="sess", uuid_factory=factory,
            hooks=RuntimeHooks(on_event=lambda event: seen.append(event.turn_id)))
        self.assertEqual(runtime.run_id, "id-0")
        result = runtime.run()
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertIn("id-1", seen)
        self.assertTrue(all(item.startswith("id-") for item in values))

    def test_default_uuid_factory_stays_unique_hex(self):
        first = AgentRuntime(
            _Model(), _Tools(), [{"role": "user", "content": "task"}],
            policy=AllowAllPolicy(), session_id="sess")
        second = AgentRuntime(
            _Model(), _Tools(), [{"role": "user", "content": "task"}],
            policy=AllowAllPolicy(), session_id="sess")
        self.assertNotEqual(first.run_id, second.run_id)
        self.assertTrue(all(char in "0123456789abcdef" for char in first.run_id))
        self.assertGreaterEqual(len(first.run_id), 16)

    def test_compaction_callbacks_receive_the_request_messages(self):
        seen = []

        def micro(messages, keep_recent=8):
            seen.append(("micro", len(messages), keep_recent))
            return list(messages), False

        def auto(messages, **kwargs):
            seen.append(("auto", len(messages), kwargs.get("compact_ratio")))
            return list(messages), False, None

        def fit(messages, _predicate, **_kwargs):
            seen.append(("fit", len(messages)))
            return list(messages), False, None

        old = run_loop_module.MICRO_COMPACT_MIN_CHARS
        run_loop_module.MICRO_COMPACT_MIN_CHARS = 1
        try:
            result = AgentRuntime(
                _Model(), _Tools(), [{"role": "user", "content": "task"}],
                policy=AllowAllPolicy(), context_window_tokens=5000,
                micro_compact=micro, auto_compact=auto, compact_to_fit=fit,
            ).run()
        finally:
            run_loop_module.MICRO_COMPACT_MIN_CHARS = old
        self.assertEqual(result.status, RunStatus.COMPLETED)
        kinds = [item[0] for item in seen]
        self.assertEqual(kinds, ["micro", "auto", "fit"])
        self.assertGreaterEqual(seen[0][1], 1)
        self.assertEqual(seen[0][2], run_loop_module.MICRO_COMPACT_KEEP_RECENT)


if __name__ == "__main__":
    unittest.main()
