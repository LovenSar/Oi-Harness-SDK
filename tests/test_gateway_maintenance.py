"""Idle resource recovery and retention faults cannot stall the dispatcher."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import gateway as gw
from runtime_support import atomic_json


class Clock:
    def __init__(self):
        self.value = 2_000_000.0

    def __call__(self):
        return self.value


class GatewayMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.clock = Clock()
        self.state = patch.multiple(
            gw, RUNS_DIR=self.root / "runs", JOBS_FILE=self.root / "jobs.json",
            LLM_KEY_FILE=self.root / "key", TOKEN="t" * 40, CTFY_TOKEN="p" * 40,
            jobs={}, queue=[], breaker=gw.Breaker(), worker_heartbeat=self.clock.value)
        self.state.start()
        gw.RUNS_DIR.mkdir()
        self.env = patch.dict(gw.os.environ, {"CORTEX_RUNS_VOLUME": "test-runs",
                                              "CORTEX_RETENTION_DAYS": "14"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.state.stop()
        self.tmp.cleanup()

    def terminal_job(self, jid):
        path = gw.RUNS_DIR / "C1" / jid
        path.mkdir(parents=True)
        (path / "artifact.txt").write_text("retained data")
        gw.jobs[jid] = {"id": jid, "challenge_id": "C1", "state": "done", "finished_ts": 1}
        return path

    def journal(self, jid="job-instance"):
        path = gw.RUNS_DIR / ".instances" / (jid + ".json")
        atomic_json(path, {"instance_id": "instance-owned"})
        return path

    def test_failed_expiry_preserves_diagnostic_and_does_not_block_other_cleanup(self):
        failed = self.terminal_job("job-denied")
        removed = self.terminal_job("job-removable")
        delete = gw.shutil.rmtree
        def fail_one(path):
            if path == failed:
                raise PermissionError("permission denied")
            return delete(path)
        with patch.object(gw.shutil, "rmtree", side_effect=fail_one):
            gw.prune_history(now=self.clock.value)
        self.assertTrue(failed.exists())
        self.assertFalse(removed.exists())
        self.assertNotIn("artifacts_expired", gw.jobs["job-denied"])
        self.assertIn("permission denied", gw.jobs["job-denied"]["artifact_cleanup_error"])
        self.assertTrue(gw.jobs["job-removable"]["artifacts_expired"])
        persisted = json.loads(gw.JOBS_FILE.read_text())
        self.assertIn("artifact_cleanup_error", persisted["job-denied"])
        gw.prune_history(now=self.clock.value)
        self.assertFalse(failed.exists())
        self.assertTrue(gw.jobs["job-denied"]["artifacts_expired"])
        self.assertNotIn("artifact_cleanup_error", gw.jobs["job-denied"])

    def test_failed_expiry_cannot_prevent_queued_dispatch(self):
        self.terminal_job("job-denied")
        gw.queue.append("job-next")
        stop = threading.Event()
        with patch.object(gw.shutil, "rmtree", side_effect=PermissionError("permission denied")), \
                patch.object(gw, "enforce_leases"), patch.object(gw, "cleanup_instance_records"), \
                patch.object(gw, "process_job", side_effect=lambda *_args, **_kwargs: stop.set()) as process:
            gw.worker(stop)
        process.assert_called_once_with("job-next", stop_event=stop)
        self.assertEqual(gw.queue, [])
        self.assertIn("artifact_cleanup_error", gw.jobs["job-denied"])

    def test_unsafe_retention_path_is_reported_without_deleting_anything(self):
        protected = self.root / "protected" / "job-test"
        protected.mkdir(parents=True)
        (protected / "sentinel").write_text("keep")
        gw.jobs["job-test"] = {"id": "job-test", "challenge_id": "../protected",
                               "state": "done", "finished_ts": 1}
        with patch.object(gw.shutil, "rmtree") as remove:
            gw.prune_history(now=self.clock.value)
        remove.assert_not_called()
        self.assertEqual((protected / "sentinel").read_text(), "keep")
        self.assertIn("artifact_cleanup_error", gw.jobs["job-test"])
        self.assertNotIn("artifacts_expired", gw.jobs["job-test"])

    def test_maintenance_persistence_failure_remains_visible(self):
        self.terminal_job("job-finished")
        with patch.object(gw, "save_jobs", side_effect=OSError("state volume unavailable")):
            with self.assertRaisesRegex(OSError, "state volume unavailable"):
                gw.prune_history(now=self.clock.value)

    def test_idle_journal_retries_after_failure_without_waiting_for_new_job(self):
        journal = self.journal()
        stop = threading.Event()
        attempts = []
        def platform(*args):
            attempts.append(self.clock.value)
            if len(attempts) == 1:
                raise OSError("temporary platform failure")
            return {}
        waits = []
        def waiting(timeout):
            waits.append(timeout)
            self.clock.value += timeout
            if not journal.exists() or len(waits) >= 20:
                stop.set()
        with patch.object(gw.time, "monotonic", side_effect=self.clock), \
                patch.object(gw.time, "time", side_effect=self.clock), \
                patch.object(gw, "enforce_leases"), patch.object(gw, "platform_call", side_effect=platform) as cleanup, \
                patch.object(gw.queue_cv, "wait", side_effect=waiting), patch.object(gw, "process_job") as process:
            gw.worker(stop)
        self.assertEqual(cleanup.call_count, 2)
        cleanup.assert_called_with("DELETE", "/api/v1/instances/instance-owned")
        self.assertGreaterEqual(attempts[1] - attempts[0], 10)
        self.assertFalse(journal.exists())
        process.assert_not_called()

    def test_last_job_cleanup_runs_after_launcher_exits_even_when_queue_is_empty(self):
        gw.queue.append("job-last")
        stop = threading.Event()
        order = []
        journal = gw.RUNS_DIR / ".instances" / "job-last.json"
        def process(*args, **kwargs):
            order.append("launcher_started")
            self.journal("job-last")
            order.append("launcher_exited")
        def cleanup(*args):
            order.append("instance_deleted")
            stop.set()
            return {}
        with patch.object(gw, "enforce_leases"), patch.object(gw, "process_job", side_effect=process), \
                patch.object(gw, "platform_call", side_effect=cleanup):
            gw.worker(stop)
        self.assertEqual(order, ["launcher_started", "launcher_exited", "instance_deleted"])
        self.assertFalse(journal.exists())

    def test_pending_cleanup_prevents_next_launch_until_delete_succeeds(self):
        journal = self.journal()
        gw.queue.append("job-next")
        stop = threading.Event()
        order = []
        def cleanup(*args):
            order.append("delete_attempt")
            if order.count("delete_attempt") == 1:
                raise OSError("temporary platform failure")
            return {}
        def process(*args, **kwargs):
            self.assertFalse(journal.exists())
            order.append("launcher_started")
            stop.set()
        def waiting(timeout):
            self.clock.value += timeout
            if self.clock.value > 2_000_100:
                stop.set()
        with patch.object(gw.time, "monotonic", side_effect=self.clock), \
                patch.object(gw.time, "time", side_effect=self.clock), \
                patch.object(gw, "enforce_leases"), patch.object(gw, "process_job", side_effect=process), \
                patch.object(gw, "platform_call", side_effect=cleanup), \
                patch.object(gw.queue_cv, "wait", side_effect=waiting):
            gw.worker(stop)
        self.assertEqual(order, ["delete_attempt", "delete_attempt", "launcher_started"])

    def test_idle_empty_journal_scan_is_periodic(self):
        stop = threading.Event()
        calls = []
        def scan():
            calls.append(self.clock.value)
            if len(calls) == 3:
                stop.set()
        def waiting(timeout):
            self.clock.value += timeout
            if self.clock.value > 2_000_100:
                stop.set()
        with patch.object(gw.time, "monotonic", side_effect=self.clock), \
                patch.object(gw, "enforce_leases"), patch.object(gw, "cleanup_instance_records", side_effect=scan), \
                patch.object(gw.queue_cv, "wait", side_effect=waiting):
            gw.worker(stop)
        self.assertEqual(len(calls), 3)
        self.assertEqual([calls[i + 1] - calls[i] for i in range(2)], [30, 30])


if __name__ == "__main__":
    unittest.main()
