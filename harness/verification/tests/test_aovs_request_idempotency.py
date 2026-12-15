from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from harness.legacy_apps.brain.aovs.server import Server
from harness.legacy_apps.brain.aovs.service import Workbench
from harness.legacy_apps.brain.aovs.util import AppError


class AOVSRequestIdempotencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.workbench = Workbench(Path(self.temp.name), lock=False, runtime_mode="core")
        self.project = self.workbench.store.create_project("request idempotency fixture")
        self.worker_started = threading.Event()
        self.worker_release = threading.Event()
        self.worker_runs: list[str] = []

        def hold_worker(run_id: str) -> None:
            self.worker_runs.append(run_id)
            self.worker_started.set()
            self.worker_release.wait(timeout=10)

        self.workbench.engine._worker = hold_worker

    def tearDown(self):
        self.worker_release.set()
        self.workbench.close()
        self.temp.cleanup()

    def _create(self, request_id: str, goal: str = "preserve request identity"):
        return self.workbench.engine.create(
            self.project["id"], goal, ["demo"], max_calls=2, max_budget=4096,
            max_seconds=60, request_id=request_id,
        )

    def test_repeated_request_returns_the_same_active_run(self):
        first = self._create("web-request-1")
        self.assertTrue(self.worker_started.wait(timeout=2))

        repeated = self._create("web-request-1")

        self.assertEqual(repeated["id"], first["id"])
        self.assertEqual(len(self.workbench.store.runs(self.project["id"])), 1)
        self.assertEqual(self.worker_runs, [first["id"]])
        self.assertEqual(
            self.workbench.store.run_for_request("web-request-1")["id"], first["id"],
        )
        self.assertNotIn(
            "request_fingerprint", self.workbench.public_run(repeated),
        )

    def test_request_id_cannot_be_reused_for_different_task_content(self):
        first = self._create("web-request-2")
        self.assertTrue(self.worker_started.wait(timeout=2))

        with self.assertRaises(AppError) as raised:
            self._create("web-request-2", "different goal")

        self.assertEqual(raised.exception.code, "request_id_conflict")
        self.assertEqual(len(self.workbench.store.runs(self.project["id"])), 1)
        self.assertEqual(self.worker_runs, [first["id"]])

    def test_repeated_request_does_not_restart_a_completed_run(self):
        first = self._create("web-request-3")
        self.assertTrue(self.worker_started.wait(timeout=2))
        self.workbench.store.update_run(first["id"], status="completed")
        self.worker_release.set()
        self.workbench.engine.active[first["id"]].result(timeout=2)

        repeated = self._create("web-request-3")

        self.assertEqual(repeated["id"], first["id"])
        self.assertEqual(repeated["status"], "completed")
        self.assertEqual(self.worker_runs, [first["id"]])

    def test_http_request_status_projects_the_existing_research_run(self):
        first = self._create("web-request-status")
        self.assertTrue(self.worker_started.wait(timeout=2))
        with patch.object(self.workbench.tickets, "start"), \
                patch.object(self.workbench.missions, "start"):
            server = Server(self.workbench, 0, token="request-status-token")
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            body = self._request_status(server, "web-request-status")
            self.assertEqual(body["id"], first["id"])
            self.assertNotIn("request_fingerprint", body)
            self.assertEqual(body["request_status"]["authority"], "research")
            self.assertEqual(body["request_status"]["owner_id"], first["id"])
            self.assertEqual(body["request_status"]["phase"], body["status"])
            self.assertEqual(body["request_status"]["run_id"], "")
            self.assertIsNone(body["request_status"]["domain_outcome"])

            with self.assertRaises(AppError) as raised:
                self._create("web-request-status", "different goal")
            self.assertEqual(raised.exception.code, "request_id_conflict")
            self.assertEqual(len(self.workbench.store.runs(self.project["id"])), 1)
            again = self._request_status(server, "web-request-status")
            self.assertEqual(again["request_status"], body["request_status"])

            missing = self._request_status(server, "missing-request", expected=404)
            self.assertNotIn("request_status", missing)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)

    def _request_status(self, server, request_id, expected=200):
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        try:
            connection.request(
                "GET", "/api/run-requests?" + urlencode({"request_id": request_id}),
                headers={"X-AOVS-Token": "request-status-token"},
            )
            response = connection.getresponse()
            body = json.loads(response.read().decode("utf-8"))
        finally:
            connection.close()
        self.assertEqual(response.status, expected, body)
        return body


if __name__ == "__main__":
    unittest.main()
