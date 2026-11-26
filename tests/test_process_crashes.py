"""Kill actual isolated processes at durable boundaries and recover twice."""
import unittest
from deployment.crash_probe import run_scenario


class ProcessCrashTests(unittest.TestCase):
    def test_atomic_update_before_replace_keeps_old_generation(self):
        self.assertEqual(run_scenario('atomic_before_replace')['evidence']['generation'],'old')

    def test_atomic_update_after_replace_keeps_complete_new_generation(self):
        self.assertEqual(run_scenario('atomic_after_replace')['evidence']['generation'],'new')

    def test_reserved_quota_survives_forced_process_exit(self):
        self.assertTrue(run_scenario('budget_reserved')['evidence']['retry_blocked'])

    def test_accepted_receipt_survives_crash_before_harvest(self):
        self.assertEqual(run_scenario('receipt_before_harvest')['evidence']['platform_facts'],1)

    def test_committed_harvest_is_not_duplicated_after_crash(self):
        self.assertEqual(run_scenario('harvest_before_job_save')['evidence']['platform_facts'],1)

    def test_killed_owner_releases_cross_process_lock(self):
        self.assertTrue(run_scenario('state_lock')['evidence']['new_owner_acquired'])

    def test_config_and_key_recover_together_after_partial_commit(self):
        evidence=run_scenario('config_after_secret_commit')['evidence']
        self.assertEqual(evidence,{'connection_generation':'new','credential_generation':'new','pending_transaction':False})

    def test_interrupted_backup_preserves_old_archive_and_reclaims_scratch(self):
        self.assertEqual(run_scenario('backup_after_snapshot')['evidence'],
                         {'previous_archive_preserved':True,'startup_scratch_reclaimed':True})


if __name__=='__main__':unittest.main()
