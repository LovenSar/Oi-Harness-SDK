from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from harness.legacy_apps.brain.aovs.providers import Adapter
from harness.legacy_apps.brain.aovs.service import Workbench


class SearchRequestRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.workbench = Workbench(Path(self.temporary.name), lock=False)
        self.project = self.workbench.store.create_project("search recovery", "test", False)
        self.workbench.store.add_source(
            self.project["id"], "source", "LINE ONE", "source:search-recovery",
        )
        self.calls = []

        class CountingAdapter(Adapter):
            def complete(inner, *_args, **_kwargs):
                self.calls.append(True)
                raise AssertionError("a recovered search must not start a model call")

        self.workbench.engine.adapter = CountingAdapter()

    def tearDown(self):
        self.workbench.close()
        self.temporary.cleanup()

    def _run(self):
        store = self.workbench.store
        run = store.create_run(self.project["id"], "recover search", ["demo"])
        store.set_options(run["id"], {"search_mode": "off", "strategy": "fixed"})
        return store.run(run["id"])

    def test_processing_request_without_a_session_stops_for_reconciliation(self):
        run = self._run()
        request = self.workbench.store.put_object(
            self.project["id"], "search_request",
            {"mode": "best_of", "reason": "look again"},
            run["id"], "processing", "search-processing",
        )
        _profile, decision = self.workbench.engine.scheduler.choose(run)

        self.assertTrue(decision["signals"].get("search_recovery"))
        self.assertEqual(decision["signals"]["requested_search"], request["id"])

        self.workbench.engine.start(run["id"])
        finished = self.workbench.engine.wait(run["id"], timeout=30)

        self.assertEqual(finished["status"], "needs_reconciliation")
        self.assertIn("没有关联的搜索会话", finished["error"])
        self.assertEqual(self.calls, [])
        saved = self.workbench.store.object(self.project["id"], request["id"])
        self.assertEqual(saved["status"], "processing")

    def test_processing_request_reuses_a_completed_snapshot_without_a_model_call(self):
        run = self._run()
        snapshot = self.workbench.store.knowledge_snapshot(self.project["id"])
        session = self.workbench.store.put_object(
            self.project["id"], "search_session",
            {"step": run["step"], "mode": "best_of", "snapshot": snapshot,
             "candidate_ids": [], "selected_id": None, "calls": 0},
            run["id"], "completed", "search-done",
        )
        request = self.workbench.store.put_object(
            self.project["id"], "search_request",
            {"mode": "best_of", "reason": "look again",
             "search_session_id": session["id"]},
            run["id"], "processing", "search-linked",
        )

        resumed = self.workbench.engine.explorer.resume_request(run["id"], request["id"])

        self.assertTrue(resumed["reused"])
        self.assertEqual(resumed["session_id"], session["id"])
        self.assertEqual(self.calls, [])
        saved = self.workbench.store.object(self.project["id"], request["id"])
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(saved["body"]["result"]["session_id"], session["id"])

    def test_interrupted_linked_session_is_not_replayed(self):
        run = self._run()
        session = self.workbench.store.put_object(
            self.project["id"], "search_session",
            {"step": run["step"], "mode": "best_of", "error": "stopped"},
            run["id"], "interrupted", "search-stopped",
        )
        request = self.workbench.store.put_object(
            self.project["id"], "search_request",
            {"mode": "best_of", "reason": "look again",
             "search_session_id": session["id"]},
            run["id"], "processing", "search-interrupted-link",
        )

        resumed = self.workbench.engine.explorer.resume_request(run["id"], request["id"])

        self.assertTrue(resumed["needs_reconciliation"])
        self.assertIn("中断或结果未知", resumed["reason"])
        self.assertEqual(self.calls, [])
        saved = self.workbench.store.object(self.project["id"], request["id"])
        self.assertEqual(saved["status"], "processing")
