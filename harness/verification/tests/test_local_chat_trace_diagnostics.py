"""Trajectory projections for probe diagnostics and aggregate metrics."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness" / "tools"))

from local_chat_trace import session_trajectory
from agent_runtime.contracts import RuntimeEvent
from agent_runtime.storage import SQLiteRuntimeStore


class TrajectoryDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = SQLiteRuntimeStore(Path(self.temp.name) / "runtime.sqlite3")
        self.store.create_session("s1", {})

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def _append(self, run_id, turn_id, kind, payload):
        self.store.append_event(RuntimeEvent(
            event_id=uuid4().hex, session_id="s1", run_id=run_id,
            turn_id=turn_id, sequence=0, kind=kind, payload=payload))

    def test_trajectory_projects_turns_runs_metrics_and_diagnostics(self):
        self.store.begin_run("s1", "r1")
        self._append("r1", "t1", "model_started", {
            "turn": 1, "message_count": 10, "message_chars": 1000,
            "role_counts": {"system": 1, "user": 9}, "tool_result_count": 2,
            "system_sha256": "hash-one", "estimated_request_tokens": 5000,
            "context_window_tokens": 8000, "output_token_limit": 1000,
            "micro_compacted": False, "compacted": True,
        })
        self._append("r1", "t1", "context_compacted", {
            "trigger": "auto", "micro_compacted": False,
            "original_message_count": 30, "compacted_message_count": 10,
            "original_chars": 9000, "compacted_chars": 6000,
            "cleared_tool_results": 0, "context_window_tokens": 8000,
            "original_estimated_request_tokens": 5000,
            "compacted_estimated_request_tokens": 2000,
            "history_replaced": False, "summary_sha256": "summary-sha",
        })
        self._append("r1", "t1", "model_completed", {
            "turn": 1, "tool_calls": 1, "request_attempts": 2,
            "input_tokens": 100, "output_tokens": 20, "blocked": False,
            "total_request_attempts": 2, "duration_seconds": 2.5,
            "ttft_seconds": 0.4, "finish_reason": "tool_calls",
            "incomplete": False, "tool_names": ["bash"],
            "metrics": {"ttft_seconds": 0.4,
                        "parse": {"repaired": True, "tool_calls": 1,
                                  "mode": "json"}},
        })
        self._append("r1", "t1", "tool_started", {
            "call_id": "c1", "name": "bash", "ordinal": 1})
        self._append("r1", "t1", "tool_completed", {
            "call_id": "c1", "name": "bash", "ordinal": 1, "status": "failed",
            "side_effect_unknown": False, "duration_seconds": 0.5,
            "output_chars": 20, "error": "boom", "artifact_uri": "",
        })
        self._append("r1", "t1", "guard_reflection", {
            "reason": "no new evidence", "tool_calls": 5})
        self._append("r1", "t1", "ctf_action", {
            "action": "submit", "challenge": "a-01", "ok": False,
            "response_code": "invalid_state", "message": "invalid_state",
            "duplicate": False, "invalid_state": True,
            "flag_candidates": [], "submitted_flag": "", "score": None,
            "response_chars": 40,
        })
        self._append("r1", "", "run_summary", {
            "status": "completed", "stop_reason": "", "error_kind": "",
            "retryable": None, "turns": 1, "tool_calls": 1,
            "request_attempts": 2, "input_tokens": 100, "output_tokens": 20,
            "usage_complete": True, "duration_seconds": 3.0,
            "model_seconds": 2.5, "tool_seconds": 0.5, "model_calls": 1,
            "compactions": 1, "ttft_seconds_avg": 0.4,
        })
        self.store.finish_run("s1", "r1", "completed", {})

        data = session_trajectory(self.store, "s1")
        self.assertEqual(len(data["runs"]), 1)
        run = data["runs"][0]
        self.assertEqual(len(run["turns"]), 1)
        turn = run["turns"][0]

        self.assertEqual(turn["turn"], 1)
        self.assertEqual(turn["model_status"], "completed")
        self.assertEqual(turn["model_duration_seconds"], 2.5)
        self.assertEqual(turn["ttft_seconds"], 0.4)
        self.assertEqual(turn["finish_reason"], "tool_calls")
        self.assertEqual(turn["estimated_request_tokens"], 5000)
        self.assertEqual(turn["context_window_tokens"], 8000)
        self.assertEqual(turn["message_count"], 10)
        self.assertEqual(turn["message_chars"], 1000)
        self.assertEqual(turn["tool_result_count"], 2)
        self.assertEqual(turn["system_sha256"], "hash-one")
        self.assertTrue(turn["compacted"])
        self.assertEqual(turn["compaction"]["trigger"], "auto")
        self.assertEqual(turn["compaction"]["summary_sha256"], "summary-sha")
        self.assertEqual(turn["model_metrics"]["parse"]["repaired"], True)
        self.assertEqual(turn["tool_duration_seconds"], 0.5)

        self.assertEqual(run["stop_reason"], "")
        self.assertEqual(run["summary"]["status"], "completed")
        self.assertEqual(run["metrics"], {
            "duration_seconds": 3.0, "model_seconds": 2.5,
            "tool_seconds": 0.5, "ttft_seconds_avg": 0.4,
            "ttft_seconds_p50": 0.4, "model_seconds_p50": 2.5,
            "model_seconds_p95": 2.5, "tool_seconds_p50": 0.5,
            "tool_seconds_p95": 0.5, "input_tokens": 100,
            "output_tokens": 20, "request_attempts": 2, "tool_calls": 1,
            "turns": 1, "compactions": 1, "errors": 1, "diagnostics": 6,
        })
        self.assertEqual(data["metrics"], run["metrics"])

        diagnostics = data["diagnostics"]
        self.assertEqual([item["sequence"] for item in diagnostics],
                         sorted(item["sequence"] for item in diagnostics))
        self.assertTrue(all(item["severity"] in {"info", "warn", "error"}
                            for item in diagnostics))
        self.assertTrue(any(item["severity"] == "info"
                            and item["category"] == "context"
                            for item in diagnostics))
        self.assertTrue(any(item["severity"] == "warn"
                            and item["category"] == "guard" for item in diagnostics))
        self.assertTrue(any(item["severity"] == "warn"
                            and item["category"] == "tool" for item in diagnostics))
        self.assertTrue(any(item["severity"] == "warn"
                            and item["category"] == "model" for item in diagnostics))
        self.assertTrue(any(item["severity"] == "warn"
                            and item["category"] == "parse" for item in diagnostics))
        self.assertTrue(any(item["severity"] == "error"
                            and item["category"] == "ctf" for item in diagnostics))
        self.assertEqual(data["metrics"]["diagnostics"], len(diagnostics))
        self.assertEqual(data["metrics"]["errors"], 1)

    def test_system_prompt_change_is_reported_once_per_run(self):
        self.store.begin_run("s1", "r1")
        for index, digest in enumerate(("hash-a", "hash-b", "hash-c"), start=1):
            turn_id = f"t{index}"
            self._append("r1", turn_id, "model_started", {
                "turn": index, "system_sha256": digest,
                "estimated_request_tokens": 100,
                "context_window_tokens": 8000,
            })
            self._append("r1", turn_id, "model_completed", {
                "turn": index, "tool_calls": 0, "request_attempts": 1,
                "input_tokens": 10, "output_tokens": 5, "blocked": False,
                "duration_seconds": 1.0, "ttft_seconds": 0.2,
                "finish_reason": "stop", "incomplete": False,
                "tool_names": [], "metrics": {},
            })
        self._append("r1", "", "run_summary", {
            "status": "completed", "stop_reason": "", "turns": 3,
            "tool_calls": 0, "request_attempts": 3, "input_tokens": 30,
            "output_tokens": 15, "duration_seconds": 3.0,
            "model_seconds": 3.0, "tool_seconds": 0.0,
            "compactions": 0, "ttft_seconds_avg": 0.2,
        })
        self.store.finish_run("s1", "r1", "completed", {})

        data = session_trajectory(self.store, "s1")
        warnings = [item for item in data["diagnostics"]
                    if item["category"] == "context"]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["severity"], "warn")
        self.assertEqual(warnings[0]["title"], "系统提示词在同一 run 内发生变化")
        self.assertEqual(
            [turn["system_sha256"] for turn in data["runs"][0]["turns"]],
            ["hash-a", "hash-b", "hash-c"])
        self.assertEqual(data["runs"][0]["metrics"]["turns"], 3)
        self.assertEqual(data["runs"][0]["metrics"]["model_seconds"], 3.0)

    def test_artifact_and_unparsed_response_are_reported(self):
        self.store.begin_run("s1", "r1")
        self._append("r1", "t1", "model_started", {
            "turn": 1, "system_sha256": "hash-one",
            "message_count": 4, "message_chars": 200, "tool_result_count": 0,
            "estimated_request_tokens": 100, "context_window_tokens": 8000,
            "micro_compacted": False, "compacted": False,
        })
        self._append("r1", "t1", "model_completed", {
            "turn": 1, "tool_calls": 1, "request_attempts": 1,
            "input_tokens": 10, "output_tokens": 5, "blocked": False,
            "duration_seconds": 1.0, "ttft_seconds": 0.2,
            "finish_reason": "stop", "incomplete": False,
            "tool_names": ["bash"],
            "metrics": {"parse": {"repaired": False, "tool_calls": 0,
                                  "mode": "none"}},
        })
        self._append("r1", "t1", "tool_started", {
            "call_id": "c1", "name": "bash", "ordinal": 1})
        self._append("r1", "t1", "tool_completed", {
            "call_id": "c1", "name": "bash", "ordinal": 1, "status": "completed",
            "side_effect_unknown": False, "duration_seconds": 0.1,
            "output_chars": 5000, "error": "",
            "artifact_uri": "artifact://run/tool-output.txt",
        })
        self._append("r1", "", "run_summary", {
            "status": "completed", "stop_reason": "", "turns": 1,
            "tool_calls": 1, "request_attempts": 1, "input_tokens": 10,
            "output_tokens": 5, "duration_seconds": 1.5,
            "model_seconds": 1.0, "tool_seconds": 0.1,
            "compactions": 0, "ttft_seconds_avg": 0.2,
        })
        self.store.finish_run("s1", "r1", "completed", {})

        data = session_trajectory(self.store, "s1")
        self.assertTrue(any(
            item["severity"] == "warn" and item["category"] == "parse"
            and item["title"] == "模型回复未解析出工具调用"
            for item in data["diagnostics"]))
        self.assertTrue(any(
            item["severity"] == "warn" and item["category"] == "tool"
            and item["title"] == "工具输出已落盘，模型只看到截断预览"
            for item in data["diagnostics"]))
        self.assertEqual(
            data["runs"][0]["turns"][0]["model_metrics"]["parse"],
            {"repaired": False, "tool_calls": 0, "mode": "none"})

    def test_micro_compaction_is_quiet_but_policy_denials_are_reported(self):
        self.store.begin_run("s1", "r1")
        self._append("r1", "t1", "model_started", {
            "turn": 1, "system_sha256": "hash-one",
            "estimated_request_tokens": 100, "context_window_tokens": 8000,
            "compacted": True,
        })
        self._append("r1", "t1", "context_compacted", {
            "trigger": "micro", "micro_compacted": True,
            "original_message_count": 12, "compacted_message_count": 10,
            "original_chars": 1000, "compacted_chars": 900,
            "cleared_tool_results": 2, "context_window_tokens": 8000,
            "original_estimated_request_tokens": 100,
            "compacted_estimated_request_tokens": 80,
        })
        self._append("r1", "t1", "model_completed", {
            "turn": 1, "tool_calls": 1, "request_attempts": 1,
            "input_tokens": 10, "output_tokens": 5, "blocked": False,
            "duration_seconds": 1.0, "ttft_seconds": 0.2,
            "finish_reason": "tool_calls", "incomplete": False,
            "tool_names": ["bash"], "metrics": {},
        })
        self._append("r1", "t1", "tool_authorization", {
            "call_id": "c1", "name": "bash", "action": "deny",
            "rule_id": "rule-7", "reason": "workspace escape",
            "policy_version": "p1", "arguments_sha256": "sha",
            "workspace": "C:/work", "required_capabilities": [],
        })
        self._append("r1", "t1", "tool_authorization_rechecked", {
            "call_id": "c2", "name": "submit_flag", "action": "require_approval",
            "rule_id": "rule-9", "reason": "explicit approval required",
            "policy_version": "p1", "arguments_sha256": "sha2",
            "workspace": "C:/work", "required_capabilities": ["platform.submit"],
        })
        self._append("r1", "", "run_summary", {
            "status": "completed", "stop_reason": "", "turns": 1,
            "tool_calls": 2, "request_attempts": 1, "input_tokens": 10,
            "output_tokens": 5, "duration_seconds": 1.5,
            "model_seconds": 1.0, "tool_seconds": 0.0,
            "compactions": 1, "ttft_seconds_avg": 0.2,
        })
        self.store.finish_run("s1", "r1", "completed", {})

        data = session_trajectory(self.store, "s1")
        self.assertFalse(any(item["category"] == "context"
                             for item in data["diagnostics"]))
        self.assertEqual(data["runs"][0]["turns"][0]["compaction"]["trigger"], "micro")
        denied = [item for item in data["diagnostics"]
                  if item["category"] == "policy" and item["severity"] == "error"]
        self.assertEqual(len(denied), 1)
        self.assertEqual(denied[0]["title"], "工具调用被策略拒绝")
        self.assertIn("rule-7", denied[0]["detail"])
        self.assertIn("workspace escape", denied[0]["detail"])
        approval = [item for item in data["diagnostics"]
                    if item["category"] == "policy" and item["severity"] == "warn"]
        self.assertEqual(len(approval), 1)
        self.assertIn("rule-9", approval[0]["detail"])

    def test_run_summary_does_not_create_a_turn(self):
        self.store.begin_run("s1", "r1")
        self._append("r1", "", "run_summary", {
            "status": "model_error", "stop_reason": "boom", "turns": 0,
            "tool_calls": 0, "request_attempts": 0, "input_tokens": None,
            "output_tokens": None, "usage_complete": False,
            "duration_seconds": 0.2, "model_seconds": 0.1,
            "tool_seconds": 0.0, "compactions": 0,
            "ttft_seconds_avg": None,
        })
        self.store.finish_run("s1", "r1", "model_error", {})

        data = session_trajectory(self.store, "s1")
        run = data["runs"][0]
        self.assertEqual(run["turns"], [])
        self.assertEqual(run["stop_reason"], "boom")
        self.assertEqual(run["summary"]["status"], "model_error")
        self.assertEqual(run["metrics"]["turns"], 0)
        self.assertIsNone(run["metrics"]["ttft_seconds_p50"])
        self.assertIsNone(run["metrics"]["input_tokens"])
        self.assertTrue(any(item["severity"] == "warn"
                            and item["category"] == "run"
                            for item in data["diagnostics"]))


if __name__ == "__main__":
    unittest.main()
