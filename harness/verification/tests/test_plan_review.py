"""独立计划复核会话。"""
from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from agent_runtime.budget import RequestAttemptBudget
from agent_runtime.contracts import ToolCall
from agent_runtime.domains.ctf_usage import UsageMeter
from agent_runtime.observability.trace_stream import runtime_trace_page
from agent_runtime.plan_review import open_plan_review_session, run_plan_review
from agent_runtime.policy import PolicyAction, PolicyRequest
from agent_runtime.state import PlanStep, RuntimeState
from agent_runtime.storage import SQLiteRuntimeStore
from agent_runtime.tools import TOOL_SPECS, read_only_tool_names


class PlanReviewSessionTests(unittest.TestCase):
    def test_review_tools_are_read_only(self):
        session = open_plan_review_session("parent-1")

        self.assertEqual(session.tool_names, read_only_tool_names())
        self.assertIn("read_file", session.tool_names)
        self.assertNotIn("write_file", session.tool_names)
        self.assertNotIn("submit_flag", session.tool_names)
        self.assertTrue(session.policy.read_only)
        write = session.policy.authorize(PolicyRequest(
            "s", "r", "", ToolCall("c", "write_file",
                                   {"path": "a", "content": "b", "expected_sha256": "abc"}),
            TOOL_SPECS["write_file"]))
        self.assertEqual(write.action, PolicyAction.DENY)
        self.assertEqual(write.rule_id, "read_only_mode")

    def test_snapshot_does_not_follow_later_plan_edits(self):
        state = RuntimeState(plan=[PlanStep("recon", "map")])
        outcome = run_plan_review(state, complete=lambda snapshot, executed: {})
        state.plan.append(PlanStep("probe", "test"))
        state.plan[0].status = "done"

        self.assertEqual(outcome.snapshot.step_ids(), ("recon",))
        self.assertEqual(outcome.snapshot.steps[0][2], "pending")

    def test_usage_is_isolated_and_unreported_stays_absent(self):
        main_budget = RequestAttemptBudget(max_attempts=4)
        self.assertTrue(main_budget.reserve_attempt())
        main_meter = UsageMeter()
        main_calls = 4

        def reported(snapshot, executed):
            return {"usage": {"prompt_tokens": 5, "completion_tokens": 2}}

        outcome = run_plan_review(RuntimeState(), complete=reported)
        quiet = run_plan_review(
            RuntimeState(), complete=lambda snapshot, executed: {"note": "no usage"},
            review_turn=1)

        self.assertEqual(main_budget.attempts_used, 1)
        self.assertEqual(main_meter.snapshot()["input_tokens"], None)
        self.assertEqual(main_calls, 4)
        self.assertEqual(outcome.session.tool_calls, 0)
        self.assertEqual(outcome.session.request_budget.attempts_used, 1)
        self.assertEqual(outcome.session.usage.snapshot()["input_tokens"], 5)
        self.assertEqual(outcome.session.usage.snapshot()["output_tokens"], 2)
        self.assertIsNone(quiet.session.usage.snapshot()["input_tokens"])
        self.assertIsNone(quiet.session.usage.snapshot()["output_tokens"])
        self.assertIsNot(outcome.session.request_budget, main_budget)
        self.assertIsNot(outcome.session.usage, main_meter)

    def test_cancel_event_is_not_the_parent_event(self):
        parent = threading.Event()
        parent.set()
        session = open_plan_review_session("parent-2")

        self.assertIsNot(session.cancel_event, parent)
        self.assertFalse(session.cancel_event.is_set())


class PlanReviewReportTests(unittest.TestCase):
    def test_omission_names_the_unfinished_step(self):
        state = RuntimeState(plan=[
            PlanStep("recon", "map", status="done", evidence=["ports"]),
            PlanStep("probe", "test"),
        ])

        def complete(snapshot, executed):
            done = {step[0] for step in snapshot.steps if step[2] == "done"}
            missing = [step[0] for step in snapshot.steps if step[0] not in done]
            return {
                "compliance": [{"step_id": "recon", "evidence": ["ports"]}],
                "deviation": [],
                "omission": [{"step_id": missing[0], "evidence": []}],
            }

        outcome = run_plan_review(state, complete=complete)
        self.assertEqual([item.step_id for item in outcome.report.omission], ["probe"])
        self.assertEqual(outcome.report.compliance[0].step_id, "recon")

    def test_deviation_names_the_off_plan_action(self):
        state = RuntimeState(plan=[PlanStep("recon", "map the service")])
        executed = [{"name": "write_file", "arguments": {"path": "exploit.py"}}]

        def complete(snapshot, executed_calls):
            self.assertEqual(executed_calls[0]["name"], "write_file")
            return {
                "compliance": [],
                "deviation": [{
                    "step_id": "recon",
                    "evidence": ["write_file"],
                    "detail": "write_file",
                }],
                "omission": [],
            }

        outcome = run_plan_review(state, complete=complete, executed=executed)
        self.assertEqual(outcome.report.deviation[0].detail, "write_file")
        self.assertEqual(outcome.report.deviation[0].evidence, ("write_file",))

    def test_quality_gate_defaults_to_not_blocking_harvest(self):
        report = {
            "compliance": [],
            "deviation": [{"step_id": "recon", "evidence": ["write_file"]}],
            "omission": [{"step_id": "probe", "evidence": []}],
        }
        recorded = run_plan_review(RuntimeState(), complete=lambda snapshot, executed: report)
        blocked = run_plan_review(
            RuntimeState(), complete=lambda snapshot, executed: report,
            review_turn=1, quality_gate=True)

        self.assertFalse(recorded.blocks_harvest)
        self.assertTrue(blocked.blocks_harvest)


class PlanReviewEventTests(unittest.TestCase):
    def test_plan_review_event_is_on_the_trace_stream(self):
        state = RuntimeState(plan=[
            PlanStep("recon", "map", status="done", evidence=["ports"]),
            PlanStep("probe", "test"),
        ])
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "runtime.sqlite3"
            store = SQLiteRuntimeStore(path)
            try:
                store.create_session("s1", {"domain": "ctf"})
                store.begin_run("s1", "r1")
                store.finish_run("s1", "r1", "completed", {})
                outcome = run_plan_review(
                    state,
                    complete=lambda snapshot, executed: {
                        "compliance": [{"step_id": "recon", "evidence": ["ports"]}],
                        "deviation": [],
                        "omission": [{"step_id": "probe", "evidence": []}],
                    },
                    journal=store, journal_session_id="s1", journal_run_id="r1",
                )
            finally:
                store.close()
            page = runtime_trace_page(path, "s1")
        events = [item for item in page["events"] if item["kind"] == "plan_review"]

        self.assertTrue(page["available"])
        self.assertEqual(len(events), 1)
        data = events[0]["data"]
        self.assertEqual(data["summary"]["compliance"], 1)
        self.assertEqual(data["summary"]["deviation"], 0)
        self.assertEqual(data["summary"]["omission"], 1)
        self.assertEqual(data["omission"][0]["step_id"], "probe")
        self.assertEqual(data["compliance"][0]["evidence"], ["ports"])
        self.assertEqual(outcome.event["kind"], "plan_review")


if __name__ == "__main__":
    unittest.main()
