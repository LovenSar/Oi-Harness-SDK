"""D4：trace_id / parent_run_id 链路与投影归组，旧数据兼容。"""
from __future__ import annotations

import unittest

from agent_runtime.contracts import ModelResponse
from agent_runtime.engine import AgentRuntime, RuntimeHooks
from agent_runtime.observability import trace_stream as ts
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


def _run(**kw):
    events = []
    rt = AgentRuntime(_Model(), _Tools(), [{"role": "user", "content": "t"}],
                      policy=AllowAllPolicy(), max_turns=1,
                      hooks=RuntimeHooks(on_event=events.append), **kw)
    rt.run()
    return rt, events


class TraceIdTests(unittest.TestCase):
    def test_envelope_carries_trace_and_parent(self):
        rt, events = _run()
        self.assertTrue(rt.trace_id)
        self.assertIsNone(rt.parent_run_id)
        for e in events:
            self.assertEqual(e.payload["trace_id"], rt.trace_id)
            self.assertIsNone(e.payload["parent_run_id"])

    def test_child_shares_trace_and_links_parent(self):
        parent, _ = _run()
        child, ce = _run(trace_id=parent.trace_id, parent_run_id=parent.run_id)
        self.assertEqual(child.trace_id, parent.trace_id)
        self.assertEqual(child.parent_run_id, parent.run_id)
        self.assertTrue(all(e.payload["trace_id"] == parent.trace_id for e in ce))

    def test_tree_groups_parent_child(self):
        parent, pe = _run()
        child, ce = _run(trace_id=parent.trace_id, parent_run_id=parent.run_id)
        norm = [{"run_id": e.run_id, "data": e.payload} for e in pe + ce]
        tree = ts.runtime_trace_tree(norm, parent.trace_id)
        self.assertIn(parent.run_id, tree["runs"])
        self.assertIn(child.run_id, tree["runs"])
        self.assertTrue(tree["runs"][child.run_id]["is_child"])
        self.assertFalse(tree["runs"][parent.run_id]["is_child"])

    def test_old_events_without_trace_not_matched(self):
        old = [{"run_id": "r1", "data": {"kind": "x"}}]
        self.assertEqual(ts.events_for_trace(old, "t1"), [])
        self.assertEqual(ts.runtime_trace_tree(old, "t1")["runs"], {})


if __name__ == "__main__":
    unittest.main()