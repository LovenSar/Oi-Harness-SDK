import tempfile
import unittest
from pathlib import Path

from adapters.ctf.platform_receipts import record_submission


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
