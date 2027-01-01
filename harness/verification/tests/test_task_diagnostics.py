from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oi_core.storage import SQLiteRuntimeStore
from oi_core.observability.diagnostics import task_diagnostic_identity
from oi_core.observability.trace_stream import runtime_trace_tree
from oi_core.storage_common import RuntimeStoreError
from oi_core.task_driver import TaskAdapter, TaskDriver, TurnDecision
from oi_core.observability.trace_reader import TraceReader, filter_events


class NoRunRuntime:
    def run(self):
        return SimpleNamespace(tool_results=())


class LateRunRuntime:
    def __init__(self, store, session_id: str, task_id: str):
        self.store = store
        self.session_id = session_id
        self.task_id = task_id
        self.run_id = None

    def run(self):
        self.run_id = "late-runtime-run"
        self.store.begin_run(self.session_id, self.run_id, task_id=self.task_id)
        self.store.finish_run(self.session_id, self.run_id, "completed", {})
        self.store.append_run_event(
            self.session_id, self.run_id, "model_completed",
            {"input_tokens": 1, "output_tokens": 1})
        return SimpleNamespace(tool_results=())


class InvalidRunIdRuntime:
    def __init__(self, session_id: str, task_id: str):
        self.session_id = session_id
        self.task_id = task_id
        self.run_id = "https://diagnostic.invalid/path"

    def run(self):
        return SimpleNamespace(tool_results=())


class FailingRunRuntime:
    def __init__(self, store, session_id: str, task_id: str):
        self.store = store
        self.session_id = session_id
        self.task_id = task_id
        self.run_id = "pre-run-id"

    def run(self):
        self.store.begin_run(self.session_id, self.run_id, task_id=self.task_id)
        raise RuntimeError("SECRET_RUNTIME_ERROR_MARKER")


class LateFailingRunRuntime:
    def __init__(self, store, session_id: str, task_id: str):
        self.store = store
        self.session_id = session_id
        self.task_id = task_id
        self.run_id = None

    def run(self):
        self.run_id = "run-created-before-error"
        self.store.begin_run(self.session_id, self.run_id, task_id=self.task_id)
        raise RuntimeError("SECRET_LATE_RUNTIME_ERROR_MARKER")


class LedgerRuntime:
    def __init__(self, store, session_id: str, task_id: str, run_id: str):
        self.store = store
        self.session_id = session_id
        self.task_id = task_id
        self.run_id = run_id

    def run(self):
        self.store.begin_run(
            self.session_id, self.run_id,
            [{"role": "user", "content": "task input"}],
            task_id=self.task_id,
        )
        self.store.finish_run(
            self.session_id, self.run_id, "completed", {"turns": 1})
        self.store.append_run_event(
            self.session_id, self.run_id, "model_completed",
            {"input_tokens": 3, "output_tokens": 2})
        self.store.append_run_event(
            self.session_id, self.run_id, "tool_completed",
            {"name": "test_tool", "status": "completed"})
        return SimpleNamespace(tool_results=())


class DiagnosticAdapter(TaskAdapter):
    def __init__(self, runtime, decision, *, session_id="s1", task_id="task-1",
                 request_id="request-1", store=None, take_over=False):
        self.session_id = session_id
        self.task_id = task_id
        self.request_id = request_id
        self.runtime = runtime
        self.decision = decision
        self.store = store
        self.take_over = take_over
        self.stale = False
        self.cancelled = False

    def task_budget(self):
        return {"max_turns": 2}

    def task_deadline(self):
        return None

    def build_runtime(self, *, cancel_event=None, resume_plan=None):
        return self.runtime

    def handle_result(self, result):
        if self.take_over:
            self.store.renew_task_generation(self.task_id)
        return self.decision

    def handle_skip(self):
        return self.decision

    def on_cancelled(self):
        self.cancelled = True

    def on_stale_generation(self):
        self.stale = True


class SequentialDiagnosticAdapter(DiagnosticAdapter):
    def __init__(self, runtimes, decisions, **kwargs):
        super().__init__(runtimes[0], decisions[0], **kwargs)
        self.runtimes = iter(runtimes)
        self.decisions = iter(decisions)

    def build_runtime(self, *, cancel_event=None, resume_plan=None):
        return next(self.runtimes)

    def handle_result(self, result):
        return next(self.decisions)


class TaskDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.path = self.root / "runtime.sqlite3"
        self.store = SQLiteRuntimeStore(self.path)
        self.store.create_session("s1", {})

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    @staticmethod
    def _legacy_database(path: Path, version: int) -> tuple[str, float]:
        payload = '{"old": [1, "留存"], "order": true}'
        created_at = 123.125
        connection = sqlite3.connect(path)
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("CREATE TABLE schema_meta (version INTEGER NOT NULL)")
        connection.execute("INSERT INTO schema_meta VALUES (?)", (version,))
        connection.execute("""CREATE TABLE sessions (
            id TEXT PRIMARY KEY, status TEXT NOT NULL, metadata_json TEXT NOT NULL,
            created_at REAL NOT NULL, updated_at REAL NOT NULL)""")
        connection.execute("""CREATE TABLE runs (
            id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id),
            status TEXT NOT NULL, started_at REAL NOT NULL, ended_at REAL,
            outcome_json TEXT)""")
        if version >= 9:
            connection.execute("ALTER TABLE runs ADD COLUMN task_id TEXT NOT NULL DEFAULT ''")
        connection.execute("""CREATE TABLE events (
            session_id TEXT NOT NULL REFERENCES sessions(id), sequence INTEGER NOT NULL,
            event_id TEXT NOT NULL UNIQUE, run_id TEXT NOT NULL REFERENCES runs(id),
            turn_id TEXT NOT NULL, kind TEXT NOT NULL, payload_json TEXT NOT NULL,
            created_at REAL NOT NULL, PRIMARY KEY(session_id, sequence))""")
        connection.execute(
            "INSERT INTO sessions VALUES ('s1','idle','{}',1,1)")
        run_values = ("run-old", "s1", "completed", 2.0, 3.0, "{}")
        if version >= 9:
            connection.execute(
                "INSERT INTO runs VALUES (?, ?, '', ?, ?, ?, ?)",
                (run_values[0], run_values[1], run_values[2], run_values[3],
                 run_values[4], run_values[5]))
        else:
            connection.execute("INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?)", run_values)
        connection.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                           ("s1", 7, "event-old", "run-old", "turn-old",
                            "model_completed", payload, created_at))
        connection.commit()
        connection.close()
        return payload, created_at

    def test_v9_and_earlier_supported_migrations_preserve_events_and_allow_null_run(self):
        for version in (8, 9):
            with self.subTest(version=version):
                path = self.root / f"v{version}.sqlite3"
                payload, created_at = self._legacy_database(path, version)
                store = SQLiteRuntimeStore(path)
                try:
                    row = store._db.execute(
                        "SELECT session_id,sequence,event_id,run_id,turn_id,kind,"
                        "payload_json,created_at FROM events").fetchone()
                    self.assertEqual(tuple(row), (
                        "s1", 7, "event-old", "run-old", "turn-old",
                        "model_completed", payload, created_at))
                    schema_version = store._db.execute(
                        "SELECT version FROM schema_meta").fetchone()[0]
                    self.assertEqual(schema_version, 12)
                    run_column = next(
                        item for item in store._db.execute("PRAGMA table_info(events)")
                        if item["name"] == "run_id")
                    self.assertEqual(run_column["notnull"], 0)
                    self.assertEqual(store._db.execute(
                        "PRAGMA foreign_key_list(events)").fetchone()["table"], "runs")
                    self.assertEqual(store._db.execute(
                        "PRAGMA foreign_key_check").fetchall(), [])
                    store.create_task("s1", "task-new", "request-new", {})
                    store.append_task_diagnostic(
                        "s1", "task-new", 1, "task_generation_entered",
                        {"action": "created"})
                    events = store.list_events("s1")
                    self.assertEqual(events[0]["run_id"], "run-old")
                    self.assertEqual([item["sequence"] for item in events], [7, 8])
                    self.assertEqual(events[-1]["run_id"], "")
                finally:
                    store.close()

    def test_new_resume_plan_and_runtime_rows_link_by_real_run(self):
        first = DiagnosticAdapter(
            LedgerRuntime(self.store, "s1", "task-1", "runtime-run-1"),
            TurnDecision(True, "waiting_approval", "private reason"))
        TaskDriver(self.store, first).run()

        resumed = DiagnosticAdapter(
            LedgerRuntime(self.store, "s1", "task-1", "runtime-run-2"),
            TurnDecision(True, "completed", "private completion reason"))
        outcome = TaskDriver(self.store, resumed).run(resume=True)
        self.assertEqual(outcome["generation"], 2)

        rows = self.store.list_events("s1")
        task_rows = [row for row in rows if row["kind"].startswith("task_")]
        self.assertTrue(task_rows)
        trace_ids = {row["payload"]["task_trace_id"] for row in task_rows}
        self.assertEqual(len(trace_ids), 1)
        self.assertEqual({row["payload"]["task_id"] for row in task_rows}, {"task-1"})
        self.assertEqual({row["payload"]["generation"] for row in task_rows}, {1, 2})
        self.assertTrue(all(
            row["run_id"] == "" for row in task_rows
            if row["kind"] in {"task_generation_entered", "task_resume_plan",
                                "task_driver_finished"}))
        plan = next(row["payload"] for row in task_rows
                    if row["kind"] == "task_resume_plan")
        self.assertEqual(plan["status"], "resumable")
        self.assertEqual(plan["checkpoint_version"], 1)
        self.assertEqual(plan["position"], plan["message_count"])
        self.assertIs(plan["position_clamped"], False)
        self.assertEqual(plan["pending_approvals"], 0)
        self.assertEqual(plan["unfinished_calls"], 0)
        self.assertEqual(plan["source_run_id"], "runtime-run-1")
        completed_work = [row["payload"] for row in task_rows
                          if row["kind"] == "task_work_unit"
                          and row["payload"]["generation"] == 2]
        self.assertEqual(completed_work[-1]["status"], "completed")
        completed_terminal = [row["payload"] for row in task_rows
                              if row["kind"] == "task_driver_finished"
                              and row["payload"]["generation"] == 2]
        self.assertEqual(completed_terminal[-1]["status"], "completed")
        payload_text = json.dumps([row["payload"] for row in task_rows])
        self.assertNotIn("private reason", payload_text)
        self.assertNotIn("private completion reason", payload_text)
        self.assertNotIn("checkpoint_ref", payload_text)

        reader = TraceReader(self.path, session_id="s1")
        projected = reader._read_all()
        self.assertIsNotNone(projected)
        self.assertEqual(reader.runs(), ["runtime-run-1", "runtime-run-2"])
        task_events = filter_events(projected, "task:task-1 generation:2")
        self.assertTrue(any("任务 task-1" in event["summary"] for event in task_events))
        self.assertTrue(any(
            event["run_id"] == "runtime-run-2" and event["kind"] == "model_completed"
            for event in task_events))
        self.assertTrue(any(
            event["run_id"] == "runtime-run-2" and event["kind"] == "tool_completed"
            for event in task_events))
        self.assertTrue(any(
            event["kind"] == "task_resume_plan" and event["run_id"] == ""
            for event in task_events))

        export_path = self.root / "run.jsonl"
        export_reader = TraceReader(
            self.path, session_id="s1", run_id="runtime-run-2")
        exported = export_reader.export(export_path)
        self.assertGreater(exported, 0)
        records = [json.loads(line) for line in export_path.read_text(
            encoding="utf-8").splitlines()]
        self.assertTrue(all(item["run_id"] == "runtime-run-2" for item in records))
        self.assertFalse(any(item["kind"] == "task_generation_entered" for item in records))
        self.assertTrue(any(item["kind"] == "task_work_unit" for item in records))

    def test_blocked_resume_keeps_task_rows_runless(self):
        self.store.create_task("s1", "blocked-task", "blocked-request", {},
                               status="running")
        adapter = DiagnosticAdapter(
            NoRunRuntime(), TurnDecision(True, "completed"),
            task_id="blocked-task", request_id="blocked-request")
        plan = {
            "status": "waiting_approval", "run_id": None, "version": 4,
            "position": 2, "message_count": 2, "position_clamped": False,
            "pending_approvals": [{"call_id": "private-call"}],
            "unfinished_calls": [],
            "run_status": "budget_exceeded",
            "error_kind": "budget",
            "error": "bounded diagnostic",
        }
        with patch.object(self.store, "build_resume_plan", return_value=plan):
            outcome = TaskDriver(self.store, adapter).run(resume=True)

        self.assertEqual(outcome["status"], "waiting_approval")
        self.assertEqual(self.store._db.execute(
            "SELECT id FROM runs WHERE session_id='s1'").fetchall(), [])
        rows = self.store.list_events("s1")
        task_rows = [row for row in rows if row["kind"].startswith("task_")]
        self.assertTrue(task_rows)
        self.assertTrue(all(row["run_id"] == "" for row in task_rows))
        resume_row = next(row for row in task_rows if row["kind"] == "task_resume_plan")
        self.assertEqual(resume_row["payload"]["pending_approvals"], 1)
        self.assertEqual(resume_row["payload"]["run_status"], "budget_exceeded")
        self.assertEqual(resume_row["payload"]["error_kind"], "budget")
        self.assertEqual(resume_row["payload"]["error"], "bounded diagnostic")
        self.assertNotIn("private-call", json.dumps(resume_row["payload"]))

    def test_resume_without_checkpoint_records_no_checkpoint(self):
        self.store.create_task("s1", "task-no-checkpoint", "request-no-checkpoint", {},
                               status="running")
        adapter = DiagnosticAdapter(
            NoRunRuntime(), TurnDecision(True, "completed"),
            task_id="task-no-checkpoint", request_id="request-no-checkpoint")
        outcome = TaskDriver(self.store, adapter).run(resume=True)
        self.assertEqual(outcome["status"], "completed")
        plan = next(row["payload"] for row in self.store.list_events("s1")
                    if row["kind"] == "task_resume_plan")
        self.assertEqual(plan["status"], "no_checkpoint")
        self.assertIsNone(plan["checkpoint_version"])
        self.assertIsNone(plan["position"])
        self.assertIsNone(plan["message_count"])
        self.assertEqual(plan["pending_approvals"], 0)
        self.assertEqual(plan["unfinished_calls"], 0)

    def test_store_without_task_diagnostic_interface_is_silent(self):
        class LegacyStoreProxy:
            def __init__(self, inner):
                self.inner = inner

            def __getattr__(self, name):
                if name == "append_task_diagnostic":
                    raise AttributeError(name)
                return getattr(self.inner, name)

        before = self.store.list_events("s1")
        adapter = DiagnosticAdapter(NoRunRuntime(), TurnDecision(True, "completed"))
        result = TaskDriver(LegacyStoreProxy(self.store), adapter).run()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.store.list_events("s1"), before)

    def test_stale_commit_is_reported_as_taken_over_and_accepts_history(self):
        self.store.create_task("s1", "task-stale", "request-stale", {},
                               status="running")
        adapter = DiagnosticAdapter(
            LedgerRuntime(self.store, "s1", "task-stale", "runtime-stale"),
            TurnDecision(True, "completed"), task_id="task-stale",
            request_id="request-stale", store=self.store, take_over=True)
        outcome = TaskDriver(self.store, adapter).run()
        self.assertEqual(outcome["status"], "needs_reconciliation")
        self.assertTrue(adapter.stale)
        stale = next(row for row in self.store.list_events("s1")
                     if row["kind"] == "task_work_unit")
        self.assertEqual(stale["payload"]["generation"], 1)
        self.assertEqual(stale["payload"]["outcome"], "taken_over")
        self.assertNotIn("status", stale["payload"])
        self.assertEqual(stale["run_id"], "runtime-stale")
        self.assertEqual(self.store.get_task("task-stale")["generation"], 2)

    def test_failed_and_completed_task_statuses_are_distinguishable(self):
        for status in ("completed", "failed"):
            task_id = f"task-status-{status}"
            task_trace_id = task_diagnostic_identity("s1", task_id)[0]
            adapter = DiagnosticAdapter(
                NoRunRuntime(), TurnDecision(True, status, "private reason"),
                task_id=task_id, request_id=f"request-status-{status}")
            outcome = TaskDriver(self.store, adapter).run()
            self.assertEqual(outcome["status"], status)
            rows = [row for row in self.store.list_events("s1")
                    if row["payload"].get("task_trace_id") == task_trace_id]
            work = next(row for row in rows if row["kind"] == "task_work_unit")
            terminal = next(row for row in rows
                            if row["kind"] == "task_driver_finished")
            self.assertEqual(work["payload"]["status"], status)
            self.assertEqual(terminal["payload"]["status"], status)

        projected = TraceReader(self.path, session_id="s1")._read_all()
        failed_trace_id = task_diagnostic_identity("s1", "task-status-failed")[0]
        completed_trace_id = task_diagnostic_identity(
            "s1", "task-status-completed")[0]
        failed = next(event for event in projected
                      if event["kind"] == "task_driver_finished"
                      and event["task_trace_id"] == failed_trace_id)
        completed = next(event for event in projected
                         if event["kind"] == "task_driver_finished"
                         and event["task_trace_id"] == completed_trace_id)
        self.assertEqual(failed["level"], "ERROR")
        self.assertIn("任务状态 失败", failed["summary"])
        self.assertIn("任务状态 完成", completed["summary"])

    def test_late_runtime_id_links_only_its_own_work_unit(self):
        task_id = "task-late-run"
        adapter = SequentialDiagnosticAdapter(
            [LateRunRuntime(self.store, "s1", task_id),
             InvalidRunIdRuntime("s1", task_id), NoRunRuntime()],
            [TurnDecision(False, "running"),
             TurnDecision(False, "running", checkpoint_ref="existing-checkpoint"),
             TurnDecision(True, "completed")],
            task_id=task_id, request_id="request-late-run")
        TaskDriver(self.store, adapter).run()

        projected = TraceReader(self.path, session_id="s1")._read_all()
        self.assertIsNotNone(projected)
        work = [event for event in projected
                if event["kind"] == "task_work_unit"
                and event["task_id"] == task_id]
        self.assertEqual([event["run_id"] for event in work],
                         ["late-runtime-run", "", ""])
        self.assertNotIn("https://diagnostic.invalid/path", json.dumps(projected))
        task_only = [event for event in projected
                     if event["task_id"] == task_id and not event["run_id"]]
        self.assertTrue(any(event["kind"] == "task_generation_entered"
                            for event in task_only))

        tree = runtime_trace_tree(projected)
        self.assertNotIn("", tree["runs"])
        self.assertIn("late-runtime-run", tree["runs"])
        self.assertTrue(any(
            event["kind"] == "task_work_unit"
            for event in tree["runs"]["late-runtime-run"]["events"]))

        legacy_tree = runtime_trace_tree([
            {"run_id": "", "data": {"kind": "task_generation_entered"}},
            {"run_id": "run-old", "data": {"kind": "model_completed"}},
        ])
        self.assertEqual(set(legacy_tree["runs"]), {"run-old"})

    def test_cancellation_after_two_work_units_drops_previous_source_run(self):
        class CancelOnThirdCheck:
            def __init__(self):
                self.checks = 0

            def is_set(self):
                self.checks += 1
                return self.checks >= 3

        task_id = "task-cancel-after-two"
        adapter = SequentialDiagnosticAdapter(
            [LedgerRuntime(self.store, "s1", task_id, "run-cancel-1"),
             LedgerRuntime(self.store, "s1", task_id, "run-cancel-2")],
            [TurnDecision(False, "running"), TurnDecision(False, "running")],
            task_id=task_id, request_id="request-cancel-after-two")
        outcome = TaskDriver(
            self.store, adapter, cancel_event=CancelOnThirdCheck()).run()
        self.assertEqual(outcome["status"], "cancelled")

        task_trace_id = task_diagnostic_identity("s1", task_id)[0]
        rows = [row for row in self.store.list_events("s1")
                if row["payload"].get("task_trace_id") == task_trace_id]
        work = [row for row in rows if row["kind"] == "task_work_unit"]
        self.assertEqual([row["run_id"] for row in work],
                         ["run-cancel-1", "run-cancel-2", ""])
        terminal = next(row for row in rows
                        if row["kind"] == "task_driver_finished")
        self.assertNotIn("source_run_id", terminal["payload"])
        self.assertEqual(terminal["run_id"], "")

    def test_runtime_exception_keeps_pre_run_source_id_and_raw_error_hidden(self):
        adapter = DiagnosticAdapter(
            FailingRunRuntime(self.store, "s1", "task-runtime-error"),
            TurnDecision(True, "completed"), task_id="task-runtime-error",
            request_id="request-runtime-error")
        with self.assertRaisesRegex(RuntimeError, "SECRET_RUNTIME_ERROR_MARKER"):
            TaskDriver(self.store, adapter).run()

        error = next(row for row in self.store.list_events("s1")
                     if row["kind"] == "task_driver_error")
        self.assertEqual(error["payload"]["stage"], "runtime_run")
        self.assertEqual(error["payload"]["source_run_id"], "pre-run-id")
        self.assertEqual(error["run_id"], "")
        self.assertNotIn("SECRET_RUNTIME_ERROR_MARKER", json.dumps(error["payload"]))

    def test_runtime_exception_uses_id_assigned_inside_run_and_hides_error(self):
        adapter = DiagnosticAdapter(
            LateFailingRunRuntime(self.store, "s1", "task-late-runtime-error"),
            TurnDecision(True, "completed"), task_id="task-late-runtime-error",
            request_id="request-late-runtime-error")
        with self.assertRaisesRegex(RuntimeError, "SECRET_LATE_RUNTIME_ERROR_MARKER"):
            TaskDriver(self.store, adapter).run()

        error = next(row for row in self.store.list_events("s1")
                     if row["kind"] == "task_driver_error")
        self.assertEqual(error["payload"]["stage"], "runtime_run")
        self.assertEqual(error["payload"]["source_run_id"],
                         "run-created-before-error")
        self.assertEqual(error["run_id"], "")
        self.assertNotIn(
            "SECRET_LATE_RUNTIME_ERROR_MARKER", json.dumps(error["payload"]))

    def test_persistence_errors_propagate_but_diagnostic_failures_do_not(self):
        adapter = DiagnosticAdapter(NoRunRuntime(), TurnDecision(True, "completed"))
        with patch.object(self.store, "commit_task_turn",
                          side_effect=RuntimeStoreError("private disk detail")):
            with self.assertRaisesRegex(RuntimeStoreError, "private disk detail"):
                TaskDriver(self.store, adapter).run()
        error = next(row for row in self.store.list_events("s1")
                     if row["kind"] == "task_driver_error")
        self.assertEqual(error["payload"]["stage"], "task_commit")
        self.assertNotIn("private disk detail", json.dumps(error["payload"]))
        self.assertFalse(any(row["kind"] == "task_driver_finished"
                             for row in self.store.list_events("s1")))

        other = DiagnosticAdapter(
            NoRunRuntime(), TurnDecision(True, "completed", "same result"),
            task_id="task-diagnostic-write-failure",
            request_id="request-diagnostic-write-failure")
        with patch.object(self.store, "append_task_diagnostic",
                          side_effect=OSError("diagnostic sink unavailable")):
            result = TaskDriver(self.store, other).run()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["reason"], "same result")
        self.assertEqual(self.store.get_task(
            "task-diagnostic-write-failure")["status"], "completed")

    def test_diagnostic_write_drop_is_reported_as_a_warning(self):
        original = self.store.append_task_diagnostic
        calls = 0

        def fail_first(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("private sink detail")
            return original(*args, **kwargs)

        adapter = DiagnosticAdapter(
            NoRunRuntime(), TurnDecision(True, "completed"),
            task_id="task-drop-count", request_id="request-drop-count")
        with patch.object(self.store, "append_task_diagnostic", side_effect=fail_first):
            TaskDriver(self.store, adapter).run()
        summary = next(row for row in self.store.list_events("s1")
                       if row["kind"] == "diagnostics_summary")
        self.assertEqual(summary["payload"]["dropped_events"], 1)
        projected = TraceReader(self.path, session_id="s1")._read_all()
        warning = next(event for event in projected
                       if event["kind"] == "diagnostics_summary")
        self.assertEqual(warning["level"], "WARN")
        self.assertIn("1 条", warning["summary"])

    def test_all_diagnostic_writes_failing_logs_only_fixed_text_and_count(self):
        task_id = "SECRET_TASK_INPUT_MARKER"
        adapter = DiagnosticAdapter(
            NoRunRuntime(),
            TurnDecision(True, "completed", "SECRET_REASON_MARKER"),
            task_id=task_id, request_id="request-all-diagnostics-fail")
        log_calls = []

        def fail_logger(*args, **kwargs):
            log_calls.append((args, kwargs))
            raise RuntimeError("SECRET_LOGGER_ERROR_MARKER")

        with patch.object(
                self.store, "append_task_diagnostic",
                side_effect=OSError("SECRET_DIAGNOSTIC_ERROR_MARKER")), \
                patch("oi_core.task_driver._LOGGER.warning", side_effect=fail_logger):
            result = TaskDriver(self.store, adapter).run()

        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.store.get_task(task_id)["status"], "completed")
        self.assertTrue(log_calls)
        self.assertGreater(log_calls[-1][0][1], 0)
        log_text = repr(log_calls)
        for marker in (
                task_id, "SECRET_REASON_MARKER", "SECRET_DIAGNOSTIC_ERROR_MARKER",
                "SECRET_LOGGER_ERROR_MARKER"):
            self.assertNotIn(marker, log_text)

    def test_disabled_diagnostics_add_no_rows_and_validation_blocks_bad_links(self):
        before = self.store.list_events("s1")
        adapter = DiagnosticAdapter(NoRunRuntime(), TurnDecision(True, "completed"))
        TaskDriver(self.store, adapter, diagnostics=False).run()
        self.assertEqual(self.store.list_events("s1"), before)

        self.store.create_task("s1", "task-owner", "request-owner", {})
        self.store.create_task("s1", "task-other", "request-other", {})
        self.store.begin_run("s1", "run-other", task_id="task-other")
        self.store.finish_run("s1", "run-other", "completed", {})
        with self.assertRaises(RuntimeStoreError):
            self.store.append_task_diagnostic(
                "s1", "task-owner", 1, "task_work_unit", {"outcome": "committed"},
                run_id="run-other")
        with self.assertRaises(RuntimeStoreError):
            self.store.append_task_diagnostic(
                "s1", "task-owner", 2, "task_generation_entered", {"action": "resumed"})
        with self.assertRaises(RuntimeStoreError):
            self.store.append_task_diagnostic(
                "s1", "missing-task", 1, "task_generation_entered",
                {"action": "created"})
        self.store.create_session("s2", {})
        with self.assertRaises(RuntimeStoreError):
            self.store.append_task_diagnostic(
                "s2", "task-owner", 1, "task_generation_entered",
                {"action": "existing"})
        self.store.create_task("s2", "task-session-2", "request-session-2", {})
        self.store.begin_run("s2", "run-session-2", task_id="task-session-2")
        self.store.finish_run("s2", "run-session-2", "completed", {})
        with self.assertRaises(RuntimeStoreError):
            self.store.append_task_diagnostic(
                "s1", "task-owner", 1, "task_work_unit", {"outcome": "committed"},
                run_id="run-session-2")
        self.store.append_task_diagnostic(
            "s1", "task-owner", 1, "task_driver_finished",
            {"outcome": "finished", "source_run_id": "run-other",
             "reason": "secret=never-store"})
        final = self.store.list_events("s1")[-1]
        self.assertNotIn("source_run_id", final["payload"])
        self.assertNotIn("secret=never-store", json.dumps(final["payload"]))

    def test_unsafe_task_identifier_is_replaced_by_stable_opaque_token(self):
        unsafe_id = "api-key-opaque-task"
        self.store.create_task("s1", unsafe_id, "request-opaque", {})
        for action in ("created", "existing"):
            self.store.append_task_diagnostic(
                "s1", unsafe_id, 1, "task_generation_entered", {"action": action})
        rows = self.store.list_events("s1")
        first, second = (row["payload"] for row in rows)
        self.assertTrue(first["task_id"].startswith("opaque_"))
        self.assertEqual(first["task_id"], second["task_id"])
        self.assertEqual(first["task_trace_id"], second["task_trace_id"])
        self.assertNotIn(unsafe_id, json.dumps([first, second]))

    def test_task_identity_length_prefix_is_unambiguous_and_stable(self):
        first = task_diagnostic_identity("a\x00b", "c")
        second = task_diagnostic_identity("a", "b\x00c")
        self.assertNotEqual(first[0], second[0])
        self.assertEqual(first, task_diagnostic_identity("a\x00b", "c"))
        self.assertEqual(second, task_diagnostic_identity("a", "b\x00c"))
        self.assertNotIn("\x00", json.dumps([first, second]))

    def test_archive_leaves_runless_task_events_hot_without_d3_rejection(self):
        self.store.create_task("s1", "task-archive", "request-archive", {})
        self.store.append_task_diagnostic(
            "s1", "task-archive", 1, "task_generation_entered", {"action": "created"})
        outcome = self.store.archive_cold_data(
            "s1", before_time=time.time() + 10, kinds=["events"], dry_run=False)
        self.assertEqual(outcome["rejected"], [])
        self.assertEqual(outcome["archived"]["events"], 0)
        self.assertEqual(len(self.store.list_events("s1")), 1)


if __name__ == "__main__":
    unittest.main()
