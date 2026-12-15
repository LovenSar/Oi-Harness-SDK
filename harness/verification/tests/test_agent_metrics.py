"""Runtime metrics: outcome classification, aggregation and regression coverage."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness" / "tools"))

import agent_metrics


def write_run(root: Path, name: str, result: dict, task: dict | None = None,
              log: str = "") -> Path:
    path = root / name
    path.mkdir(parents=True)
    (path / "result.json").write_text(json.dumps(result), encoding="utf-8")
    if task is not None:
        (path / "task.json").write_text(json.dumps(task), encoding="utf-8")
    if log:
        (path / "run.log").write_text(log, encoding="utf-8")
    return path


TASK = {
    "challenge": {"id": "CTFARENA-001", "name": "DocuVault",
                  "category": "web", "difficulty": "hard"},
    "questions": [{"id": "flag", "prompt": "flag"}],
}


class AgentMetricsTests(unittest.TestCase):
    def test_solved_run_reads_metrics_and_tokens(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = write_run(Path(temporary), "run-1", {
                "schema_version": 3, "answers": {"flag": "FLAG{x}"},
                "solved": ["flag"], "fully_solved": True, "stop_reason": "done",
                "tool_calls_made": 4, "model_calls": 3, "turns": 3,
                "input_tokens": 1200, "output_tokens": 300,
                "elapsed_seconds": 2.5,
            }, TASK)
            row = agent_metrics.metrics_for_run(run)
        self.assertEqual(row["outcome"], "solved")
        self.assertEqual(row["solved_questions"], 1)
        self.assertEqual(row["tool_calls"], 4)
        self.assertEqual(row["model_calls"], 3)
        self.assertEqual(row["input_tokens"], 1200)
        self.assertEqual(row["elapsed_seconds"], 2.5)

    def test_runtime_state_and_artifacts_are_summarized(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = write_run(Path(temporary), "run-1", {
                "schema_version": 3, "answers": {"flag": "FLAG{x}"},
                "solved": ["flag"], "fully_solved": True, "stop_reason": "done",
                "runtime": "v2",
            }, TASK)
            (run / "runtime_state.json").write_text(json.dumps({
                "challenge_id": "CTFARENA-001", "runtime": "v2", "turn": 3,
                "replan_count": 1,
                "plan": [{"id": "recon", "status": "done"},
                         {"id": "probe", "status": "active"}],
            }), encoding="utf-8")
            (run / "artifacts").mkdir()
            (run / "artifacts" / "001-bash.txt").write_text("long output", encoding="utf-8")
            row = agent_metrics.metrics_for_run(run)
            summary = agent_metrics.summarize([row], {})
        self.assertEqual(row["runtime"], "v2")
        self.assertEqual(row["plan_steps"], 2)
        self.assertEqual(row["plan_done"], 1)
        self.assertEqual(row["replans"], 1)
        self.assertEqual(row["artifacts"], 1)
        self.assertEqual(summary["by_runtime"]["v2"]["solved"], 1)
        self.assertEqual(summary["replans_total"], 1)

    def test_partial_run_is_not_solved(self):
        with tempfile.TemporaryDirectory() as temporary:
            task = json.loads(json.dumps(TASK))
            task["questions"].append({"id": "flag2", "prompt": "second"})
            run = write_run(Path(temporary), "run-1", {
                "schema_version": 3, "answers": {"flag": "FLAG{x}"},
                "solved": ["flag"], "fully_solved": False,
                "stop_reason": "max_turns", "tool_calls_made": 8,
            }, task)
            row = agent_metrics.metrics_for_run(run)
        self.assertEqual(row["outcome"], "partial")
        self.assertEqual(row["solved_questions"], 1)
        self.assertEqual(row["questions"], 2)

    def test_no_model_is_not_a_solver_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = write_run(Path(temporary), "run-1", {
                "schema_version": 3, "answers": {}, "solved": [],
                "fully_solved": False, "stop_reason": "llm_error",
            }, TASK, log="[!] no_model: run was not funded\n")
            row = agent_metrics.metrics_for_run(run)
        self.assertEqual(row["outcome"], "no_model")

    def test_platform_restart_is_classified_separately(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = write_run(Path(temporary), "run-1", {
                "schema_version": 3, "answers": {}, "solved": [],
                "fully_solved": False, "stop_reason": "max_turns",
            }, TASK, log="platform event: restart_requeued\n")
            row = agent_metrics.metrics_for_run(run)
        self.assertEqual(row["outcome"], "platform_error")

    def test_attempts_exhausted_is_classified_separately(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = write_run(Path(temporary), "run-1", {
                "schema_version": 3, "answers": {}, "solved": [],
                "fully_solved": False, "stop_reason": "max_turns",
            }, TASK, log="submit_flag: attempts_remaining=0\n")
            row = agent_metrics.metrics_for_run(run)
        self.assertEqual(row["outcome"], "attempts_exhausted")

    def test_tool_calls_fall_back_to_log_lines(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = write_run(Path(temporary), "run-1", {
                "schema_version": 3, "answers": {}, "solved": [],
                "fully_solved": False, "stop_reason": "max_turns",
            }, TASK, log="  [0] bash: ok\n  [1] kb_search: hit\n")
            row = agent_metrics.metrics_for_run(run)
        self.assertEqual(row["tool_calls"], 2)
        self.assertIsNone(row["model_calls"])

    def test_regression_set_ids_exist_in_challenge_catalogue(self):
        root = Path(__file__).resolve().parents[3]
        meta = json.loads((root / "harness" / "knowledge" / "ctf_cases" / "_meta.json").read_text(encoding="utf-8"))
        regression = json.loads((root / "harness" / "tools" / "agent_regression_set.json").read_text(encoding="utf-8"))
        missing = [item["id"] for item in regression["tasks"] if item["id"] not in meta]
        self.assertEqual(missing, [])
        self.assertEqual(len(regression["tasks"]), 20)

    def test_regression_coverage_reports_missing_tasks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_run(root, "run-1", {
                "schema_version": 3, "answers": {}, "solved": ["flag"],
                "fully_solved": False, "stop_reason": "max_turns",
            }, TASK)
            write_run(root, "run-2", {
                "schema_version": 3, "answers": {}, "solved": [],
                "fully_solved": False, "stop_reason": "no_task",
            }, {"challenge": {"id": "CTFARENA-002", "name": "Kanbanly",
                              "category": "web", "difficulty": "hard"},
                "questions": [{"id": "flag"}]})
            regression = {
                "CTFARENA-001": {"id": "CTFARENA-001", "difficulty": "hard"},
                "CTFARENA-002": {"id": "CTFARENA-002", "difficulty": "hard"},
                "CTFARENA-003": {"id": "CTFARENA-003", "difficulty": "medium"},
            }
            rows = [agent_metrics.metrics_for_run(root / "run-1", regression=regression),
                    agent_metrics.metrics_for_run(root / "run-2", regression=regression)]
            summary = agent_metrics.summarize(rows, regression)
        self.assertEqual(summary["regression_coverage"]["expected"], 3)
        self.assertEqual(summary["regression_coverage"]["observed"], 2)
        self.assertEqual(summary["regression_coverage"]["missing"], ["CTFARENA-003"])
        self.assertEqual(summary["outcomes"]["partial"], 1)
        self.assertEqual(summary["outcomes"]["no_task"], 1)


if __name__ == "__main__":
    unittest.main()
