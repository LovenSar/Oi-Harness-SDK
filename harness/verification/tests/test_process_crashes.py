"""Kill actual isolated processes at durable boundaries and recover twice."""
import unittest
from harness.tools.deployment.crash_probe import run_scenario


class ProcessCrashTests(unittest.TestCase):
    def test_atomic_update_before_replace_keeps_old_generation(self):
        self.assertEqual(run_scenario('atomic_before_replace')['evidence']['generation'],'old')

    def test_atomic_update_after_replace_keeps_complete_new_generation(self):
        self.assertEqual(run_scenario('atomic_after_replace')['evidence']['generation'],'new')

    def test_killed_owner_releases_cross_process_lock(self):
        self.assertTrue(run_scenario('state_lock')['evidence']['new_owner_acquired'])

if __name__=='__main__':unittest.main()
