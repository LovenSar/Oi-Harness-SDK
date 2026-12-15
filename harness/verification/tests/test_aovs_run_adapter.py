from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_runtime.task_driver import TaskDriver
from harness.legacy_apps.brain.aovs.research import validate_options
from harness.legacy_apps.brain.aovs.run_adapter import AOVSRunAdapter
from harness.legacy_apps.brain.aovs.service import Workbench


class AOVSRunAdapterTests(unittest.TestCase):
    def _build_run(self, workbench, *, options=None):
        project = workbench.store.create_project(
            "run driver fixture", "scope", False)
        workbench.store.add_source(
            project["id"], "fixture",
            "Preserve source scope.\nKeep limitations.\n", "fixture:aovs-core")
        run = workbench.store.create_run(
            project["id"], "exercise the run driver", ["demo"], "demo",
            4, 16, 500000, 60)
        rid = run["id"]
        workbench.store.set_options(
            rid, options if options is not None else validate_options(None))
        workbench.store.subscribe(rid)
        return rid

    def test_full_run_drives_solver_then_review_to_needs_review(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(
                Path(temporary), lock=False, runtime_mode="core")
            try:
                rid = self._build_run(workbench)
                adapter = AOVSRunAdapter(workbench.engine, rid)
                outcome = TaskDriver(
                    workbench.runtime_store, adapter).run()

                self.assertEqual(
                    workbench.store.run(rid)["status"], "needs_review")
                self.assertEqual(outcome["status"], "waiting_approval")
                task = workbench.runtime_store.task_by_request(
                    f"aovs-run-{rid}", rid)
                self.assertEqual(task["status"], "waiting_approval")
            finally:
                workbench.close()

    def test_search_side_path_runs_a_search_session_before_solver(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(
                Path(temporary), lock=False, runtime_mode="core")
            try:
                options = validate_options(None)
                options["search_mode"] = "best_of"
                rid = self._build_run(workbench, options=options)
                adapter = AOVSRunAdapter(workbench.engine, rid)
                TaskDriver(workbench.runtime_store, adapter).run()

                sessions = workbench.store.objects(
                    workbench.store.run(rid)["project_id"],
                    "search_session")
                self.assertTrue(sessions)
            finally:
                workbench.close()


if __name__ == "__main__":
    unittest.main()
