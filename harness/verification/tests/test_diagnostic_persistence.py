"""终态诊断事件与 SQLite 运行状态回归测试。"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from oi_core.policy import AllowAllPolicy
from oi_core import (
    AgentRuntime,
    ModelResponse,
    RuntimeHooks,
    SQLiteRuntimeStore,
)


class _Model:
    def complete(self, _messages):
        return ModelResponse(text="done", tool_calls=(),
                             history_items=({"role": "assistant", "content": "done"},))

    @staticmethod
    def format_tool_results(_results):
        return ({"role": "user", "content": "ok"},)


class _Tools:
    @staticmethod
    def execute(_call):
        return "ok"


def _runtime(journal=None, *, event_batch_size=1, hooks=None):
    if journal is not None:
        journal.create_session(
            "s", {}, initial_messages=[{"role": "user", "content": "test"}]
        )
    return AgentRuntime(
        _Model(), _Tools(), [{"role": "user", "content": "test"}],
        policy=AllowAllPolicy(), max_turns=1, journal=journal, session_id="s",
        event_batch_size=event_batch_size, hooks=hooks,
    )


class DiagnosticPersistenceTests(unittest.TestCase):
    def _store(self, directory: str) -> tuple[SQLiteRuntimeStore, Path]:
        path = Path(directory) / "runtime.sqlite3"
        return SQLiteRuntimeStore(path), path

    @staticmethod
    def _close_store(store: SQLiteRuntimeStore) -> None:
        close = getattr(store, "close", None)
        if callable(close):
            close()

    def test_run_summary_append_failure_finishes_as_persistence_error(self):
        with tempfile.TemporaryDirectory() as directory:
            store, path = self._store(directory)
            try:
                append_event = store.append_event

                def fail_run_summary(event):
                    if event.kind == "run_summary":
                        raise RuntimeError("injected run_summary failure")
                    return append_event(event)

                store.append_event = fail_run_summary
                runtime = _runtime(store)
                result = runtime.run()

                self.assertEqual(result.status.value, "persistence_error")
                with closing(sqlite3.connect(path)) as db:
                    status = db.execute(
                        "SELECT status FROM runs WHERE id=?", (runtime.run_id,)
                    ).fetchone()[0]
                    kinds = [row[0] for row in db.execute(
                        "SELECT kind FROM events WHERE run_id=? ORDER BY sequence",
                        (runtime.run_id,),
                    )]
                self.assertEqual(status, "persistence_error")
                self.assertNotIn("run_summary", kinds)
                self.assertIn("run_finished", kinds)
            finally:
                self._close_store(store)

    def test_checkpoint_saved_is_flushed_before_run_finished(self):
        with tempfile.TemporaryDirectory() as directory:
            store, path = self._store(directory)
            try:
                runtime = _runtime(store, event_batch_size=100)
                result = runtime.run()

                self.assertNotEqual(result.status.value, "persistence_error")
                self.assertEqual(runtime._dropped_events, 0)
                self.assertEqual(runtime._event_buffer, [])
                with closing(sqlite3.connect(path)) as db:
                    kinds = [row[0] for row in db.execute(
                        "SELECT kind FROM events WHERE run_id=? ORDER BY sequence",
                        (runtime.run_id,),
                    )]
                self.assertIn("checkpoint_saved", kinds)
                self.assertEqual(kinds[-1], "run_finished")
                self.assertEqual(result.status.value, "completed")
            finally:
                self._close_store(store)

    def test_lifecycle_hook_still_runs_without_journal(self):
        observed = []
        runtime = _runtime(hooks=RuntimeHooks(on_event=observed.append))

        result = runtime.run()

        self.assertEqual(result.status.value, "completed")
        transitions = [
            event for event in observed if event.kind == "lifecycle_transition"
        ]
        self.assertTrue(transitions)
        self.assertEqual(transitions[-1].payload["target"], "Completed")


if __name__ == "__main__":
    unittest.main()
