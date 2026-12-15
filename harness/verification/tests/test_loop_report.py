"""Loop report: duplicate commands, repeated reads, planner cost and empty turns."""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness" / "tools"))

import loop_report

SCHEMA = """
create table sessions (id text, status text, metadata_json text,
                       created_at real, updated_at real);
create table runs (id text, session_id text, task_id text, status text,
                   started_at real, ended_at real, outcome_json text);
create table messages (session_id text, ordinal integer, run_id text,
                       source text, message_json text, created_at real);
create table tool_invocations (run_id text, call_id text, ordinal integer,
                               turn_id text, name text, arguments_json text,
                               domain text, domain_operation_id text, state text,
                               result_json text, started_at real, completed_at real);
"""

SOLVER = "ctf-solver"
PLANNER = "ctf-planner-1"


def build_journal(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    con.execute("insert into sessions values (?, 'done', '{}', 0, 0)", (SOLVER,))
    con.execute("insert into sessions values (?, 'done', '{}', 0, 0)", (PLANNER,))
    runs = [
        ("s1", SOLVER, "t1", 300), ("s2", SOLVER, "t2", 300),
        ("s3", SOLVER, "t3", 300), ("s4", SOLVER, "t4", 300),
        ("p1", PLANNER, "t1", 6000), ("p2", PLANNER, "t2", 2200),
    ]
    for index, (run_id, session, task, output) in enumerate(runs):
        con.execute(
            "insert into runs values (?, ?, ?, 'completed', ?, ?, ?)",
            (run_id, session, task, index, index, json.dumps(
                {"input_tokens": 100, "output_tokens": output})))
    tools = [
        ("s1", "t1", 1, "bash", {"command": "curl -sS http://x/ -o home.html"}),
        ("s2", "t2", 1, "bash", {"command": "cat home.html"}),
        ("s3", "t3", 1, "bash", {"command": "cat home.html"}),
        ("s4", "t4", 1, "bash", {
            "command": "curl -sS -b cookies.txt http://x/ -o home.html"}),
    ]
    for run_id, turn_id, ordinal, name, args in tools:
        con.execute(
            "insert into tool_invocations values (?, 'c', ?, ?, ?, ?, '', '', "
            "'completed', ?, 0, 0)",
            (run_id, ordinal, turn_id, name, json.dumps(args), json.dumps(
                "[full output: /tmp/a.txt | 9000 chars]" if run_id == "s4" else "ok")))
    con.execute("insert into messages values (?, 0, 's1', 'user', ?, 0)",
                (SOLVER, json.dumps({"content": "⚠️ COORDINATOR RE-PLAN one"})))
    con.execute("insert into messages values (?, 1, 's2', 'user', ?, 0)",
                (SOLVER, json.dumps({"content": "⚠️ COORDINATOR RE-PLAN one"})))
    con.execute("insert into messages values (?, 2, 's3', 'user', ?, 0)",
                (SOLVER, json.dumps({"content": "⚠️ COORDINATOR RE-PLAN two"})))
    con.commit()
    con.close()


class LoopReportTests(unittest.TestCase):
    def test_repeated_command_and_read_are_counted(self):
        with tempfile.TemporaryDirectory() as temporary:
            db = Path(temporary) / "runtime.sqlite3"
            build_journal(db)
            report = loop_report.summarize(db)
        self.assertEqual(report["turns"], 4)
        self.assertEqual(report["tool_calls"], 4)
        self.assertEqual(report["repeated_commands"][0]["count"], 2)
        reads = {item["file"]: item["count"] for item in report["repeated_reads"]}
        self.assertEqual(reads["home.html"], 2)
        self.assertNotIn("cookies.txt", reads)     # curl arg is not a read
        self.assertEqual(report["planner_runs"], 2)
        self.assertEqual(report["plan_messages"], 3)
        self.assertEqual(report["unique_plans"], 2)
        self.assertEqual(report["spilled_results"], 1)
        self.assertEqual(report["solver_output_tokens"], 1200)
        self.assertEqual(report["planner_output_tokens"], 8200)

    def test_turns_without_a_tool_call_are_listed(self):
        with tempfile.TemporaryDirectory() as temporary:
            db = Path(temporary) / "runtime.sqlite3"
            build_journal(db)
            con = sqlite3.connect(db)
            con.execute("insert into runs values ('s5', ?, 't5', 'completed', 9, 9, ?)",
                        (SOLVER, json.dumps({"input_tokens": 50, "output_tokens": 5})))
            con.execute("insert into messages values (?, 9, 's5', 'model', ?, 0)",
                        (SOLVER, json.dumps({"content": "x" * 31})))
            con.commit()
            con.close()
            report = loop_report.summarize(db)
        self.assertEqual(report["empty_turns"], [{"turn": 5, "chars": 31}])

    def test_report_names_the_session(self):
        with tempfile.TemporaryDirectory() as temporary:
            db = Path(temporary) / "runtime.sqlite3"
            build_journal(db)
            report = loop_report.summarize(db)
        text = loop_report.format_report(report)
        self.assertIn(SOLVER, text)
        self.assertIn("repeated commands", text)


if __name__ == "__main__":
    unittest.main()
