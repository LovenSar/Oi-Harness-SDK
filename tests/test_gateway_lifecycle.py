"""Failure/restart boundaries must preserve one durable owner of each attempt."""
import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import gateway as gw
from agent_runtime.contracts import ModelResponse, SessionSpec, ToolCall, ToolResult
from agent_runtime.domains.ctf_journal import CTFRunJournal
from agent_runtime.state import RuntimeState
from agent_runtime.tools import TOOL_SPECS
from agent_broker import AgentBroker, BrokerError
from cortex import Cortex
from runtime_support import StateLock, atomic_json


class GatewayLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cx = Cortex(str(self.root / "graph.db"))
        self.patch = patch.multiple(
            gw, cx=self.cx, TOKEN="t" * 40, STATE_DIR=self.root, RUNS_DIR=self.root / "runs",
            JOBS_FILE=self.root / "jobs.json", LLM_KEY_FILE=self.root / "llm.key",
            jobs={}, queue=[], current_proc=None, current_job_id=None, agent_broker=AgentBroker(),
            worker_heartbeat=gw.time.monotonic())
        self.patch.start()
        gw.RUNS_DIR.mkdir()

    def tearDown(self):
        self.patch.stop()
        self.cx.close()
        self.tmp.cleanup()

    def job(self):
        iid = self.cx.open_intent("C1", 0, 50, "initial")
        job = dict(id="job-test", challenge_id="C1", state="queued", intent_id=iid,
                   tier=0, timeout=300, meta={"questions": [{"id": "q1"}]},
                   run_dir=str(gw.RUNS_DIR / "C1" / "job-test"))
        gw.jobs[job["id"]] = job
        gw.save_jobs()
        return job

    def receipt(self, job):
        atomic_json(gw.RUNS_DIR / ".verified" / (job["id"] + ".json"), {
            "verification_source": "launcher_platform", "answers": {"q1": "FLAG{ok}"},
            "solved": ["q1"], "fully_solved": True,
            "platform_verification": {"q1": {"correct": True, "status": "correct"}}})

    def test_failed_claim_persistence_never_launches_and_settles_intent(self):
        job = self.job()
        real_save = gw.save_jobs
        calls = []
        def fail_once():
            calls.append(1)
            if len(calls) == 1:
                raise OSError("disk full")
            real_save()
        with patch.object(gw, "save_jobs", side_effect=fail_once), patch.object(gw.subprocess, "Popen") as launch:
            gw.process_job(job["id"])
        launch.assert_not_called()
        self.assertEqual(job["state"], "failed")
        self.assertEqual(self.cx.intent(job["intent_id"])["state"], "failed")
        self.assertIn("finished_ts", job)
        self.assertEqual(json.loads(gw.JOBS_FILE.read_text())[job["id"]]["state"], "failed")

    def test_solver_environment_receives_durable_gateway_job_id(self):
        job = self.job()
        proc = Mock()
        proc.wait.return_value = 0

        with patch.object(gw.subprocess, "Popen", return_value=proc) as launch:
            gw.process_job(job["id"])

        self.assertEqual(launch.call_args.kwargs["env"]["CORTEX_JOB_ID"], job["id"])

    def test_intent_creation_and_superseding_are_atomic(self):
        job = self.job()
        self.cx.claim(job["intent_id"])
        self.cx.fail(job["intent_id"], 0)
        self.cx.conn.execute("CREATE TRIGGER reject_supersede BEFORE UPDATE ON cortex_intent "
                             "BEGIN SELECT RAISE(ABORT,'test'); END")
        with self.assertRaises(Exception):
            self.cx.open_intent("C1", 1, 100, "next")
        self.assertEqual(len(self.cx.intents()), 1)
        self.assertEqual(self.cx.intent(job["intent_id"])["state"], "failed")

    def test_termination_failure_cannot_skip_intent_failure_cleanup(self):
        job = self.job()
        with patch.object(gw.subprocess, "Popen", side_effect=OSError("launch failed")), \
                patch.object(gw, "terminate_process", side_effect=OSError("termination failed")):
            gw.process_job(job["id"])
        self.assertEqual(job["state"], "failed")
        self.assertEqual(self.cx.intent(job["intent_id"])["state"], "failed")

    def test_execution_error_preserves_already_accepted_answer(self):
        job = self.job()
        proc = Mock()
        proc.wait.side_effect = TimeoutError("execution deadline")
        def launch(*args, **kwargs):
            self.receipt(job)
            return proc
        with patch.object(gw.subprocess, "Popen", side_effect=launch), patch.object(gw, "terminate_process"):
            gw.process_job(job["id"])
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["domain_outcome"]["status"], "accepted")
        self.assertEqual(self.cx.intent(job["intent_id"])["state"], "done")
        self.assertEqual(self.cx.solved_challenges(None)[0]["challenge_id"], "C1")

    def test_unresolved_receipt_requires_restart_and_late_success_is_recovered(self):
        job = self.job()
        proc = Mock()
        proc.wait.return_value = 0
        started, release = threading.Event(), threading.Event()
        requests, errors = [], []
        class ShortWaitLock:
            def __init__(self):
                self.lock = threading.Lock()
            def acquire(self, blocking=True, timeout=-1):
                return self.lock.acquire(blocking, .02 if timeout == 35 else timeout)
            def release(self):
                self.lock.release()
        def platform(*args):
            started.set()
            if not release.wait(2):
                raise TimeoutError("test receipt was not released")
            return {"correct": True}
        def launch(*args, **kwargs):
            token = kwargs["env"]["CORTEX_AGENT_TOKEN"]
            gw.agent_broker.grants[token]["lock"] = ShortWaitLock()
            atomic_json(gw.RUNS_DIR / ".instances" / (job["id"] + ".json"), {"instance_id": "instance-owned"})
            def submit():
                try:
                    gw.agent_broker.handle(token, "submit", {"question_id": "q1", "answer": "FLAG{ok}"},
                                           platform, lambda: "")
                except Exception as exc:
                    errors.append(exc)
            request = threading.Thread(target=submit)
            requests.append(request)
            request.start()
            self.assertTrue(started.wait(1))
            return proc
        try:
            with patch.object(gw.subprocess, "Popen", side_effect=launch):
                with self.assertRaises(gw.RecoveryRequired):
                    gw.process_job(job["id"])
            self.assertEqual(job["state"], "interrupted")
            self.assertEqual(self.cx.intent(job["intent_id"])["state"], "claimed")
        finally:
            release.set()
            for request in requests:
                request.join(timeout=2)
        self.assertEqual(errors, [])
        gw.load_jobs()
        gw.reconcile()
        self.assertEqual(gw.jobs[job["id"]]["state"], "done")
        self.assertEqual(self.cx.solved_challenges(None)[0]["challenge_id"], "C1")

    def test_final_persistence_error_cannot_hide_required_restart(self):
        job = self.job()
        proc = Mock()
        proc.wait.return_value = 0
        save = gw.save_jobs
        attempts = []
        def save_once():
            attempts.append(1)
            if len(attempts) > 1:
                raise OSError("disk full")
            save()
        def unresolved(token, wait=False):
            if wait:
                raise BrokerError("unresolved request", 409)
        with patch.object(gw.subprocess, "Popen", return_value=proc), \
                patch.object(gw.agent_broker, "revoke", side_effect=unresolved), \
                patch.object(gw, "save_jobs", side_effect=save_once):
            with self.assertRaises(gw.RecoveryRequired):
                gw.process_job(job["id"])
        self.assertEqual(job["state"], "interrupted")
        self.assertEqual(self.cx.intent(job["intent_id"])["state"], "claimed")

    def test_worker_stops_instead_of_dispatching_past_unsettled_receipt(self):
        gw.queue.extend(["first", "second"])
        with patch.object(gw, "prune_history"), patch.object(gw, "enforce_leases"), \
                patch.object(gw, "cleanup_instance_records"), \
                patch.object(gw, "process_job", side_effect=gw.RecoveryRequired("receipt pending")) as process:
            with self.assertRaises(gw.RecoveryRequired):
                gw.worker()
        self.assertEqual(process.call_count, 1)
        self.assertEqual(gw.queue, ["second"])

    def test_reconcile_failure_keeps_verified_receipt_harvestable(self):
        job = self.job()
        self.cx.claim(job["intent_id"])
        job["state"] = "interrupted"
        self.receipt(job)
        with patch.object(self.cx, "harvest", side_effect=OSError("temporary storage failure")):
            with self.assertRaises(gw.RecoveryRequired):
                gw.reconcile()
        self.assertEqual(job["state"], "interrupted")
        self.assertEqual(self.cx.intent(job["intent_id"])["state"], "claimed")
        gw.reconcile()
        self.assertEqual(job["state"], "done")

    def test_interrupted_partial_receipt_does_not_block_retry(self):
        from verify_result import record_submission
        job = self.job()
        job["meta"]["questions"].append({"id": "q2"})
        self.cx.claim(job["intent_id"])
        job["state"] = "interrupted"
        record_submission(gw.RUNS_DIR / ".verified" / (job["id"] + ".json"),
                          "q1", "FLAG{partial}", {"correct": True}, {"q1", "q2"})
        gw.reconcile()
        self.assertEqual(job["state"], "failed")
        self.assertEqual(job["result"]["solved"], ["q1"])
        self.assertEqual(self.cx.solved_challenges(None), [])
        self.assertTrue(self.cx.retry_legal("C1", job["meta"])[0])

    def test_permanent_persistence_failure_does_not_leave_active_intent(self):
        job = self.job()
        with patch.object(gw, "save_jobs", side_effect=OSError("disk full")), \
                patch.object(gw.subprocess, "Popen") as launch:
            with self.assertRaises(OSError):
                gw.process_job(job["id"])
        launch.assert_not_called()
        self.assertEqual(job["state"], "failed")
        self.assertEqual(self.cx.intent(job["intent_id"])["state"], "failed")
        gw.load_jobs()
        gw.reconcile()
        self.assertEqual(gw.jobs[job["id"]]["state"], "failed")
        self.assertEqual(gw.queue, [])

    def test_restored_open_intent_without_receipt_is_settled(self):
        job = self.job()
        job["state"] = "interrupted"
        gw.reconcile()
        self.assertEqual(job["state"], "failed")
        self.assertEqual(self.cx.intent(job["intent_id"])["state"], "failed")
        self.assertIn("finished_at", job)

    def test_restored_open_intent_with_receipt_is_harvested(self):
        job = self.job()
        job["state"] = "interrupted"
        self.receipt(job)
        gw.reconcile()
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["domain_outcome"]["status"], "accepted")
        self.assertEqual(self.cx.intent(job["intent_id"])["state"], "done")

    def _create_pending_core_submission(self, job):
        run_dir = gw.job_run_dir(job)
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "task.json").write_text(json.dumps({
            "challenge": {"id": "C1"}, "questions": [{"id": "q1"}],
        }), encoding="utf-8")
        spec = SessionSpec(
            domain="ctf", workspace=str(run_dir.resolve()), model_config_id="fixture:model",
            model_config_fingerprint="a" * 64, policy_version="ctf-test-policy-v1",
            capabilities=tuple(sorted({capability for tool in TOOL_SPECS.values()
                                       for capability in tool.capabilities})),
            config_version="ctf-test-v1", execution_profile="local",
        )
        metadata = {**spec.to_dict(), "runtime": "core-v1", "schema_version": 3,
                    "challenge_id": "C1", "target_instance": "instance-owned",
                    "tool_names": sorted(TOOL_SPECS)}
        state = RuntimeState(challenge_id="C1", runtime="core", request_attempts=1,
                             budget_accounting_version=1)
        journal = CTFRunJournal.open(
            run_dir / "runtime.sqlite3", state, run_dir / "runtime_state.json", metadata,
            [{"role": "system", "content": "CTF instructions"}], prior_work=False,
        )
        call = ToolCall("call-1", "submit_flag", {"question_id": "q1", "flag": "FLAG{ok}"})
        journal.store.begin_run(journal.session_id, "run-1", [{"role": "user", "content": "submit"}])
        journal.store.commit_model_response(
            journal.session_id, "run-1", "turn-1",
            ModelResponse(text="submit", tool_calls=(call,),
                          history_items=({"role": "assistant", "content": "submit"},)),
        )
        journal.store.start_tool_calls("run-1", [call])
        result = ToolResult(call.id, call.name, "submission outcome unknown", "failed",
                            "read timed out", True)
        journal.store.finish_tool_call("run-1", result)
        journal.store.commit_tool_results(
            journal.session_id, "run-1", [result],
            [{"role": "user", "content": "tool result unknown"}],
        )
        journal.store.finish_run(journal.session_id, "run-1", "completed", {})
        journal.mark_results_applied("run-1", [call.id])
        journal.close()
        (run_dir / "result.json").write_text(json.dumps({
            "schema_version": 3, "stop_reason": "needs_reconciliation", "tool_calls_made": 1,
        }), encoding="utf-8")
        return run_dir

    def test_host_reconciliation_harvests_only_a_trusted_platform_history_match(self):
        job = self.job()
        job["runtime_mode"] = "core"
        job["state"] = "interrupted"
        self.cx.claim(job["intent_id"])
        self._create_pending_core_submission(job)
        record = {
            "id": "submission-1", "challenge_id": "C1", "question_id": "q1",
            "claimed_flag": "FLAG{ok}", "correct": True,
            "submitted_at": "2026-11-11T00:00:00+00:00",
        }

        with patch.multiple(gw, CTFY_TOKEN="platform-secret"), \
                patch.object(gw, "platform_call", return_value={"items": [record]}) as platform:
            status, response = gw._reconcile_interrupted_job(job["id"])

        self.assertEqual(status, 200)
        self.assertEqual(response["state"], "done")
        self.assertEqual(response["domain_outcome"]["status"], "accepted")
        self.assertEqual(job["result"]["answers"], {"q1": "FLAG{ok}"})
        self.assertEqual(platform.call_args.args[0], "GET")
        self.assertEqual(self.cx.intent(job["intent_id"])["state"], "done")

    def test_host_reconciliation_keeps_unmatched_submission_interrupted(self):
        job = self.job()
        job["runtime_mode"] = "core"
        job["state"] = "interrupted"
        self.cx.claim(job["intent_id"])
        self._create_pending_core_submission(job)

        with patch.multiple(gw, CTFY_TOKEN="platform-secret"), \
                patch.object(gw, "platform_call", return_value={"items": []}) as platform:
            status, response = gw._reconcile_interrupted_job(job["id"])

        self.assertEqual(status, 409)
        self.assertEqual(response["state"], "pending")
        self.assertEqual(job["state"], "interrupted")
        self.assertEqual(self.cx.intent(job["intent_id"])["state"], "claimed")
        self.assertEqual(platform.call_args.args[0], "GET")
        self.assertFalse((gw.RUNS_DIR / ".verified" / (job["id"] + ".json")).exists())

    def test_core_submission_without_platform_match_stays_claimed_after_solver_exit(self):
        job = self.job()
        job["runtime_mode"] = "core"
        self._create_pending_core_submission(job)
        proc = Mock()
        proc.wait.return_value = 0

        with patch.dict(gw.os.environ, {"CHAMPION_RUNTIME": "core"}), \
                patch.multiple(gw, CTFY_TOKEN="platform-secret"), \
                patch.object(gw.subprocess, "Popen", return_value=proc), \
                patch.object(gw, "platform_call", return_value={"items": []}):
            gw.process_job(job["id"])

        self.assertEqual(job["state"], "interrupted")
        self.assertEqual(self.cx.intent(job["intent_id"])["state"], "claimed")
        self.assertEqual(job["runtime_reconciliation"]["state"], "pending")

    def test_gateway_restart_does_not_fail_an_unresolved_core_submission(self):
        job = self.job()
        job["runtime_mode"] = "core"
        job["state"] = "interrupted"
        self.cx.claim(job["intent_id"])
        self._create_pending_core_submission(job)

        gw.reconcile()

        self.assertEqual(job["state"], "interrupted")
        self.assertEqual(self.cx.intent(job["intent_id"])["state"], "claimed")

    def test_non_core_jobs_do_not_use_core_journal_reconciliation(self):
        job = self.job()
        job["runtime_mode"] = "legacy"
        run_dir = self._create_pending_core_submission(job)

        self.assertFalse(gw._ctf_runtime_has_pending(run_dir, "legacy"))

    def test_stale_queued_record_with_receipt_never_reexecutes(self):
        job = self.job()
        self.receipt(job)
        gw.load_jobs()
        self.assertEqual(gw.queue, [])
        gw.reconcile()
        self.assertEqual(gw.jobs[job["id"]]["state"], "done")

    def test_committed_harvest_with_stale_running_job_recovers_once(self):
        job = self.job()
        self.cx.claim(job["intent_id"])
        job["state"] = "running"
        gw.save_jobs()
        self.receipt(job)
        self.cx.harvest(job["run_dir"], "C1", job["meta"], job["intent_id"], gw.verified_result(job))
        fact_count = len(self.cx.facts("C1"))
        gw.load_jobs()
        gw.reconcile()
        self.assertEqual(gw.jobs[job["id"]]["state"], "done")
        self.assertEqual(len(self.cx.facts("C1")), fact_count)

    def test_invalid_persisted_identity_rejected_before_replacing_live_jobs(self):
        job = self.job()
        bad = dict(job, id="job-other")
        atomic_json(gw.JOBS_FILE, {job["id"]: bad})
        with self.assertRaises(ValueError):
            gw.load_jobs()
        self.assertIs(gw.jobs[job["id"]], job)
        self.assertEqual(self.cx.intent(job["intent_id"])["state"], "open")

    def test_shutdown_before_launch_defers_recovery_without_spawning(self):
        job = self.job()
        stop = threading.Event()
        project = self.cx.project
        def stopping_project(*args):
            stop.set()
            return project(*args)
        with patch.object(self.cx, "project", side_effect=stopping_project), \
                patch.object(gw.subprocess, "Popen") as launch:
            gw.process_job(job["id"], stop_event=stop)
        launch.assert_not_called()
        self.assertEqual(job["state"], "interrupted")
        self.assertEqual(gw.agent_broker.grants, {})
        gw.reconcile()
        self.assertEqual(self.cx.intent(job["intent_id"])["state"], "failed")

    def test_cancellation_before_registration_cannot_create_capability(self):
        job = self.job()
        project = self.cx.project
        def cancelling_project(*args):
            job["state"] = "cancelled"
            self.cx.cancel(job["intent_id"])
            gw.agent_broker.revoke_job(job["id"])
            return project(*args)
        with patch.object(self.cx, "project", side_effect=cancelling_project), \
                patch.object(gw.agent_broker, "register") as register, \
                patch.object(gw.subprocess, "Popen") as launch:
            gw.process_job(job["id"])
        register.assert_not_called()
        launch.assert_not_called()
        self.assertEqual(job["state"], "cancelled")

    def test_failed_instance_cleanup_keeps_record_for_next_recovery(self):
        path = gw.RUNS_DIR / ".instances" / "job-test.json"
        atomic_json(path, {"instance_id": "instance-owned"})
        with patch.object(gw, "platform_call", side_effect=OSError("temporary network failure")):
            with self.assertRaises(OSError):
                gw.cleanup_instance_records()
        self.assertTrue(path.exists())
        with patch.object(gw, "platform_call", return_value={}) as cleanup:
            gw.cleanup_instance_records()
        cleanup.assert_called_once_with("DELETE", "/api/v1/instances/instance-owned")
        self.assertFalse(path.exists())

    def test_multiple_instance_cleanups_refresh_heartbeat_between_requests(self):
        for index in range(3):
            atomic_json(gw.RUNS_DIR / ".instances" / f"job-{index}.json", {"instance_id": f"instance-{index}"})
        observed = []
        with patch.object(gw.time, "monotonic", side_effect=[100, 160, 220]), \
                patch.object(gw, "platform_call", side_effect=lambda *_: observed.append(gw.worker_heartbeat)):
            gw.cleanup_instance_records()
        self.assertEqual(observed, [100, 160, 220])

    def test_cleanup_uses_exact_stack_label(self):
        listed = subprocess.CompletedProcess([], 0, stdout="abcdef123456\ninvalid-id\n")
        with patch.dict(gw.os.environ, {"CORTEX_STACK_ID": "another_stack"}), \
                patch.object(gw.subprocess, "run", return_value=listed) as run, \
                patch.object(gw, "cleanup_instance_records") as cleanup:
            gw.cleanup_owned_resources()
        self.assertEqual(run.call_args_list[0].args[0],
                         ["docker", "ps", "-aq", "--filter", "label=aovs.stack=another_stack"])
        self.assertEqual(run.call_args_list[1].args[0], ["docker", "rm", "-f", "abcdef123456"])
        self.assertEqual(run.call_count, 2)
        cleanup.assert_called_once()

    def test_invalid_stack_fails_before_cleanup(self):
        with patch.dict(gw.os.environ, {"CORTEX_STACK_ID": ""}), patch.object(gw.subprocess, "run") as run:
            with self.assertRaises(ValueError):
                gw.cleanup_owned_resources()
        run.assert_not_called()

    def test_main_releases_state_lock_on_bind_failure(self):
        with patch.object(gw, "GatewayServer", side_effect=OSError("address in use")):
            with self.assertRaises(OSError):
                gw.main()
        lock = StateLock(self.root / "dispatcher.lock")
        lock.close()

    def test_main_closes_database_and_socket_when_token_startup_fails(self):
        server = Mock()
        server.wait_for_requests.return_value = True
        database = Mock()
        with patch.object(gw, "GatewayServer", return_value=server), \
                patch.object(gw, "Cortex", return_value=database), \
                patch.object(gw, "get_token", side_effect=ValueError("invalid token")):
            with self.assertRaises(ValueError):
                gw.main()
        server.server_close.assert_called_once()
        database.close.assert_called_once()
        lock = StateLock(self.root / "dispatcher.lock")
        lock.close()

    def test_restore_markers_block_startup_before_binding_or_recovery(self):
        for root in (self.root, gw.RUNS_DIR):
            marker = root / ".restore-in-progress"
            marker.write_text("pending")
            with patch.object(gw, "GatewayServer") as server, patch.object(gw, "reconcile") as reconcile:
                with self.assertRaisesRegex(RuntimeError, "incomplete backup restore"):
                    gw.main()
            server.assert_not_called()
            reconcile.assert_not_called()
            lock = StateLock(self.root / "dispatcher.lock")
            lock.close()
            marker.unlink()

    def test_main_does_not_release_ownership_with_live_writers(self):
        server = Mock()
        server.wait_for_requests.return_value = True
        database = Mock()
        thread = Mock()
        thread.is_alive.return_value = True
        lock = Mock()
        with patch.object(gw, "StateLock", return_value=lock), \
                patch.object(gw, "GatewayServer", return_value=server), \
                patch.object(gw, "Cortex", return_value=database), \
                patch.object(gw, "get_token", return_value="t" * 40), \
                patch.object(gw, "PID_FILE", self.root / "gateway.pid"), \
                patch.object(gw, "load_jobs"), patch.object(gw, "reconcile"), \
                patch.object(gw.threading, "Thread", return_value=thread), \
                patch.object(gw.signal, "signal"), patch.object(gw, "save_jobs"), \
                patch.object(gw, "cleanup_owned_resources"), \
                patch.object(gw.os, "_exit", side_effect=SystemExit(1)) as force_exit:
            with self.assertRaises(SystemExit):
                gw.main()
        force_exit.assert_called_once_with(1)
        database.close.assert_not_called()
        lock.close.assert_not_called()

    def test_worker_start_failure_closes_resources_without_joining_unstarted_thread(self):
        server, database, thread, lock = Mock(), Mock(), Mock(), Mock()
        server.wait_for_requests.return_value = True
        thread.start.side_effect = RuntimeError("cannot start thread")
        with patch.object(gw, "StateLock", return_value=lock), \
                patch.object(gw, "GatewayServer", return_value=server), \
                patch.object(gw, "Cortex", return_value=database), \
                patch.object(gw, "get_token", return_value="t" * 40), \
                patch.object(gw, "PID_FILE", self.root / "gateway.pid"), \
                patch.object(gw, "load_jobs"), patch.object(gw, "reconcile"), \
                patch.object(gw.threading, "Thread", return_value=thread), \
                patch.object(gw.signal, "signal"), patch.object(gw, "save_jobs"), \
                patch.object(gw, "cleanup_owned_resources"):
            with self.assertRaisesRegex(RuntimeError, "cannot start thread"):
                gw.main()
        thread.join.assert_not_called()
        database.close.assert_called_once()
        lock.close.assert_called_once()

    def test_main_does_not_release_ownership_with_inflight_http_writer(self):
        server, database, thread, lock = Mock(), Mock(), Mock(), Mock()
        server.wait_for_requests.return_value = False
        thread.is_alive.return_value = False
        with patch.object(gw, "StateLock", return_value=lock), \
                patch.object(gw, "GatewayServer", return_value=server), \
                patch.object(gw, "Cortex", return_value=database), \
                patch.object(gw, "get_token", return_value="t" * 40), \
                patch.object(gw, "PID_FILE", self.root / "gateway.pid"), \
                patch.object(gw, "load_jobs"), patch.object(gw, "reconcile"), \
                patch.object(gw.threading, "Thread", return_value=thread), \
                patch.object(gw.signal, "signal"), patch.object(gw, "save_jobs"), \
                patch.object(gw, "cleanup_owned_resources"), \
                patch.object(gw.os, "_exit", side_effect=SystemExit(1)):
            with self.assertRaises(SystemExit):
                gw.main()
        database.close.assert_not_called()
        lock.close.assert_not_called()

    def test_gateway_waits_for_request_writers(self):
        server = gw.GatewayServer(("127.0.0.1", 0), gw.Handler)
        try:
            server.active_requests = 1
            self.assertFalse(server.wait_for_requests(0))
            server._request_finished()
            self.assertTrue(server.wait_for_requests(0))
        finally:
            server.server_close()

    def test_stalled_worker_is_fatal_even_when_thread_remains_alive(self):
        server = gw.GatewayServer(("127.0.0.1", 0), gw.Handler)
        try:
            server.worker = Mock()
            server.worker.is_alive.return_value = True
            with patch.object(gw, "worker_heartbeat", gw.time.monotonic() - 91):
                with self.assertRaisesRegex(RuntimeError, "worker stalled"):
                    server.service_actions()
            with patch.object(gw, "worker_heartbeat", gw.time.monotonic()):
                server.service_actions()
        finally:
            server.server_close()


if __name__ == "__main__":
    unittest.main()
