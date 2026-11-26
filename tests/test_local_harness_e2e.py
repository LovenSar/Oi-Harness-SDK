"""No-platform end-to-end: fixture, core run, result schema, restart, reconcile."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_champion_agent import agent, setup_env
from tools import ctf_reconcile, local_harness

FLAG = "FLAG{local_harness_2026}"


class LocalHarnessFixtureTests(unittest.TestCase):
    def test_demo_fixture_has_all_four_inputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            local_harness.make_demo(work)
            task = json.loads((work / "task.json").read_text(encoding="utf-8"))
            self.assertTrue((work / "attachments" / "hint.txt").is_file())
            self.assertTrue((work / "expected.txt").is_file())
            self.assertEqual(task["challenge"]["id"], "LOCAL-001")
            self.assertEqual((work / "expected.txt").read_text(encoding="utf-8").strip(),
                             local_harness.DEFAULT_FLAG)


class NoPlatformCoreRunTests(unittest.TestCase):
    def setUp(self):
        self.root = setup_env(self)
        self.runtime_patch = patch.dict(
            os.environ, {"CHAMPION_RUNTIME": "core"}, clear=True)
        self.runtime_patch.start()

    def tearDown(self):
        self.runtime_patch.stop()
        agent.WORK_DIR = self.old_work
        agent.RESULT_PATH = self.old_work / "result.json"
        agent.BLACKBOARD = self.old_work / "blackboard.json"
        agent._tool_history.clear()
        self.tmp.cleanup()

    def _task(self):
        task = json.loads((self.root / "task.json").read_text(encoding="utf-8"))
        task["questions"][0]["expected_answer"] = FLAG
        task["max_turns"] = 1
        (self.root / "task.json").write_text(json.dumps(task), encoding="utf-8")
        return task

    def _run(self, task, replies):
        def fake_llm(_messages, *, attempt_guard=None, **_kwargs):
            if attempt_guard is not None:
                self.assertTrue(attempt_guard())
            return next(replies), None

        with patch.object(agent, "llm", side_effect=fake_llm), \
                patch.object(agent, "load_seed", return_value={}):
            result = agent.run_agent(task)
        (self.root / "result.json").write_text(
            json.dumps(result, ensure_ascii=False), encoding="utf-8")
        return result

    def _first_reply(self):
        return json.dumps({"tool": "record_answer", "question_id": "flag",
                           "answer": FLAG})

    def test_core_local_run_reaches_done_and_writes_all_result_fields(self):
        task = self._task()
        result = self._run(task, iter([self._first_reply()]))
        self.assertEqual(result["stop_reason"], "done")
        self.assertTrue(result["fully_solved"])
        self.assertEqual(result["answers"], {"flag": FLAG})
        self.assertEqual(result["solved"], ["flag"])
        self.assertEqual(result["runtime"], "core")
        for field in ("answers", "solved", "tool_calls_made", "turns",
                      "model_calls", "request_attempts", "input_tokens",
                      "output_tokens", "cache_read_tokens", "cache_hit_rate",
                      "elapsed_seconds"):
            with self.subTest(field=field):
                self.assertIn(field, result)
        self.assertTrue((self.root / "result.json").is_file())

    def test_local_run_writes_sqlite_and_checkpoint(self):
        task = self._task()
        self._run(task, iter([self._first_reply()]))
        self.assertTrue((self.root / "runtime.sqlite3").is_file())
        self.assertTrue((self.root / "runtime_state.json").is_file())

    def test_second_run_is_idempotent_or_refuses_replay(self):
        task = self._task()
        first = self._run(task, iter([self._first_reply()]))
        second = self._run(task, iter(["DONE"] * 3))
        self.assertEqual(first["answers"], {"flag": FLAG})
        if second["stop_reason"] == "done":
            self.assertEqual(second["answers"], first["answers"])
            self.assertEqual(second["solved"], first["solved"])
        else:
            self.assertIn(second["stop_reason"],
                          {"needs_reconciliation", "runtime_state_invalid",
                           "runtime_journal_unknown"})
            self.assertEqual(second["answers"], {})

    def test_pending_reconciliation_blocks_restart_before_model(self):
        task = self._task()
        self._run(task, iter([self._first_reply()]))
        state_path = self.root / "runtime_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["stop_reason"] = "needs_reconciliation"
        state["pending_reconciliation"] = [{
            "run_id": "run-1", "call_id": "call-1", "tool_name": "bash",
            "arguments": {"command": "touch x"}, "status": "failed",
            "error": "timeout", "output": "", "recorded_at": 0,
        }]
        state_path.write_text(json.dumps(state), encoding="utf-8")
        with patch.object(agent, "llm") as llm:
            result = agent.run_agent(task)
        llm.assert_not_called()
        self.assertEqual(result["stop_reason"], "needs_reconciliation")
        self.assertTrue(result["pending_reconciliation"])

    def test_reconcile_list_works_without_platform_credentials(self):
        task = self._task()
        self._run(task, iter([self._first_reply()]))
        with patch.dict(os.environ, {}, clear=True), \
                patch("builtins.print") as printed:
            code = ctf_reconcile.main(["list", "--work", str(self.root)])
        self.assertEqual(code, 0)
        report = json.loads(printed.call_args.args[0])
        self.assertIn("pending", report)
        self.assertFalse(report["automatic_replay"])

    def test_check_platform_reports_unavailable_without_credentials(self):
        with patch.dict(os.environ, {}, clear=True):
            from contextlib import redirect_stderr
            import io
            errors = io.StringIO()
            with redirect_stderr(errors):
                code = ctf_reconcile.main([
                    "check-platform", "--work", str(self.root),
                    "--run-id", "run-1", "--call-id", "call-1"])
        self.assertEqual(code, 2)
        self.assertIn("platform history is unavailable", errors.getvalue())

    def test_mark_not_executed_stays_local_for_unknown_calls(self):
        from contextlib import redirect_stderr
        import io
        task = self._task()
        self._run(task, iter([self._first_reply()]))
        errors = io.StringIO()
        with patch.dict(os.environ, {}, clear=True), redirect_stderr(errors):
            code = ctf_reconcile.main([
                "mark-not-executed", "--work", str(self.root),
                "--run-id", "run-1", "--call-id", "call-1",
                "--evidence", "never started", "--confirm-not-executed"])
        self.assertEqual(code, 2)
        self.assertIn("not awaiting reconciliation", errors.getvalue())


class MainWithoutPlatformTokenTests(unittest.TestCase):
    def test_main_runs_and_writes_result_without_ctfy_token(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.dict(os.environ, {}, clear=True), \
                patch.object(agent, "WORK_DIR", Path(temporary)), \
                patch.object(agent, "RESULT_PATH", Path(temporary) / "result.json"), \
                patch.object(agent, "read_task",
                             return_value={"challenge": {"id": "LOCAL-001"},
                                           "questions": [{"id": "flag"}]}), \
                patch.object(agent, "enrich_task", side_effect=lambda task: task), \
                patch.object(agent, "run_agent", return_value={
                    "schema_version": 3, "answers": {}, "solved": [],
                    "fully_solved": False, "stop_reason": "max_turns",
                    "turns": 0, "model_calls": 0, "tool_calls_made": 0,
                    "input_tokens": 0, "output_tokens": 0, "elapsed_seconds": 0,
                }), \
                patch.object(agent, "_acquire_ctf_workspace_lease",
                             return_value=(None, None)), \
                patch.object(agent, "start_oob"), \
                patch.object(agent, "close_browser"), \
                patch.object(agent, "log_kb_status"), \
                patch.object(agent, "log"):
            code = agent.main()
            self.assertEqual(code, 0)
            written = json.loads((Path(temporary) / "result.json").read_text(
                encoding="utf-8"))
        self.assertEqual(written["stop_reason"], "max_turns")


if __name__ == "__main__":
    unittest.main()
