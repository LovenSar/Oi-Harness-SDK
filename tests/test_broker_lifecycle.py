import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_broker import AgentBroker, BrokerError
from runtime_support import atomic_json, read_artifact
from verify_result import record_submission, required_questions


class BrokerLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.broker = AgentBroker()
        self.job = {"id": "job-one", "timeout": 300, "meta": {"questions": [{"id": "q1"}]}}
        self.token = self.broker.register(self.job, self.root, 2)
        atomic_json(self.root / ".instances" / "job-one.json", {"instance_id": "instance-one"})

    def test_registration_requires_a_nonempty_valid_question_list(self):
        bad_meta = [None, [], {}, {"questions": None}, {"questions": []},
                    {"questions": "q1"}, {"questions": {"id": "q1"}},
                    {"questions": [None]}, {"questions": [{}]}]
        bad_meta.extend({"questions": [{"id": qid}]} for qid in
                        (None, False, 1, [], {}, "", "..", "q/1", "q1.", "q" * 121))
        bad_meta.extend([{"questions": [{"id": "q1"}, {"id": "q1"}]},
                         {"questions": [{"id": "q1"}, {"id": "bad/id"}]}])
        before = dict(self.broker.grants)
        for meta in bad_meta:
            with self.subTest(meta=meta):
                with self.assertRaisesRegex(ValueError, "questions are missing or invalid"):
                    required_questions(meta)
                with self.assertRaises(BrokerError) as failure:
                    self.broker.register({**self.job, "meta": meta}, self.root, 2)
                self.assertEqual(failure.exception.status, 502)
                self.assertEqual(self.broker.grants, before)
        missing_meta = {key: value for key, value in self.job.items() if key != "meta"}
        with self.assertRaises(BrokerError) as failure:
            self.broker.register(missing_meta, self.root, 2)
        self.assertEqual(failure.exception.status, 502)
        self.assertEqual(self.broker.grants, before)

    def test_question_scope_preserves_string_ids_and_is_a_snapshot(self):
        meta = {"questions": [{"id": "Q-1", "prompt": "first"}, {"id": "q.2_3"}]}
        token = self.broker.register({**self.job, "meta": meta}, self.root, 2)
        self.assertEqual(required_questions(meta), {"Q-1", "q.2_3"})
        meta["questions"][0]["id"] = "changed"
        self.assertEqual(self.broker.grants[token]["questions"], {"Q-1", "q.2_3"})

    def test_malformed_roles_are_rejected_before_consuming_quota(self):
        with patch.object(self.broker, "reserve_daily_call") as reserve, \
                patch("agent_broker.request_json") as model:
            for role in ([], {}, None, True, 7):
                with self.subTest(role=role), self.assertRaises(BrokerError) as failure:
                    self.broker.handle(self.token, "llm", {"messages": [{"role": role, "content": "x"}]},
                                       Mock(), Mock())
                self.assertEqual(failure.exception.status, 400)
        reserve.assert_not_called()
        model.assert_not_called()
        self.assertEqual(self.broker.grants[self.token]["calls"], 0)

    def test_repeated_revoke_still_joins_a_revoked_request(self):
        grant = self.broker.grants[self.token]
        grant["lock"].acquire()
        self.broker.revoke(self.token)
        self.assertNotIn(self.token, self.broker.grants)
        finished = threading.Event()
        waiter = threading.Thread(target=lambda: (self.broker.revoke(self.token, wait=True), finished.set()))
        waiter.start()
        try:
            self.assertFalse(finished.wait(.03))
            with self.assertRaises(BrokerError):
                self.broker.handle(self.token, "submit", {"question_id": "q1", "answer": "guess"}, Mock(), Mock())
        finally:
            grant["lock"].release()
            waiter.join(timeout=2)
        self.assertTrue(finished.is_set())
        self.assertFalse(self.broker.draining)

    def test_timed_out_revoke_remains_joinable(self):
        grant = self.broker.grants[self.token]
        lock = Mock()
        lock.acquire.side_effect = [False, True]
        grant["lock"] = lock
        with self.assertRaisesRegex(BrokerError, "unresolved"):
            self.broker.revoke(self.token, wait=True)
        self.assertIs(self.broker.draining[self.token], grant)
        self.broker.revoke(self.token, wait=True)
        self.assertEqual(lock.acquire.call_count, 2)
        lock.release.assert_called_once()
        self.assertFalse(self.broker.draining)

    def test_job_revoke_waits_for_receipt_and_preserves_other_jobs(self):
        other = self.broker.register({**self.job, "id": "job-two"}, self.root, 2)
        started, release, finished = threading.Event(), threading.Event(), threading.Event()
        errors = []

        def platform(*_):
            started.set()
            if not release.wait(2):
                raise TimeoutError("test submission was not released")
            return {"correct": True}

        def submit():
            try:
                self.broker.handle(self.token, "submit", {"question_id": "q1", "answer": "accepted"}, platform, Mock())
            except Exception as exc:
                errors.append(exc)

        request = threading.Thread(target=submit)
        request.start()
        waiter = None
        try:
            self.assertTrue(started.wait(1))
            self.broker.revoke_job("job-one")
            self.assertNotIn(self.token, self.broker.grants)
            self.assertIn(other, self.broker.grants)
            waiter = threading.Thread(target=lambda: (self.broker.revoke(self.token, wait=True), finished.set()))
            waiter.start()
            self.assertFalse(finished.wait(.03))
        finally:
            release.set()
            request.join(timeout=2)
            if waiter is not None:
                waiter.join(timeout=2)
        self.assertFalse(errors)
        self.assertTrue(finished.is_set())
        self.assertEqual(read_artifact(self.root / ".verified" / "job-one.json")["answers"], {"q1": "accepted"})
        self.assertFalse(self.broker.draining)

    def test_revoked_request_cleans_up_without_a_waiter(self):
        def platform(*_):
            self.broker.revoke_job("job-one")
            self.assertIn(self.token, self.broker.draining)
            return {"correct": True}

        self.broker.handle(self.token, "submit", {"question_id": "q1", "answer": "accepted"}, platform, Mock())
        self.assertFalse(self.broker.grants)
        self.assertFalse(self.broker.draining)


