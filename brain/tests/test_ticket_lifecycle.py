"""Ticket cancellation and failure boundaries with real SQLite and no model calls."""
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from aovs.service import Workbench


class TicketLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.w = Workbench(Path(self.tmp.name), lock=False)
        self.s = self.w.store
        self.tickets = self.w.tickets
        self.pid = self.s.create_project("Ticket lifecycle", "Offline tests", False)["id"]
        # Preserve actual local run creation, but never start model/tool workers.
        self.starts = patch.object(self.w.engine, "start")
        self.starts.start()

    def tearDown(self):
        self.w.close()
        self.starts.stop()
        self.tmp.cleanup()

    def create(self):
        return self.tickets.create(self.pid, {"goal": "Offline ticket", "profiles": ["demo"], "repeats": 2})

    def task(self, action, errors):
        def run():
            try:
                action()
            except Exception as exc:
                errors.append(exc)
        return threading.Thread(target=run)

    def test_cancellation_holding_lock_prevents_new_launch(self):
        ticket = self.create()
        entered, release = threading.Event(), threading.Event()
        errors = []
        original = self.s.object
        def cancelling_read(pid, tid):
            if threading.current_thread() is cancel:
                entered.set()
                if not release.wait(2):
                    raise TimeoutError("test cancellation was not released")
            return original(pid, tid)
        cancel = self.task(lambda: self.tickets.cancel(self.pid, ticket["id"]), errors)
        tick = self.task(self.tickets.tick, errors)
        try:
            with patch.object(self.s, "object", side_effect=cancelling_read), \
                    patch.object(self.w.engine, "create", wraps=self.w.engine.create) as launch:
                cancel.start()
                self.assertTrue(entered.wait(1))
                tick.start()
                tick.join(1)
                self.assertFalse(tick.is_alive())
                release.set()
                cancel.join(1)
                self.assertFalse(cancel.is_alive())
                self.tickets.tick()
                launch.assert_not_called()
        finally:
            release.set()
            for thread in (cancel, tick):
                if thread.ident:
                    thread.join(2)
        self.assertEqual(errors, [])
        current = self.s.object(self.pid, ticket["id"])
        self.assertEqual(current["status"], "cancelled")
        self.assertEqual(current["body"]["runs"], [])
        self.assertEqual(self.s.project(self.pid)["id"], self.pid)

    def test_launch_holding_lock_keeps_submitted_run_when_schedule_is_cancelled(self):
        ticket = self.create()
        entered, release, cancelled = threading.Event(), threading.Event(), threading.Event()
        errors = []
        create = self.w.engine.create
        def blocked_launch(*args, **kwargs):
            entered.set()
            if not release.wait(2):
                raise TimeoutError("test launch was not released")
            return create(*args, **kwargs)
        def cancel_schedule():
            self.tickets.cancel(self.pid, ticket["id"])
            cancelled.set()
        tick = self.task(self.tickets.tick, errors)
        cancel = self.task(cancel_schedule, errors)
        try:
            with patch.object(self.w.engine, "create", side_effect=blocked_launch) as launch, \
                    patch.object(self.w.engine, "pause") as pause:
                tick.start()
                self.assertTrue(entered.wait(1))
                cancel.start()
                self.assertFalse(cancelled.wait(.1))
                release.set()
                tick.join(2)
                cancel.join(2)
                self.assertTrue(cancelled.is_set())
                self.tickets.tick()
                self.assertEqual(launch.call_count, 1)
                pause.assert_not_called()
        finally:
            release.set()
            for thread in (tick, cancel):
                if thread.ident:
                    thread.join(2)
        self.assertEqual(errors, [])
        current = self.s.object(self.pid, ticket["id"])
        self.assertEqual(current["status"], "cancelled")
        self.assertEqual(len(current["body"]["runs"]), 1)
        self.assertEqual(self.s.run(current["body"]["runs"][0])["status"], "queued")
        with self.s.connect() as connection:
            revisions = connection.execute(
                "SELECT status FROM object_revisions WHERE object_id=? ORDER BY revision", (ticket["id"],)
            ).fetchall()
        self.assertEqual([row["status"] for row in revisions], ["scheduled", "launching", "running"])

    def ordered_tickets(self):
        bad, good = self.create(), self.create()
        self.s.put_object(self.pid, "ticket", {**bad["body"], "runs": ["missing-run"]},
                          status="running", oid=bad["id"])
        objects = self.s.objects
        def ordered(pid, kind=None, **kwargs):
            result = objects(pid, kind, **kwargs)
            return sorted(result, key=lambda ticket: ticket["id"] != bad["id"])
        return bad, good, ordered

    def test_broken_running_ticket_does_not_starve_later_schedule(self):
        bad, good, ordered = self.ordered_tickets()
        with patch.object(self.s, "objects", side_effect=ordered), \
                patch.object(self.w.engine, "create", wraps=self.w.engine.create) as launch, \
                self.assertLogs("aovs.jobs", level="ERROR"):
            self.tickets.tick()
        self.assertEqual(launch.call_count, 1)
        self.assertEqual(self.s.object(self.pid, bad["id"])["status"], "attention")
        self.assertTrue(self.s.object(self.pid, bad["id"])["body"]["attention_reason"])
        self.assertEqual(self.s.object(self.pid, good["id"])["status"], "running")
        self.assertTrue(self.tickets.last_error)
        self.assertIsNone(self.tickets.last_success)
        self.tickets.tick()
        self.assertEqual(self.tickets.last_error, "")
        self.assertIsNotNone(self.tickets.last_success)

    def test_unknown_external_effect_moves_ticket_to_attention(self):
        ticket = self.create()
        self.tickets.tick()
        ticket = self.s.object(self.pid, ticket['id'])
        run_id = ticket['body']['runs'][0]
        self.s.update_run(run_id, status='needs_reconciliation')

        self.tickets.tick()

        saved = self.s.object(self.pid, ticket['id'])
        self.assertEqual(saved['status'], 'attention')
        self.assertEqual(saved['body']['attention_reason'], 'needs_reconciliation')

    def test_failed_diagnostic_persistence_is_visible_and_does_not_starve_other_ticket(self):
        bad, good, ordered = self.ordered_tickets()
        put = self.s.put_object
        def fail_attention(*args, **kwargs):
            if kwargs.get("oid") == bad["id"] and kwargs.get("status") == "attention":
                raise OSError("database temporarily unavailable")
            return put(*args, **kwargs)
        with patch.object(self.s, "objects", side_effect=ordered), \
                patch.object(self.s, "put_object", side_effect=fail_attention), \
                self.assertLogs("aovs.jobs", level="ERROR") as logs:
            self.tickets.tick()
        self.assertEqual(self.s.object(self.pid, bad["id"])["status"], "running")
        self.assertEqual(self.s.object(self.pid, good["id"])["status"], "running")
        self.assertIn("database temporarily unavailable", self.tickets.last_error)
        self.assertIsNone(self.tickets.last_success)
        self.assertTrue(any("database temporarily unavailable" in entry for entry in logs.output))

    def test_launch_link_failure_preserves_submitted_run_and_never_relaunches(self):
        ticket = self.create()
        put = self.s.put_object
        def fail_link(*args, **kwargs):
            if kwargs.get("status") == "running":
                raise OSError("link persistence failed")
            return put(*args, **kwargs)
        with patch.object(self.s, "put_object", side_effect=fail_link), \
                patch.object(self.w.engine, "create", wraps=self.w.engine.create) as launch, \
                self.assertLogs("aovs.jobs", level="ERROR"):
            self.tickets.tick()
            self.tickets.tick()
        self.assertEqual(launch.call_count, 1)
        current = self.s.object(self.pid, ticket["id"])
        self.assertEqual(current["status"], "attention")
        self.assertEqual(len(current["body"]["runs"]), 1)

    def test_background_scan_errors_are_redacted_and_not_reported_as_success(self):
        secret = "sensitive-test-api-key"
        with patch.object(self.tickets.stop_event, "wait", side_effect=[False, True]), \
                patch.object(self.s, "projects", side_effect=OSError("failure " + secret)), \
                patch.object(self.w.config, "redact", side_effect=lambda value: value.replace(secret, "[REDACTED]")), \
                self.assertLogs("aovs.jobs", level="ERROR") as logs:
            self.tickets.start()
            self.tickets.thread.join(2)
        self.assertFalse(self.tickets.thread.is_alive())
        self.assertIsNone(self.tickets.last_success)
        self.assertIn("[REDACTED]", self.tickets.last_error)
        self.assertNotIn(secret, self.tickets.last_error + "".join(logs.output))


if __name__ == "__main__":
    unittest.main()
