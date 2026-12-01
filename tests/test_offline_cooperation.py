"""The multi-agent grade must measure the real dispatch path.

The offline report's "multi_agent" dimension used to be graded on the
partitioned blue replay. That proxy cannot pass: partitioning one snapshot by
source yields the same report, so neither branch of the grade can hold. This
module checks the replacement measures the dispatcher that actually runs
children in parallel.
"""
from __future__ import annotations

import unittest

from tools.offline_acceptance.cooperation import (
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

    def test_the_child_delay_dominates_the_thread_start_cost(self):
        # A delay that is too small measures only the scheduler.
        self.assertGreaterEqual(CHILD_DELAY_SECONDS, 0.01)


if __name__ == "__main__":
    unittest.main()
