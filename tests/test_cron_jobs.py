"""Round-trip for durable cron jobs."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_runtime.scheduling.jobs import CronJob, load_jobs, save_jobs


class CronJobTests(unittest.TestCase):
    def test_durable_roundtrip_skips_session_jobs(self):
        durable = CronJob(
            job_id="nightly", kind="recurring", schedule="interval",
            interval_seconds=60, delay_seconds=None, durable=True,
            payload={"task": "scan"}, expire_at=1_800_000_000.0,
            next_run_at=1_700_000_000.0)
        session = CronJob(
            job_id="once", kind="one-shot", schedule="delay",
            delay_seconds=5, durable=False, payload={"task": "temp"},
            next_run_at=10)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "jobs.json"
            save_jobs(path, [durable, session])
            loaded = load_jobs(path)
            text = path.read_text(encoding="utf-8")
        self.assertEqual([job.to_dict() for job in loaded], [durable.to_dict()])
        self.assertNotIn("once", text)


if __name__ == "__main__":
    unittest.main()