class ImmutableReceiptTests(unittest.TestCase):
    def test_unknown_question_scope_preserves_partial_without_completion(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "receipt.json"
            result = record_submission(path, "q1", "accepted", {"correct": True}, set())
            self.assertEqual(result["answers"], {"q1": "accepted"})
            self.assertEqual(result["solved"], ["q1"])
            self.assertTrue(result["platform_verification"]["q1"]["correct"])
            self.assertFalse(result["fully_solved"])

    def test_retries_preserve_accepted_answer_and_receipt(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "receipt.json"
            for retry in ({"correct": False}, {"status": "already_solved"}, {"correct": True}):
                with self.subTest(retry=retry):
                    path.unlink(missing_ok=True)
                    original = record_submission(path, "q1", "accepted", {"correct": True, "status": "correct"}, {"q1", "q2"})
                    result = record_submission(path, "q1", "different", retry, {"q1", "q2"})
                    self.assertEqual(result["answers"], original["answers"])
                    self.assertEqual(result["platform_verification"], original["platform_verification"])
                    self.assertEqual(result["solved"], ["q1"])
                    self.assertFalse(result["fully_solved"])

    def test_unsuccessful_answer_can_be_replaced_by_accepted_answer(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "receipt.json"
            record_submission(path, "q1", "wrong", {"correct": False}, {"q1"})
            result = record_submission(path, "q1", "accepted", {"correct": True}, {"q1"})
            self.assertEqual(result["answers"], {"q1": "accepted"})
            self.assertTrue(result["platform_verification"]["q1"]["correct"])
            self.assertTrue(result["fully_solved"])


if __name__ == "__main__":
    unittest.main()
