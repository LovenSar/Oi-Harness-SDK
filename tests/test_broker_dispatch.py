"""Capabilities must still authorize dispatch after slow local preparation."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import agent_broker as ab
from runtime_support import atomic_json, read_artifact


class BrokerDispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ledger = self.root / "ledger.json"
        self.broker = ab.AgentBroker(self.ledger)
        self.token = self.broker.register(
            {"id": "job-one", "timeout": 300, "meta": {"questions": [{"id": "q1"}]}},
            self.root, 2)
        self.grant = self.broker.grants[self.token]
        self.grant["deadline"] = 10.0
        self.clock = 9.0
        self.clock_patch = patch.object(ab.time, "monotonic", side_effect=lambda: self.clock)
        self.clock_patch.start()
        atomic_json(self.root / ".instances" / "job-one.json", {"instance_id": "instance-one"})
        self.payload = {"messages": [{"role": "user", "content": "fixture"}]}

    def tearDown(self):
        self.clock_patch.stop()
        self.tmp.cleanup()

    def expire(self):
        self.clock = 11.0

    def revoke(self):
        self.broker.revoke_job("job-one")

    def assert_rejected_model(self, transition, preparation):
        def key():
            if preparation == "key":
                transition()
            return "test-key"
        write = ab.atomic_json
        def reserve_write(*args):
            write(*args)
            if preparation == "ledger":
                transition()
        with patch.object(ab, "atomic_json", side_effect=reserve_write), \
                patch.object(ab, "request_json") as request:
            with self.assertRaises(ab.BrokerError) as rejected:
                self.broker.handle(self.token, "llm", self.payload, Mock(), key)
        self.assertEqual(rejected.exception.status, 403)
        request.assert_not_called()
        # A reservation may already be durable. Do not refund uncertain usage
        # merely because a later preparation/dispatch check rejected the request.
        self.assertEqual(read_artifact(self.ledger)["calls"], 1)
        self.assertEqual(self.grant["calls"], 1)

    def test_expiry_during_key_read_prevents_model_request(self):
        self.assert_rejected_model(self.expire, "key")

    def test_revocation_during_key_read_prevents_model_request(self):
        self.assert_rejected_model(self.revoke, "key")

    def test_expiry_during_quota_persistence_prevents_model_request(self):
        self.assert_rejected_model(self.expire, "ledger")

    def test_revocation_during_quota_persistence_prevents_model_request(self):
        self.assert_rejected_model(self.revoke, "ledger")

    def assert_rejected_submission(self, transition):
        read = ab.read_artifact
        def slow_read(*args):
            result = read(*args)
            transition()
            return result
        platform = Mock(return_value={"correct": True})
        with patch.object(ab, "read_artifact", side_effect=slow_read):
            with self.assertRaises(ab.BrokerError) as rejected:
                self.broker.handle(self.token, "submit", {"question_id": "q1", "answer": "accepted"},
                                   platform, lambda: "")
        self.assertEqual(rejected.exception.status, 403)
        platform.assert_not_called()
        self.assertEqual(self.grant["submits"], 0)
        self.assertFalse((self.root / ".verified" / "job-one.json").exists())

    def test_expiry_during_instance_read_prevents_submission(self):
        self.assert_rejected_submission(self.expire)

    def test_revocation_during_instance_read_prevents_submission(self):
        self.assert_rejected_submission(self.revoke)

    def test_fractional_remaining_time_is_not_extended_to_one_second(self):
        self.clock = 9.75
        result = {"choices": [{"message": {"content": "fixture"}}]}
        with patch.object(ab, "request_json", return_value=result) as request:
            self.broker.handle(self.token, "llm", self.payload, Mock(), lambda: "test-key")
        self.assertEqual(request.call_args.kwargs["timeout"], .25)

    def test_submitted_answer_receipt_survives_expiry_and_revocation_while_inflight(self):
        def platform(*args):
            self.expire()
            self.revoke()
            return {"correct": True, "status": "correct"}
        result = self.broker.handle(self.token, "submit", {"question_id": "q1", "answer": "accepted"},
                                    platform, lambda: "")
        self.assertTrue(result["correct"])
        receipt = read_artifact(self.root / ".verified" / "job-one.json")
        self.assertEqual(receipt["answers"], {"q1": "accepted"})
        self.assertTrue(receipt["fully_solved"])
        self.assertEqual(self.grant["submits"], 1)
        self.assertEqual(self.broker.grants, {})
        self.assertEqual(self.broker.draining, {})


if __name__ == "__main__":
    unittest.main()
