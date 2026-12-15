"""The multi-agent grade must measure the real dispatch path.

The offline report's "multi_agent" dimension used to be graded on the
partitioned blue replay. That proxy cannot pass: partitioning one snapshot by
source yields the same report, so neither branch of the grade can hold. This
module checks the replacement measures the dispatcher that actually runs
children in parallel.
"""
from __future__ import annotations

import time
import unittest
from unittest import mock

from harness.tools.offline_acceptance import cooperation
from harness.tools.offline_acceptance.cooperation import (
    CHILD_COUNT,
    CHILD_DELAY_SECONDS,
    cooperation_report,
)


class CooperationMeasurementTests(unittest.TestCase):
    def test_parallel_dispatch_beats_serial_dispatch(self):
        report = cooperation_report()

        self.assertEqual(report["children"], CHILD_COUNT)
        self.assertGreater(report["parallel"]["p50_ms"], 0)
        self.assertGreater(report["serial"]["p50_ms"],
                           report["parallel"]["p50_ms"])
        self.assertGreater(report["speedup"], 1.0)
        self.assertEqual(report["passed"], 1)

    def test_the_measurement_is_deterministic_enough_to_repeat(self):
        first = cooperation_report(samples=3)
        second = cooperation_report(samples=3)

        # The children each wait a fixed delay, so the ratio stays near the
        # child count rather than drifting between runs.
        self.assertGreater(first["speedup"], 1.5)
        self.assertGreater(second["speedup"], 1.5)

    def test_a_fast_parallel_failure_cannot_pass_on_speedup_alone(self):
        """The grade also requires every child receipt to complete.

        A broken parallel path that returns failed receipts immediately could
        otherwise look faster than the serial path and receive grade 1.
        """
        def serial_succeeds():
            time.sleep(0.01)
            return True

        with (mock.patch.object(cooperation, "_run_serial", serial_succeeds),
              mock.patch.object(cooperation, "_run_parallel", return_value=False)):
            report = cooperation_report(samples=3)

        self.assertGreater(report["speedup"], 1.0)
        self.assertEqual(report["serial"]["all_completed"], 1)
        self.assertEqual(report["parallel"]["all_completed"], 0)
        self.assertEqual(report["passed"], 0)

    def test_nearest_rank_p95_selects_the_nineteenth_of_twenty_samples(self):
        timestamps = []
        start = 0.0
        for duration_ms in range(1, 21):
            timestamps.extend((start, start + duration_ms / 1000))
            start += 1.0
        ticks = iter(timestamps)
        fake_time = mock.Mock()
        fake_time.perf_counter = lambda: next(ticks)

        with mock.patch.object(cooperation, "time", fake_time):
            report = cooperation._measure(lambda: True, samples=20)

        self.assertAlmostEqual(report["p95_ms"], 19.0)

    def test_the_child_delay_dominates_the_thread_start_cost(self):
        # A delay that is too small measures only the scheduler.
        self.assertGreaterEqual(CHILD_DELAY_SECONDS, 0.01)


if __name__ == "__main__":
    unittest.main()
