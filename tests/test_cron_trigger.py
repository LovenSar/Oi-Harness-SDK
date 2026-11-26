"""Lock dedupe and jitter bounds for the cron skeleton."""
from __future__ import annotations

import tempfile
import unittest

from agent_runtime.scheduling.trigger import claim_job, jitter_delay


class CronTriggerTests(unittest.TestCase):
    def test_only_one_instance_claims_the_job(self):
        with tempfile.TemporaryDirectory() as temporary:
            first, won = claim_job(temporary, "nightly")
            second, lost = claim_job(temporary, "nightly")
            try:
                self.assertTrue(won)
                self.assertFalse(lost)
            finally:
                first.release("cron:nightly")
                second.close()
                first.close()

    def test_jitter_stays_inside_the_ratio(self):
        low = jitter_delay(100, 0.1, lambda: 0.0)
        high = jitter_delay(100, 0.1, lambda: 1.0)
        mid = jitter_delay(100, 0.1, lambda: 0.5)
        self.assertEqual(low, 90)
        self.assertEqual(high, 110)
        self.assertEqual(mid, 100)
        self.assertGreaterEqual(low, 90)
        self.assertLessEqual(high, 110)


if __name__ == "__main__":
    unittest.main()
