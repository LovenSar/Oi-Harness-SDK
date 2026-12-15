"""Local child model reconstruction and process isolation tests."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness" / "tools"))

from oi_core.budget import RequestAttemptBudget
from oi_core.tasks.subagent import SubagentRequest
from harness.tools.local_chat import Chat


class LocalSubagentProcessTests(unittest.TestCase):
    def test_local_child_uses_spawn_safe_agent_descriptor(self):
        from subagent_process_fixture import _FakeLocalAgent

        with TemporaryDirectory() as directory:
            work = Path(directory).resolve()
            parent_budget = RequestAttemptBudget(4, None)
            chat = Chat(
                _FakeLocalAgent("local isolated result"), work, None,
                domain="programming")
            chat._active_budget = parent_budget
            chat._active_run_id = "local-parent-run"
            try:
                receipt = chat.subagents.dispatch(SubagentRequest(
                    task="Return the supplied test result.", label="local-process"))
                chat.subagents.finish_run()

                self.assertEqual(receipt.status, "completed")
                self.assertEqual(receipt.summary, "local isolated result")
                self.assertEqual(receipt.usage["attempts"], 1)
                self.assertEqual(parent_budget.attempts_used, 1)
            finally:
                chat.subagents.finish_run()
                if chat.store is not None:
                    chat.store.close()

    def test_cancel_releases_chat_lock_before_interruption(self):
        from subagent_process_fixture import _FakeLocalAgent

        with TemporaryDirectory() as directory:
            chat = Chat(_FakeLocalAgent("unused"), Path(directory).resolve(), None,
                        domain="programming")
            chat._busy = True
            lock_acquired = []

            def cancel_children():
                acquired = chat._lock.acquire(timeout=1)
                lock_acquired.append(acquired)
                if acquired:
                    chat._lock.release()
                return 0

            chat.subagents.cancel_all = cancel_children
            try:
                self.assertEqual(chat.cancel(), "requested")
                self.assertEqual(lock_acquired, [True])
            finally:
                chat._busy = False

    def test_local_agent_without_spawn_descriptor_fails_closed(self):
        with TemporaryDirectory() as directory:
            chat = Chat(object(), Path(directory).resolve(), None,
                        domain="programming")
            chat._active_budget = RequestAttemptBudget(2, None)
            chat._active_run_id = "local-parent-run"
            try:
                with self.assertRaisesRegex(RuntimeError, "process_worker_descriptor"):
                    chat.subagents.dispatch(SubagentRequest(
                        task="This request must not start an in-process child."))
                self.assertEqual(chat._active_budget.attempts_used, 0)
            finally:
                chat.subagents.finish_run()


if __name__ == "__main__":
    unittest.main()
