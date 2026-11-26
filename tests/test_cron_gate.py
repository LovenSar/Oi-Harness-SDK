"""Missed-job scan and the default-off remote trigger gate."""
from __future__ import annotations

import unittest
from pathlib import Path

from agent_runtime.policy._core import CapabilityPolicy
from agent_runtime.scheduling.gate import is_due, remote_trigger_allowed, scan_missed
from agent_runtime.scheduling.jobs import CronJob


class CronGateTests(unittest.TestCase):
    def test_expired_jobs_do_not_run_and_missed_jobs_are_recorded(self):
        expired = CronJob(
            "old", "one-shot", durable=True, expire_at=50, next_run_at=10)
        late = CronJob(
            "late", "recurring", durable=True, next_run_at=10, expire_at=200)
        session = CronJob(
            "temp", "one-shot", durable=False, next_run_at=10)
        self.assertFalse(is_due(expired, 60))
        self.assertTrue(is_due(late, 60))
        missed = scan_missed([expired, late, session], 60)
        self.assertEqual(missed, [{"job_id": "late", "status": "missed", "next_run_at": 10}])

    def test_remote_trigger_is_off_without_the_capability(self):
        granted = CapabilityPolicy({"cron.remote"})
        denied = CapabilityPolicy({"shell.exec"})
        self.assertFalse(remote_trigger_allowed(enabled=False, policy=granted))
        self.assertFalse(remote_trigger_allowed(enabled=True, policy=denied))
        self.assertTrue(remote_trigger_allowed(enabled=True, policy=granted))
        gateway = Path("gateway.py").read_text(encoding="utf-8")
        self.assertNotIn("scheduling", gateway)
        loop = Path("oi_core/engine/loop.py").read_text(encoding="utf-8")
        self.assertNotIn("scheduling", loop)


if __name__ == "__main__":
    unittest.main()
