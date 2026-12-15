from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from harness.legacy_apps.brain.aovs.service import Workbench
from harness.legacy_apps.brain.aovs.util import AppError


class AOVSRuntimeCancellationTests(unittest.TestCase):
    def test_model_cancellation_finishes_both_runtime_ledgers(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
            request_started = threading.Event()
            cancellation_observed = threading.Event()
            call_count = []

            def block_until_cancel(_profile, _key, _payload, _meta, cancel_event=None):
                call_count.append(True)
                request_started.set()
                if cancel_event is None or not cancel_event.wait(5):
                    raise TimeoutError("test request did not receive cancellation")
                cancellation_observed.set()
                raise AppError("injected model cancellation", 409, "cancelled")

            try:
                workbench.engine.adapter.complete = block_until_cancel
                project = workbench.store.create_project(
                    "cancelled model request", "test", False)
                workbench.store.add_source(project["id"], "fixture", "evidence\n",
                                           "fixture:aovs-model-cancel")
                run = workbench.engine.create(
                    project["id"], "cancel during model request", ["demo"],
                    max_calls=2, max_budget=500000, max_seconds=60)

                self.assertTrue(request_started.wait(5))
                workbench.engine.pause(run["id"], cancel=True)
                stopped = workbench.engine.wait(run["id"], timeout=10)

                self.assertEqual(stopped["status"], "cancelled")
                self.assertTrue(cancellation_observed.is_set())
                self.assertEqual(len(call_count), 1)
                session_id = f"aovs-{run['id']}-0-demo"
                runtime_runs = workbench.runtime_store.list_runs(session_id)
                self.assertEqual([item["status"] for item in runtime_runs], ["cancelled"])
                runtime_events = workbench.runtime_store.list_events(session_id)
                self.assertTrue(any(
                    item["kind"] == "run_stopped" and
                    item["payload"].get("reason") == "cancelled" and
                    item["payload"].get("phase") == "model"
                    for item in runtime_events))
                with workbench.store.connect() as db:
                    calls = db.execute(
                        "SELECT status FROM calls WHERE run_id=?", (run["id"],)
                    ).fetchall()
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0]["status"], "error_or_unknown")
            finally:
                workbench.close()
