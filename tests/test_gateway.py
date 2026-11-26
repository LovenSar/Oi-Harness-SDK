import concurrent.futures
import http.client
import json
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import gateway as gw
from cortex import Cortex
from runtime_support import atomic_json
from agent_broker import AgentBroker, BrokerError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "brain"))
from aovs.champion import champion_request


class GatewayRegressions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cx = Cortex(str(self.root / "graph.db"))
        self.patch = patch.multiple(gw, cx=self.cx, TOKEN="t" * 40, RUNS_DIR=self.root / "runs",
                                    JOBS_FILE=self.root / "jobs.json", LLM_KEY_FILE=self.root / "llm.key",
                                    jobs={}, queue=[], breaker=gw.Breaker(), current_proc=None, current_job_id=None)
        self.patch.start()
        gw.RUNS_DIR.mkdir()
        self.meta = patch.object(gw, "challenge_meta", return_value={"category": "web", "tags": ["jwt"],
                                                                  "questions": [{"id": "flag"}]})
        self.meta.start()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), gw.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.meta.stop()
        self.patch.stop()
        self.cx.close()
        self.tmp.cleanup()

    def request(self, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            data = json.dumps(body) if body is not None else None
            conn.request("POST" if body is not None else "GET", path, data,
                         headers or {"Authorization": "Bearer " + gw.TOKEN, "Content-Type": "application/json"})
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def solve(self, request_id=None):
        payload = {"challenge_id": "C1", "timeout": 333, "tier": 1}
        if request_id is not None:
            payload["request_id"] = request_id
        status, body = self.request("/solve", payload)
        self.assertEqual(status, 200)
        return json.loads(body)["job_id"]

    def test_queue_is_open_and_recovered_after_restart(self):
        jid = self.solve()
        self.assertEqual(self.cx.intent(gw.jobs[jid]["intent_id"])["state"], "open")
        self.assertEqual(gw.jobs[jid]["timeout"], 333)
        gw.load_jobs()
        self.assertEqual(gw.queue, [jid])
        gw.reconcile()
        self.assertEqual(gw.jobs[jid]["state"], "queued")

    def test_concurrent_solves_share_one_active_job(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            ids = list(pool.map(lambda _: self.solve(), range(5)))
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(len(self.cx.intents()), 1)
        self.assertEqual(len(gw.queue), 1)

    def test_request_id_is_idempotent_after_job_completion_and_restart(self):
        jid = self.solve(request_id="client-run-001")
        gw.jobs[jid]["state"] = "done"
        gw.save_jobs()
        gw.load_jobs()
        with patch.object(gw, "challenge_meta", side_effect=AssertionError("must not refetch")):
            status, raw = self.request("/solve", {
                "challenge_id": "C1", "timeout": 333, "tier": 1,
                "request_id": "client-run-001",
            })

        self.assertEqual(status, 200)
        response = json.loads(raw)
        self.assertEqual(response["job_id"], jid)
        self.assertEqual(response["state"], "done")
        self.assertTrue(response["deduplicated"])
        self.assertEqual(len(self.cx.intents()), 1)

    def test_request_status_can_be_queried_by_idempotency_key(self):
        from agent_runtime.contracts import DomainOutcome

        jid = self.solve(request_id="client-run-status")
        status, raw = self.request(
            "/request-status?request_id=client-run-status")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["domain_outcome"]["status"], "not_evaluated")

        accepted = DomainOutcome(
            domain="ctf", task_id=jid, status="accepted", authority="host_receipt",
            evidence_refs=("ctfy-receipt:fixture",),
        ).to_dict()
        gw.jobs[jid].update(state="done", finished_at="2026-11-11T03:00:00",
                            domain_outcome=accepted)
        gw.save_jobs()
        gw.load_jobs()

        status, raw = self.request(
            "/request-status?request_id=client-run-status")

        self.assertEqual(status, 200)
        response = json.loads(raw)
        self.assertEqual(response["request_id"], "client-run-status")
        self.assertEqual(response["job_id"], jid)
        self.assertEqual(response["state"], "done")
        self.assertEqual(response["challenge_id"], "C1")
        self.assertEqual(response["domain_outcome"]["status"], "accepted")
        self.assertNotIn("request_fingerprints", response)
        projection = response["request_status"]
        self.assertEqual(projection["authority"], "gateway")
        self.assertEqual(projection["request_id"], "client-run-status")
        self.assertEqual(projection["owner_id"], jid)
        self.assertEqual(projection["phase"], "done")
        self.assertEqual(projection["run_id"], "")
        self.assertEqual(projection["domain_outcome"]["status"], "accepted")

        status, raw = self.request("/request-status?request_id=missing-request")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(raw)["error"], "no_request")

    def test_request_status_rejects_ambiguous_or_invalid_query(self):
        for path in (
                "/request-status?request_id=bad%20id",
                "/request-status?request_id=one&request_id=two",
                "/request-status?request_id=one&unexpected=value"):
            with self.subTest(path=path):
                status, raw = self.request(path)
                self.assertEqual(status, 400)
                self.assertEqual(json.loads(raw)["error"], "bad_request_id")

    def test_reused_request_id_with_different_inputs_conflicts(self):
        jid = self.solve(request_id="client-run-conflict")
        status, raw = self.request("/solve", {
            "challenge_id": "C1", "timeout": 444, "tier": 1,
            "request_id": "client-run-conflict",
        })

        self.assertEqual(status, 409)
        conflict = json.loads(raw)
        self.assertEqual(conflict["error"], "idempotency_key_conflict")
        self.assertNotIn("request_status", conflict)
        self.assertEqual(len(self.cx.intents()), 1)
        self.assertIn(jid, gw.jobs)
        status, raw = self.request("/request-status?request_id=client-run-conflict")
        self.assertEqual(status, 200)
        stored = json.loads(raw)
        self.assertEqual(stored["job_id"], jid)
        self.assertEqual(stored["state"], "queued")
        self.assertEqual(stored["request_status"]["phase"], "queued")
        self.assertEqual(stored["request_status"]["owner_id"], jid)

    def test_new_request_id_alias_to_active_job_survives_completion(self):
        jid = self.solve(request_id="client-run-first")
        self.assertEqual(self.solve(request_id="client-run-alias"), jid)
        gw.jobs[jid]["state"] = "done"

        status, raw = self.request("/solve", {
            "challenge_id": "C1", "timeout": 333, "tier": 1,
            "request_id": "client-run-alias",
        })

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["job_id"], jid)
        self.assertEqual(len(self.cx.intents()), 1)

    def test_active_job_does_not_acknowledge_different_tier_or_timeout(self):
        jid = self.solve(request_id="client-run-first")

        for payload in (
                {"challenge_id": "C1", "timeout": 333, "tier": 2,
                 "request_id": "client-run-higher-tier"},
                {"challenge_id": "C1", "timeout": 444, "tier": 1}):
            with self.subTest(payload=payload):
                status, raw = self.request("/solve", payload)
                self.assertEqual(status, 409)
                response = json.loads(raw)
                self.assertEqual(response["error"], "active_job_conflict")
                self.assertEqual(response["job_id"], jid)

        status, raw = self.request(
            "/request-status?request_id=client-run-higher-tier")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(raw)["error"], "no_request")
        self.assertEqual(len(self.cx.intents()), 1)
        self.assertEqual(gw.jobs[jid]["tier"], 1)
        self.assertEqual(gw.jobs[jid]["timeout"], 333)

    def test_active_job_alias_is_not_acknowledged_when_persistence_fails(self):
        jid = self.solve(request_id="client-run-first")
        with patch.object(gw, "save_jobs", side_effect=OSError("disk full")):
            status, raw = self.request("/solve", {
                "challenge_id": "C1", "timeout": 333, "tier": 1,
                "request_id": "client-run-alias",
            })

        self.assertEqual(status, 503)
        self.assertEqual(json.loads(raw)["error"], "state_persistence_unavailable")
        self.assertNotIn("client-run-alias", gw.jobs[jid]["request_fingerprints"])
        self.assertEqual(len(self.cx.intents()), 1)

    def test_concurrent_identical_request_ids_create_one_job(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            ids = list(pool.map(lambda _: self.solve("client-run-concurrent"), range(5)))
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(len(self.cx.intents()), 1)

    def test_request_id_replay_with_omitted_timeout_is_stable_across_default_change(self):
        payload = {"challenge_id": "C1", "request_id": "default-timeout-run"}
        status, raw = self.request("/solve", payload)
        self.assertEqual(status, 200)
        jid = json.loads(raw)["job_id"]

        with patch.object(gw, "TIER_TIMEOUTS", {0: 3000, 1: 3000, 2: 3000, 3: 3000}):
            status, raw = self.request("/solve", payload)

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["job_id"], jid)
        self.assertEqual(len(self.cx.intents()), 1)

    def test_reconcile_uses_harvested_success(self):
        jid = self.solve()
        job = gw.jobs[jid]
        self.cx.claim(job["intent_id"])
        job["state"] = "interrupted"
        root = gw.job_run_dir(job)
        atomic_json(gw.RUNS_DIR / ".verified" / (jid + ".json"), {
            "answers": {"flag": "FLAG{ok}"}, "solved": ["flag"],
            "fully_solved": True, "verification_source": "launcher_platform",
            "platform_verification": {"flag": {"correct": True, "status": "correct"}}})
        gw.reconcile()
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["result"]["solved"], ["flag"])

    def test_launch_failure_finishes_intent(self):
        jid = self.solve()
        with patch.object(gw.subprocess, "Popen", side_effect=OSError("no launcher")):
            gw.process_job(jid)
        self.assertEqual(gw.jobs[jid]["state"], "failed")
        self.assertEqual(self.cx.intent(gw.jobs[jid]["intent_id"])["state"], "failed")

    def test_old_result_does_not_contaminate_new_attempt(self):
        atomic_json(gw.RUNS_DIR / "C1" / "result.json", {"answers": {"flag": "old"}, "solved": ["flag"]})
        jid = self.solve()
        self.assertFalse((gw.job_run_dir(gw.jobs[jid]) / "result.json").exists())

    def test_cancelled_queued_job_never_launches(self):
        jid = self.solve()
        self.assertEqual(self.request(f"/jobs/{jid}/cancel", {})[0], 200)
        with patch.object(gw.subprocess, "Popen") as launch:
            gw.process_job(jid)
        launch.assert_not_called()
        self.assertEqual(gw.jobs[jid]["state"], "cancelled")
        self.assertEqual(self.cx.intent(gw.jobs[jid]["intent_id"])["state"], "archived")

    def test_admission_persistence_failure_rolls_back_job_and_intent(self):
        with patch.object(gw, "save_jobs", side_effect=OSError("disk full")):
            status, raw = self.request("/solve", {"challenge_id": "C1", "timeout": 333, "tier": 1})
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(raw)["error"], "state_persistence_unavailable")
        self.assertEqual(gw.jobs, {})
        self.assertEqual(gw.queue, [])
        self.assertEqual(self.cx.intents()[0]["state"], "archived")
        self.solve()

    def test_running_cancellation_revokes_capability_before_process_termination(self):
        jid = self.solve()
        job = gw.jobs[jid]
        job["state"] = "running"
        self.cx.claim(job["intent_id"])
        broker = AgentBroker()
        token = broker.register(job, gw.RUNS_DIR, 3)
        def terminated(_):
            with self.assertRaises(BrokerError):
                broker.handle(token, "llm", {}, None, None)
        with patch.multiple(gw, agent_broker=broker, current_job_id=jid), \
                patch.object(gw, "terminate_process", side_effect=terminated) as terminate:
            self.assertEqual(self.request(f"/jobs/{jid}/cancel", {})[0], 200)
        terminate.assert_called_once()

    def test_curate_through_real_brain_client(self):
        data = champion_request(self.url, gw.TOKEN, "POST", "/knowledge", {
            "techniques": [{"pattern": "jwt", "worked": "test"}],
            "failed": [{"challenge": "C1", "approaches": "prior"}],
            "credentials": [{"challenge": "C1", "value": "challenge-password"}]})
        self.assertEqual(data["merged"], 3)
        seed = self.cx.project("C1", {"tags": ["jwt"]})
        self.assertEqual(seed["failed"][0]["approaches"], ["prior"])
        self.assertEqual(seed["credentials"][0]["value"], "challenge-password")

    def test_input_validation(self):
        for body in [{"challenge_id": ".."}, {"challenge_id": "C1", "tier": "wrong"},
                     {"challenge_id": "C1", "timeout": True}, {"challenge_id": "C1\n"},
                     {"challenge_id": "C1", "request_id": "has space"},
                     {"challenge_id": "C1", "request_id": []}]:
            self.assertEqual(self.request("/solve", body)[0], 400)
        self.assertEqual(self.request("/knowledge", {"techniques": "wrong"})[0], 400)
        self.assertEqual(self.request("/knowledge", {"credentials": [{"value": "no scope"}]})[0], 400)

    def test_missing_or_invalid_question_manifest_never_admits_job(self):
        for questions in (None, [], {}, ["flag"], [{"id": ".."}], [{"id": []}],
                          [{"id": "flag"}, {"id": "flag"}]):
            with self.subTest(questions=questions), \
                    patch.object(gw, "challenge_meta", return_value={"questions": questions}):
                status, raw = self.request("/solve", {"challenge_id": "C1", "timeout": 333, "tier": 1})
            self.assertEqual(status, 502)
            self.assertEqual(json.loads(raw)["error"], "invalid_challenge_questions")
        self.assertEqual(gw.jobs, {})
        self.assertEqual(self.cx.intents(), [])

    def test_idempotency_key_header_matches_body_contract(self):
        headers = {"Authorization": "Bearer " + gw.TOKEN,
                   "Content-Type": "application/json", "Idempotency-Key": "header-run-1"}
        status, raw = self.request("/solve", {
            "challenge_id": "C1", "timeout": 333, "tier": 1,
        }, headers=headers)
        self.assertEqual(status, 200)
        jid = json.loads(raw)["job_id"]
        self.assertEqual(gw.jobs[jid]["request_fingerprints"]["header-run-1"],
                         gw._solve_request_fingerprint(
                             "C1", {"challenge_id": "C1", "tier": 1, "timeout": 333}))

    def test_conflicting_body_and_header_idempotency_keys_are_rejected(self):
        headers = {"Authorization": "Bearer " + gw.TOKEN,
                   "Content-Type": "application/json", "Idempotency-Key": "header-key"}
        status, raw = self.request("/solve", {
            "challenge_id": "C1", "request_id": "body-key",
        }, headers=headers)

        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw)["error"], "conflicting_idempotency_keys")
        self.assertEqual(gw.jobs, {})

    def test_pending_receipt_recovery_prevents_duplicate_attempt(self):
        jid = self.solve()
        gw.jobs[jid]["state"] = "interrupted"
        self.assertEqual(self.solve(), jid)
        self.assertEqual(len(self.cx.intents()), 1)

    def test_health_without_docker_is_structured(self):
        with patch.object(gw.subprocess, "run", side_effect=FileNotFoundError):
            status, raw = self.request("/health")
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(raw)["image"])

    def test_metrics_is_prometheus_text(self):
        status, raw = self.request("/metrics")
        self.assertEqual(status, 200)
        self.assertTrue(raw.startswith(b"cortex_"))
        self.assertEqual(self.request("/metrics", headers={"Authorization": "bad"})[0], 401)

    def test_corrupt_jobs_fail_without_erasing_file(self):
        gw.JOBS_FILE.write_text("{corrupt", encoding="utf-8")
        with self.assertRaises(ValueError):
            gw.load_jobs()
        self.assertEqual(gw.JOBS_FILE.read_text(), "{corrupt")

    def test_duplicate_persisted_request_identities_fail_closed(self):
        jid = self.solve("persisted-key")
        first = gw.jobs[jid]
        other_intent = self.cx.open_intent("C2", 0, 50, "initial")
        duplicate = dict(first, id="job-duplicate", challenge_id="C2",
                         intent_id=other_intent,
                         run_dir=str(gw.RUNS_DIR / "C2" / "job-duplicate"))
        atomic_json(gw.JOBS_FILE, {jid: first, duplicate["id"]: duplicate})

        with self.assertRaisesRegex(ValueError, "request idempotency"):
            gw.load_jobs()

    def test_blackboard_digest_accepts_agent_trials(self):
        atomic_json(self.root / "blackboard.json", {"trials": {"jwt": {"n": 1, "reward": 1}}})
        self.assertEqual(gw._digest_blackboard(self.root)["trials"][0]["technique"], "jwt")

    def test_persistence_is_serialized_under_concurrent_writers(self):
        self.solve()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _: gw.save_jobs(), range(24)))
        self.assertEqual(len(json.loads(gw.JOBS_FILE.read_text(encoding="utf-8"))), 1)

    def test_breaker_handles_long_failure_streak(self):
        gw.breaker.failures = 20000
        gw.breaker.state = "open"
        self.assertIsInstance(gw.breaker.retry_in_s(), float)
