from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent_runtime.contracts import RuntimeEvent  # noqa: E402
from agent_runtime.domains.ctf_router.board import RouterBoard  # noqa: E402
from agent_runtime.observability import trace_stream  # noqa: E402
from agent_runtime.storage import SQLiteRuntimeStore  # noqa: E402


class RuntimeTraceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "runtime.sqlite3"
        self.store = SQLiteRuntimeStore(self.path)
        self.store.create_session("s1", {})
        self.store.begin_run("s1", "r1")

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def _append(self, sequence: int, kind: str, turn_id: str, **payload) -> None:
        self.store.append_event(RuntimeEvent(
            event_id=f"e{sequence}", session_id="s1", run_id="r1",
            turn_id=turn_id, sequence=sequence, kind=kind, payload=payload))

    def _seed_run(self) -> None:
        self._append(1, "model_started", "t1", turn=1, message_count=4,
                     estimated_request_tokens=900)
        self._append(2, "tool_started", "t1", call_id="c1", name="bash", ordinal=1)
        self._append(3, "tool_completed", "t1", call_id="c1", name="bash",
                     status="completed", duration_seconds=1.25, output_chars=42)
        self._append(4, "model_completed", "t1", turn=1, input_tokens=900,
                     output_tokens=120, duration_seconds=2.5, finish_reason="tool-calls")
        self.store.finish_run("s1", "r1", "completed", {"turns": 1})

    def test_page_normalizes_types_and_keeps_session_local_sequence(self):
        self._seed_run()
        page = trace_stream.runtime_trace_page(self.path, "s1", 0, 10)
        self.assertTrue(page["available"])
        # run_started / run_finished 随 begin_run / finish_run 同事务落库，
        # 占据 seq 1 与末位；中间四条仍是模型/工具生命周期事件。
        self.assertEqual([event["type"] for event in page["events"]],
                         ["run/start", "step/start", "tool/call", "tool/result",
                          "step/end", "run/end"])
        self.assertEqual([event["seq"] for event in page["events"]], [1, 2, 3, 4, 5, 6])
        self.assertEqual([event["turn"] for event in page["events"]], [0, 1, 1, 1, 1, None])
        self.assertEqual(page["events"][1]["lane"], 1)
        self.assertEqual(page["events"][2]["lane"], 2)
        self.assertEqual(page["cursor"], 6)
        self.assertFalse(page["has_more"])

    def test_page_loads_the_tail_then_pages_forward(self):
        self._seed_run()
        tail = trace_stream.runtime_trace_page(self.path, "s1", 0, 2)
        self.assertEqual([event["seq"] for event in tail["events"]], [5, 6])
        self.assertTrue(tail["has_older"])
        self.assertFalse(tail["has_more"])
        forward = trace_stream.runtime_trace_page(self.path, "s1", 2, 2)
        self.assertEqual([event["seq"] for event in forward["events"]], [3, 4])
        self.assertTrue(forward["has_more"])

    def test_rows_pair_model_and_tool_lifecycles_without_inventing_time(self):
        self._seed_run()
        page = trace_stream.runtime_trace_page(self.path, "s1", 0, 10)
        rows = page["rows"]
        # 首尾 system 行为 run_started / run_finished 生命周期行；配对测点取 message/tool。
        self.assertEqual([row["kind"] for row in rows], ["system", "message", "tool", "system"])
        model = next(row for row in rows if row["kind"] == "message")
        tool = next(row for row in rows if row["kind"] == "tool")
        self.assertEqual(model["turn"], 1)
        self.assertEqual(model["timeSeconds"], 2.5)
        self.assertEqual(model["output"], 120)
        self.assertEqual(model["phase"], "end")
        self.assertEqual(tool["callId"], "c1")
        self.assertEqual(tool["timeSeconds"], 1.25)
        self.assertEqual(tool["result"], "completed")
        self.assertEqual(tool["phase"], "end")
        self.assertFalse(tool["isError"])

    def test_rows_expose_model_thinking_and_tool_arguments(self):
        self._append(1, "model_started", "t1", turn=1)
        self._append(2, "tool_started", "t1", call_id="c1", name="bash",
                     arguments='{"command": "id"}')
        self._append(3, "tool_completed", "t1", call_id="c1", name="bash",
                     status="completed", duration_seconds=0.1,
                     output_preview="uid=0(root)")
        self._append(4, "model_completed", "t1", turn=1, input_tokens=10,
                     output_tokens=2, reasoning="look at the header",
                     text="checking")
        page = trace_stream.runtime_trace_page(self.path, "s1", 0, 10)
        model = next(row for row in page["rows"] if row["kind"] == "message")
        tool = next(row for row in page["rows"] if row["kind"] == "tool")
        self.assertIn("look at the header", model["text"])
        self.assertEqual(model["data"]["text"], "checking")
        self.assertIn('{"command": "id"}', tool["text"])
        self.assertIn("uid=0(root)", tool["text"])
        self.assertEqual(tool["data"]["output_preview"], "uid=0(root)")

    def test_running_tool_keeps_null_duration(self):
        self._append(1, "model_started", "t1", turn=1)
        self._append(2, "tool_started", "t1", call_id="c2", name="bash")
        page = trace_stream.runtime_trace_page(self.path, "s1", 0, 10)
        tool = next(row for row in page["rows"] if row["kind"] == "tool")
        self.assertIsNone(tool["timeSeconds"])
        self.assertEqual(tool["phase"], "start")
        self.assertNotIn("result", tool)

    def test_rows_keep_guard_steer_and_authorization_context(self):
        self._append(1, "model_started", "t1", turn=1)
        self._append(2, "guard_reflection", "t1", reason="step back")
        self._append(3, "steer_injected", "t1", chars=42)
        self._append(4, "tool_authorization", "t1", action="deny", name="bash")
        self._append(5, "run_stopped", "t1", reason="budget")
        page = trace_stream.runtime_trace_page(self.path, "s1", 0, 10)
        context = [row for row in page["rows"] if row["kind"] == "context"]
        self.assertEqual(len(context), 4)
        texts = " | ".join(row["text"] for row in context)
        self.assertIn("step back", texts)
        self.assertIn("42", texts)
        self.assertIn("deny", texts)
        self.assertTrue(context[-1]["isError"])

    def test_empty_session_selector_picks_the_latest_run(self):
        self.store.create_session("s2", {})
        self.store.begin_run("s2", "r2")
        self.store.append_event(RuntimeEvent(
            event_id="e2-1", session_id="s2", run_id="r2", turn_id="t2",
            sequence=0, kind="model_started", payload={"turn": 1}))
        page = trace_stream.runtime_trace_page(self.path, "", 0, 10)
        self.assertTrue(page["available"])
        self.assertEqual(page["session_id"], "s2")
        # 首条为同事务落库的 run_started，其后才是模型事件。
        self.assertEqual(page["events"][0]["type"], "run/start")
        self.assertEqual(page["events"][1]["type"], "step/start")

    def test_unknown_session_and_missing_journal_are_unavailable(self):
        missing = trace_stream.runtime_trace_page(self.path, "nope", 0, 10)
        self.assertFalse(missing["available"])
        self.assertEqual(missing["reason"], "session_missing")
        absent = trace_stream.runtime_trace_page(
            Path(self.temp.name) / "absent.sqlite3", "s1", 0, 10)
        self.assertFalse(absent["available"])
        self.assertEqual(absent["reason"], "journal_missing")


class RouterTraceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "board.sqlite3"
        self.board = RouterBoard(self.path)

    def tearDown(self):
        self.board.close()
        self.temp.cleanup()

    def test_router_page_exposes_seq_cursor_and_semantic_rows(self):
        self.board.emit_event("worker_started", {
            "worker_id": "worker-1", "challenge_code": "C1"})
        self.board.emit_event("router_decision", {
            "worker_id": "worker-1", "challenge_code": "C1",
            "action": "continue", "reason": "progress"})
        page = trace_stream.router_trace_page(self.path, 0, 10)
        self.assertTrue(page["available"])
        self.assertEqual([event["seq"] for event in page["events"]], [1, 2])
        self.assertEqual(page["events"][0]["type"], "worker_started")
        self.assertEqual(page["rows"][0]["kind"], "worker")
        self.assertEqual(page["rows"][1]["kind"], "decision")
        self.assertIn("C1", page["rows"][1]["text"])

    def test_router_directives_reuse_the_decision_lane(self):
        self.board.emit_event("router_directive", {
            "worker_id": "worker-1", "challenge_code": "C1",
            "action": "continue", "reason": "pivot"})
        self.board.emit_event("router_directive_failed", {
            "challenge_code": "C1", "error": "disk full"})
        self.board.emit_event("router_worker_message", {
            "challenge_code": "C1", "worker_id": "worker-1",
            "message": "found a debug endpoint"})
        page = trace_stream.router_trace_page(self.path, 0, 10)
        self.assertEqual(page["rows"][0]["kind"], "decision")
        self.assertEqual(page["events"][0]["lane"], 0)
        self.assertEqual(page["rows"][1]["kind"], "error")
        self.assertTrue(page["rows"][1]["isError"])
        self.assertEqual(page["rows"][2]["kind"], "report")
        self.assertEqual(page["events"][2]["lane"], 0)
        self.assertIn("found a debug endpoint", page["rows"][2]["text"])

    def test_router_commander_events_form_a_decision_flow(self):
        self.board.emit_event("commander_requested", {
            "model": "m1", "challenge_codes": ["C1"],
            "brief": {"queue": ["C2"], "challenges": [{"code": "C1"}]}})
        self.board.emit_event("router_commander", {
            "thought": "try the parser", "reasoning": "the error names it",
            "duration_seconds": 0.5})
        self.board.emit_event("router_commander_merge", {
            "accepted": [{"challenge_code": "C1"}], "rejected": []})
        page = trace_stream.router_trace_page(self.path, 0, 10)
        self.assertEqual([row["kind"] for row in page["rows"]],
                         ["commander_input", "commander_thought",
                          "commander_decision"])
        self.assertEqual([event["lane"] for event in page["events"]], [0, 1, 2])
        self.assertIn("1 题", page["rows"][0]["text"])
        self.assertIn("try the parser", page["rows"][1]["text"])
        self.assertIn("接受 1", page["rows"][2]["text"])

    def test_worker_started_reports_the_assigned_task(self):
        self.board.emit_event("worker_started", {
            "challenge_code": "C1", "worker_id": "worker-2",
            "hypothesis": "strings reveals the flag", "technique": "reverse"})
        page = trace_stream.router_trace_page(self.path, 0, 10)
        self.assertIn("任务 strings reveals the flag",
                      page["rows"][0]["text"])

    def test_router_page_loads_the_tail_then_pages_forward(self):
        for index in range(3):
            self.board.emit_event("router_decision", {"action": f"a{index}"})
        first = trace_stream.router_trace_page(self.path, 0, 2)
        self.assertEqual([event["seq"] for event in first["events"]], [2, 3])
        self.assertTrue(first["has_older"])
        self.assertFalse(first["has_more"])
        forward = trace_stream.router_trace_page(self.path, 1, 2)
        self.assertEqual([event["seq"] for event in forward["events"]], [2, 3])
        self.assertFalse(forward["has_more"])

    def test_missing_board_is_unavailable(self):
        page = trace_stream.router_trace_page(
            Path(self.temp.name) / "absent.sqlite3", 0, 10)
        self.assertFalse(page["available"])
        self.assertEqual(page["reason"], "board_missing")


if __name__ == "__main__":
    unittest.main()
