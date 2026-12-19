from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from oi_core.contracts import ModelResponse, SessionSpec, ToolCall, ToolResult
from adapters.ctf.ctf_journal import (
    CTFJournalError, CTFRunJournal, CTFWorkspaceLease,
)
from oi_core.state import RuntimeState
from oi_core.tools import TOOL_SPECS


class CTFRunJournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db_path = self.root / "runtime.sqlite3"
        self.state_path = self.root / "runtime_state.json"
        session_spec = SessionSpec(
            domain="ctf", workspace=str(self.root.resolve()),
            model_config_id="fixture:model",
            model_config_fingerprint="a" * 64,
            policy_version="ctf-test-policy-v1",
            capabilities=tuple(sorted({capability for spec in TOOL_SPECS.values()
                                       for capability in spec.capabilities})),
            config_version="ctf-test-v1", execution_profile="local",
        )
        self.metadata = {
            **session_spec.to_dict(), "runtime": "core-v1", "schema_version": 3,
            "challenge_id": "C1", "target_instance": "i1",
            "tool_names": sorted(TOOL_SPECS),
        }
        self.messages = [{"role": "system", "content": "CTF instructions"}]

    def tearDown(self):
        self.temp.cleanup()

    def _open(self, state=None, *, prior_work=False):
        return CTFRunJournal.open(
            self.db_path, state or RuntimeState(challenge_id="C1"), self.state_path,
            self.metadata, self.messages, prior_work=prior_work,
        )

    @staticmethod
    def _record_tool_result(journal, *, status="completed", unknown=False):
        store = journal.store
        run_id = "run-1"
        call = ToolCall("call-1", "submit_flag", {"flag": "FLAG{candidate}"})
        store.begin_run(journal.session_id, run_id, [{"role": "user", "content": "submit"}])
        store.commit_model_response(
            journal.session_id, run_id, "turn-1",
            ModelResponse(text="submit", tool_calls=(call,),
                          history_items=({"role": "assistant", "content": "submit"},)),
        )
        store.start_tool_calls(run_id, [call])
        result = ToolResult("call-1", "submit_flag", "✅ CORRECT", status,
                            side_effect_unknown=unknown)
        store.finish_tool_call(run_id, result)
        store.commit_tool_results(
            journal.session_id, run_id, [result],
            [{"role": "user", "content": "✅ CORRECT"}],
        )
        store.finish_run(journal.session_id, run_id, "completed", {})
        return run_id, call, result

    def test_new_session_identity_and_transcript_survive_restart(self):
        state = RuntimeState(challenge_id="C1")
        journal = self._open(state)
        session_id = journal.session_id
        journal.store.begin_run(session_id, "run-1")
        journal.store.commit_model_response(
            session_id, "run-1", "turn-1",
            ModelResponse(text="answer", history_items=({"role": "assistant",
                                                           "content": "answer"},)),
        )
        journal.store.finish_run(session_id, "run-1", "completed", {})
        journal.close()

        restored_state = RuntimeState.from_dict(
            json.loads(self.state_path.read_text(encoding="utf-8")))
        restored = self._open(restored_state)
        try:
            self.assertEqual(restored.session_id, session_id)
            self.assertEqual(restored.messages[-1], {"role": "assistant", "content": "answer"})
        finally:
            restored.close()

    def test_prior_work_without_journal_identity_fails_closed(self):
        with self.assertRaisesRegex(CTFJournalError, "identity") as raised:
            self._open(RuntimeState(challenge_id="C1", request_attempts=1), prior_work=True)
        self.assertEqual(raised.exception.stop_reason, "runtime_journal_unknown")

    def test_resume_rejects_a_changed_session_model_fingerprint(self):
        state = RuntimeState(challenge_id="C1")
        journal = self._open(state)
        journal.close()
        self.metadata["model_config_fingerprint"] = "b" * 64

        with self.assertRaises(CTFJournalError) as raised:
            self._open(state)

        self.assertEqual(raised.exception.stop_reason, "runtime_journal_invalid")

    def test_resume_rejects_a_changed_host_execution_id(self):
        self.metadata["execution_id"] = "job-one"
        state = RuntimeState(challenge_id="C1")
        journal = self._open(state)
        journal.close()
        self.metadata["execution_id"] = "job-two"

        with self.assertRaises(CTFJournalError) as raised:
            self._open(state, prior_work=True)

        self.assertEqual(raised.exception.stop_reason, "runtime_journal_invalid")

    def test_resume_rejects_a_changed_ctf_task_fingerprint(self):
        self.metadata["task_fingerprint"] = "a" * 64
        state = RuntimeState(challenge_id="C1")
        journal = self._open(state)
        journal.close()
        self.metadata["task_fingerprint"] = "b" * 64

        with self.assertRaises(CTFJournalError) as raised:
            self._open(state)

        self.assertEqual(raised.exception.stop_reason, "runtime_journal_invalid")

    def test_resume_accepts_legacy_session_without_unset_context_window_field(self):
        state = RuntimeState(challenge_id="C1")
        journal = self._open(state)
        with journal.store._transaction() as db:
            row = db.execute("SELECT metadata_json FROM sessions WHERE id=?",
                             (journal.session_id,)).fetchone()
            old_metadata = json.loads(row["metadata_json"])
            old_metadata.pop("context_window_tokens", None)
            db.execute("UPDATE sessions SET metadata_json=? WHERE id=?",
                       (json.dumps(old_metadata), journal.session_id))
        journal.close()

        resumed = self._open(state)
        try:
            self.assertEqual(resumed.session_id, state.runtime_journal_session_id)
        finally:
            resumed.close()

    def test_missing_session_spec_fails_closed_before_creating_a_journal(self):
        self.metadata.pop("capabilities")

        with self.assertRaises(CTFJournalError) as raised:
            self._open()

        self.assertEqual(raised.exception.stop_reason, "runtime_journal_invalid")
        self.assertFalse(self.db_path.exists())

    def test_legacy_session_with_prior_work_is_marked_unknown(self):
        legacy_metadata = {
            "domain": "ctf", "schema_version": 3,
            "challenge_id": "C1", "target_instance": "i1",
        }

        with self.assertRaises(CTFJournalError) as raised:
            CTFRunJournal.open(
                self.db_path, RuntimeState(challenge_id="C1"), self.state_path,
                legacy_metadata, self.messages, prior_work=True,
            )

        self.assertEqual(raised.exception.stop_reason, "runtime_journal_unknown")
        self.assertFalse(self.db_path.exists())

    def test_whole_ctf_task_lease_blocks_parallel_starts_and_allows_inner_turns(self):
        first_state = RuntimeState(challenge_id="C1")
        first = self._open(first_state)
        session_id = first.session_id
        second_state = RuntimeState(challenge_id="C1")

        with self.assertRaises(CTFJournalError) as raised:
            self._open(second_state)
        self.assertEqual(raised.exception.stop_reason, "runtime_journal_busy")
        self.assertEqual(second_state.runtime_journal_session_id, "")
        self.assertEqual(
            RuntimeState.from_dict(json.loads(self.state_path.read_text(encoding="utf-8")))
            .runtime_journal_session_id,
            session_id,
        )

        first.store.begin_run(session_id, "turn-run")
        first.store.finish_run(session_id, "turn-run", "completed", {})
        first.close()

        with self.assertRaises(CTFJournalError) as raised:
            self._open(second_state)
        self.assertEqual(raised.exception.stop_reason, "runtime_journal_unknown")

    def test_external_workspace_lease_outlives_journal_connection(self):
        lease = CTFWorkspaceLease.acquire(self.db_path)
        self.assertIsNotNone(lease)
        journal = CTFRunJournal.open(
            self.db_path, RuntimeState(challenge_id="C1"), self.state_path,
            self.metadata, self.messages, prior_work=False, run_lease=lease,
        )
        journal.close()

        competing = CTFWorkspaceLease.acquire(self.db_path)
        self.assertIsNone(competing)
        lease.close()

        acquired_after_close = CTFWorkspaceLease.acquire(self.db_path)
        self.assertIsNotNone(acquired_after_close)
        acquired_after_close.close()

    def test_workspace_lease_excludes_a_second_process(self):
        lease = CTFWorkspaceLease.acquire(self.db_path)
        self.assertIsNotNone(lease)
        script = (
            "import sys; "
            "from adapters.ctf.ctf_journal import CTFWorkspaceLease; "
            "lease = CTFWorkspaceLease.acquire(sys.argv[1]); "
            "print('busy' if lease is None else 'acquired'); "
            "lease.close() if lease is not None else None"
        )
        root = Path(__file__).resolve().parents[3]
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (
            str(root / "harness" / "src"), env.get("PYTHONPATH", ""))))
        try:
            child = subprocess.run(
                [sys.executable, "-c", script, str(self.db_path)],
                cwd=root, env=env,
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(child.returncode, 0, child.stderr)
            self.assertEqual(child.stdout.strip(), "busy")
        finally:
            lease.close()

        child = subprocess.run(
            [sys.executable, "-c", script, str(self.db_path)],
            cwd=root, env=env,
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertEqual(child.stdout.strip(), "acquired")

    def test_unknown_tool_outcome_is_recovered_from_sqlite(self):
        journal = self._open()
        self._record_tool_result(journal, status="failed", unknown=True)
        state = RuntimeState.from_dict(json.loads(self.state_path.read_text(encoding="utf-8")))
        journal.close()

        with self.assertRaises(CTFJournalError) as raised:
            self._open(state, prior_work=True)
        self.assertEqual(raised.exception.stop_reason, "needs_reconciliation")
        self.assertEqual(raised.exception.pending_reconciliation[0]["call_id"], "call-1")
        self.assertEqual(raised.exception.pending_reconciliation[0]["tool_name"], "submit_flag")

    def test_unapplied_domain_result_blocks_restart_instead_of_replaying_it(self):
        journal = self._open()
        self._record_tool_result(journal)
        state = RuntimeState.from_dict(json.loads(self.state_path.read_text(encoding="utf-8")))
        journal.close()

        with self.assertRaises(CTFJournalError) as raised:
            self._open(state, prior_work=True)
        self.assertEqual(raised.exception.stop_reason, "runtime_journal_interrupted")
        self.assertIn("not applied", str(raised.exception))

    def test_applied_domain_result_can_be_loaded_without_reexecution(self):
        journal = self._open()
        run_id, call, result = self._record_tool_result(journal)
        journal.mark_results_applied(run_id, [result.call_id])
        marker = next(event for event in journal.store.list_events(journal.session_id)
                      if event["kind"] == CTFRunJournal.RESULTS_APPLIED_EVENT)
        self.assertEqual(len(marker["payload"]["result_sha256"][call.id]), 64)
        state = RuntimeState.from_dict(
            json.loads(self.state_path.read_text(encoding="utf-8")))
        journal.close()

        restored = self._open(state, prior_work=True)
        try:
            applied = restored.applied_tool_invocations()
            self.assertEqual(len(applied), 1)
            self.assertEqual(applied[0]["call_id"], call.id)
            self.assertEqual(applied[0]["result"]["output"], "✅ CORRECT")
        finally:
            restored.close()

    def test_resume_hints_consume_checkpoint_turn_position_budget(self):
        """E2：重开后 journal.checkpoint 被 resume_hints 真正消费，带出 turn/position/预算提示。"""
        journal = self._open()
        run_id, call, result = self._record_tool_result(journal)
        journal.mark_results_applied(run_id, [result.call_id])
        journal.store.save_checkpoint(journal.session_id, run_id, {
            "turn": 5,
            "budget": {"max_attempts": 8, "attempts_used": 3,
                       "max_tokens": 600, "tokens_used": 55},
            "unfinished_calls": [], "pending_approvals": [], "subtask_refs": [],
        })
        state = RuntimeState.from_dict(
            json.loads(self.state_path.read_text(encoding="utf-8")))
        journal.close()

        restored = self._open(state, prior_work=True)
        try:
            hints = restored.resume_hints()
            self.assertEqual(hints["turn"], 5)
            self.assertIsNotNone(hints["position"])
            self.assertLessEqual(hints["position"], hints["message_count"])
            self.assertEqual(hints["budget"]["tokens_used"], 55)
            self.assertEqual(hints["budget"]["max_attempts"], 8)
            # 原始快照仍挂在 journal.checkpoint 上，供内核计划构造读取。
            self.assertEqual(restored.checkpoint["state"]["turn"], 5)
        finally:
            restored.close()

    def test_changed_result_after_domain_application_fails_closed(self):
        state = RuntimeState(challenge_id="C1")
        journal = self._open(state)
        run_id, call, result = self._record_tool_result(journal)
        journal.mark_results_applied(run_id, [result.call_id])
        with journal.store._transaction() as db:
            db.execute("UPDATE tool_invocations SET result_json=? WHERE run_id=? AND call_id=?",
                       (json.dumps({
                           "call_id": call.id, "name": call.name,
                           "output": "✅ CORRUPTED", "status": result.status,
                           "error": result.error,
                           "side_effect_unknown": result.side_effect_unknown,
                           "artifact_uri": "",
                       }, ensure_ascii=False, separators=(",", ":")), run_id, call.id))
        journal.close()

        with self.assertRaises(CTFJournalError) as raised:
            self._open(state, prior_work=True)

        self.assertEqual(raised.exception.stop_reason, "runtime_journal_invalid")
        self.assertIn("changed", str(raised.exception))

    def test_legacy_result_marker_without_hash_remains_readable(self):
        state = RuntimeState(challenge_id="C1")
        journal = self._open(state)
        run_id, call, _result = self._record_tool_result(journal)
        journal.store.append_run_event(
            journal.session_id, run_id, CTFRunJournal.RESULTS_APPLIED_EVENT,
            {"call_ids": [call.id]},
        )
        journal.close()

        restored = self._open(state, prior_work=True)
        try:
            self.assertEqual(len(restored.applied_tool_invocations()), 1)
        finally:
            restored.close()

    def test_result_marker_for_unknown_call_fails_closed(self):
        state = RuntimeState(challenge_id="C1")
        journal = self._open(state)
        run_id, _call, result = self._record_tool_result(journal)
        journal.mark_results_applied(run_id, [result.call_id])
        journal.store.append_run_event(
            journal.session_id, run_id, CTFRunJournal.RESULTS_APPLIED_EVENT,
            {"call_ids": ["missing-call"]},
        )
        journal.close()

        with self.assertRaises(CTFJournalError) as raised:
            self._open(state, prior_work=True)

        self.assertEqual(raised.exception.stop_reason, "runtime_journal_invalid")
        self.assertIn("unknown call", str(raised.exception))

    def test_task_request_is_consumed_and_stop_projects_without_acceptance(self):
        fingerprint = "ab" * 32
        metadata = {**self.metadata, "execution_id": "job-1", "task_fingerprint": fingerprint}
        state = RuntimeState(challenge_id="C1")
        journal = CTFRunJournal.open(
            self.db_path, state, self.state_path, metadata, self.messages, prior_work=False,
        )
        try:
            before = journal.store.load_messages(journal.session_id)
            request = journal.bind_task_request(metadata, 1800)
            self.assertEqual(request.request_id, "job-1")
            self.assertEqual(request.timeout_seconds, 1800)
            self.assertEqual(request.input_text, f"challenge:C1\nfingerprint:{fingerprint}")
            self.assertEqual(journal.store.load_messages(journal.session_id), before)
            self.assertEqual(journal.store.pending_session_inputs(journal.session_id), [])
            waiting = journal.task_status()
            self.assertEqual(waiting.authority, "runtime")
            self.assertEqual(waiting.owner_id, journal.session_id)
            self.assertEqual(waiting.phase, "idle")
            self.assertIsNone(waiting.domain_outcome)

            resumed = journal.bind_task_request(metadata, 60)
            self.assertEqual(resumed.timeout_seconds, 1800)
            journal.record_task_stop("deadline_exceeded")
            journal.record_task_stop("deadline_exceeded")
            stopped = journal.task_status()
            self.assertEqual(stopped.phase, "deadline_exceeded")
            self.assertIsNone(stopped.domain_outcome)
            with self.assertRaises(CTFJournalError) as raised:
                journal.record_task_stop("cancelled")
            self.assertEqual(raised.exception.stop_reason, "runtime_journal_invalid")
            self.assertEqual(journal.task_status().phase, "deadline_exceeded")
            with self.assertRaises(CTFJournalError) as conflict:
                journal.bind_task_request(
                    {**metadata, "task_fingerprint": "cd" * 32}, 1800,
                )
            self.assertEqual(conflict.exception.stop_reason, "runtime_journal_invalid")
            self.assertEqual(journal.task_status().request_id, "job-1")
        finally:
            journal.close()

    def test_unfinished_task_keeps_the_session_phase_after_restart(self):
        metadata = {**self.metadata, "task_fingerprint": "ef" * 32}
        state = RuntimeState(challenge_id="C1")
        journal = CTFRunJournal.open(
            self.db_path, state, self.state_path, metadata, self.messages, prior_work=False,
        )
        request = journal.bind_task_request(metadata, 90)
        session_id = journal.session_id
        journal.close()

        restored = CTFRunJournal.open(
            self.db_path, state, self.state_path, metadata, self.messages, prior_work=False,
        )
        try:
            self.assertEqual(request.request_id, session_id)
            status = restored.task_status()
            self.assertEqual(status.phase, "idle")
            self.assertNotEqual(status.phase, "deadline_exceeded")
            self.assertIsNone(status.domain_outcome)
        finally:
            restored.close()

    def test_non_terminal_pauses_are_not_mirrored_as_task_stops(self):
        metadata = {**self.metadata, "execution_id": "job-1",
                    "task_fingerprint": "ab" * 32}
        state = RuntimeState(challenge_id="C1")
        journal = CTFRunJournal.open(
            self.db_path, state, self.state_path, metadata, self.messages,
            prior_work=False,
        )
        try:
            journal.bind_task_request(metadata, 1800)
            # Turn-limit and approval pauses must not occupy the stop event.
            journal.record_task_stop("max_turns")
            journal.record_task_stop("waiting_approval")
            self.assertEqual(journal.task_status().phase, "idle")
            stop_events = [
                event for event in journal.store.list_domain_events(
                    "ctf", journal.session_id)
                if event["kind"] == journal.TASK_STOP_KIND
            ]
            self.assertEqual(stop_events, [])
            # The real terminal reason then records without conflict.
            journal.record_task_stop("done")
            self.assertEqual(journal.task_status().phase, "done")
            # Replaying the same terminal reason stays idempotent.
            journal.record_task_stop("done")
            self.assertEqual(journal.task_status().phase, "done")
        finally:
            journal.close()


if __name__ == "__main__":
    unittest.main()
