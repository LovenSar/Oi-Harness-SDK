"""B7：MicroCompact 空闲时间触发（缓存过期感知），clock 可注入、异常退化体量。"""
from __future__ import annotations

import unittest
from unittest import mock

from agent_runtime.contracts import ModelResponse
from agent_runtime.engine import AgentRuntime, RuntimeHooks
from agent_runtime.engine import run_loop as _run_loop
from agent_runtime.policy import AllowAllPolicy


def _response(text="done"):
    return ModelResponse(text=text, tool_calls=(),
                         history_items=({"role": "assistant", "content": text},))


class _Model:
    def complete(self, _messages):
        return _response()

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": "ok"},)


class _Tools:
    def execute(self, call):
        return "ok"


def _messages(n=10):
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "t"}]
    for i in range(n):
        msgs.append({"role": "assistant", "content": f'{{"tool":"bash","command":"c{i}"}}'})
        msgs.append({"role": "tool", "tool_call_id": f"c{i}", "content": f"r{i}"})
    return msgs


class MicroIdleTests(unittest.TestCase):
    def _run(self, last_at, clock):
        events = []
        rt = AgentRuntime(_Model(), _Tools(), _messages(),
                          policy=AllowAllPolicy(), max_turns=1,
                          hooks=RuntimeHooks(on_event=events.append))
        rt._clock = clock
        rt._last_assistant_at = last_at
        with mock.patch.object(_run_loop, "MICRO_COMPACT_IDLE_SECS", 10):
            rt.run()
        return [e for e in events if e.kind == "context_compacted"]

    def test_idle_expired_triggers_micro_even_below_volume(self):
        comp = self._run(0.0, lambda: 1000.0)
        self.assertTrue(comp)
        self.assertEqual(comp[0].payload["trigger"], "micro")

    def test_not_expired_below_volume_no_micro(self):
        comp = self._run(995.0, lambda: 1000.0)
        self.assertEqual(comp, [])

    def test_clock_failure_falls_back_without_error(self):
        def bad():
            raise RuntimeError("no clock")
        comp = self._run(0.0, bad)
        self.assertEqual(comp, [])  # 体量未达阈值，退化后不触发且不抛错


if __name__ == "__main__":
    unittest.main()