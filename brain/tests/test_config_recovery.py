"""A failed configuration write must not mix credentials and connection settings."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aovs.config import Config, DEFAULT_PROFILE
from aovs.util import AppError, atomic_json


class ConfigRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.c=Config(self.root)
        self.profile={**DEFAULT_PROFILE,'id':'real','protocol':'chat','provider':'custom',
                      'base_url':'https://old.example/v1','api_key_env':''}
        self.c.save_profile(self.profile,'old-test-secret',True)

    def reopen(self):
        return Config(self.root)

    def assert_blocked(self):
        for read in [lambda:self.c.profile('real'),lambda:self.c.key(self.profile),self.c.public,
                     self.c.search_settings,self.c.ctfy_settings]:
            with self.subTest(read=read),self.assertRaises(AppError) as caught:read()
            self.assertEqual(caught.exception.code,'configuration_unavailable')

    def test_invalid_key_changes_neither_live_nor_disk_configuration(self):
        old=copy.deepcopy(self.c.data)
        for key in ['bad\nkey','bad\rkey',123,'x'*8193]:
            with self.subTest(key_type=type(key)),self.assertRaises(AppError):
                self.c.save_profile({**self.profile,'id':'rejected'},key,True)
            self.assertEqual(self.c.data,old)
            self.assertEqual(self.reopen().data,old)
            self.assertFalse(self.c.transaction_path.exists())

    def test_invalid_search_key_cannot_change_provider(self):
        old=self.c.search_settings()
        with self.assertRaises(AppError):self.c.save_search('tavily','TEST_SEARCH','bad\nkey',True)
        self.assertEqual(self.c.search_settings(),old)
        self.assertEqual(self.reopen().search_settings(),old)

    def test_failure_before_journal_leaves_original_pair_and_blocks_live_calls(self):
        with patch('aovs.config.atomic_json',side_effect=OSError('full disk')):
            with self.assertRaises(AppError):self.c.save_profile({**self.profile,'base_url':'https://new.example/v1'},'new-test-secret',True)
        self.assert_blocked()
        recovered=self.reopen()
        self.assertEqual(recovered.profile('real')['base_url'],self.profile['base_url'])
        self.assertEqual(recovered.key(recovered.profile('real')),'old-test-secret')

    def fail_write(self,path):
        def write(target,value):
            if target==path:raise OSError('full disk')
            atomic_json(target,value)
        return patch('aovs.config.atomic_json',side_effect=write)

    def test_failure_after_secret_commit_rolls_both_files_forward_on_restart(self):
        updated={**self.profile,'base_url':'https://new.example/v1'}
        with self.fail_write(self.c.path),self.assertRaises(AppError):
            self.c.save_profile(updated,'new-test-secret',True)
        self.assert_blocked()
        self.assertNotIn('new-test-secret',self.c.redact('old-test-secret new-test-secret'))
        self.assertTrue(self.c.transaction_path.exists())
        recovered=self.reopen()
        self.assertEqual(recovered.profile('real')['base_url'],updated['base_url'])
        self.assertEqual(recovered.key(recovered.profile('real')),'new-test-secret')
        self.assertFalse(recovered.transaction_path.exists())
        self.assertEqual(self.reopen().data,recovered.data)

    def test_failure_before_secret_commit_is_recovered_from_journal(self):
        with self.fail_write(self.c.secret_path),self.assertRaises(AppError):
            self.c.save_profile(self.profile,'new-test-secret',True)
        self.assert_blocked()
        recovered=self.reopen()
        self.assertEqual(recovered.key(recovered.profile('real')),'new-test-secret')

    def test_session_only_key_never_appears_in_journal_or_recovered_files(self):
        with self.fail_write(self.c.path),self.assertRaises(AppError):
            self.c.save_profile(self.profile,'session-only-test-secret',False)
        for path in [self.c.path,self.c.secret_path,self.c.transaction_path]:
            self.assertNotIn('session-only-test-secret',path.read_text('utf-8'))
        recovered=self.reopen()
        self.assertEqual(recovered.key(recovered.profile('real')),'')
        self.assertNotIn('real',recovered.persisted)

    def test_forgetting_key_with_write_failure_remains_pending_until_recovery(self):
        with self.fail_write(self.c.path),self.assertRaises(AppError):self.c.forget_key('real')
        self.assert_blocked()
        recovered=self.reopen()
        self.assertEqual(recovered.key(recovered.profile('real')),'')

    def test_search_configuration_and_persisted_key_recover_together(self):
        with self.fail_write(self.c.path),self.assertRaises(AppError):
            self.c.save_search('tavily','TEST_SEARCH_RECOVERY','search-secret',True)
        self.assert_blocked()
        recovered=self.reopen()
        self.assertEqual(recovered.search_settings(),({'provider':'tavily','api_key_env':'TEST_SEARCH_RECOVERY'},'search-secret'))

    def test_committed_files_with_leftover_journal_replay_idempotently(self):
        updated={**self.profile,'base_url':'https://new.example/v1'}
        original=Path.unlink
        def fail_journal(path,*args,**kwargs):
            if path==self.c.transaction_path:raise OSError('journal cleanup failure')
            return original(path,*args,**kwargs)
        with patch.object(Path,'unlink',fail_journal),self.assertRaises(AppError):
            self.c.save_profile(updated,'new-test-secret',True)
        self.assert_blocked()
        recovered=self.reopen()
        self.assertEqual(recovered.profile('real')['base_url'],updated['base_url'])
        self.assertEqual(recovered.key(recovered.profile('real')),'new-test-secret')

    def test_recovery_failure_keeps_journal_and_refuses_startup(self):
        with self.fail_write(self.c.path),self.assertRaises(AppError):self.c.forget_key('real')
        with self.fail_write(self.c.secret_path),self.assertRaises(AppError):self.reopen()
        self.assertTrue(self.c.transaction_path.exists())

    def test_malformed_journal_cannot_overwrite_valid_configuration(self):
        old=self.c.path.read_bytes()
        self.c.transaction_path.write_text(json.dumps({'schema':1,'config':[],'secrets':{}}),'utf-8')
        with self.assertRaises(AppError):self.reopen()
        self.assertEqual(self.c.path.read_bytes(),old)
        self.assertTrue(self.c.transaction_path.exists())

    def test_old_endpoint_snapshot_cannot_receive_new_endpoints_key(self):
        cached=self.c.profile('real')
        self.c.save_profile({**self.profile,'base_url':'https://new.example/v1'},'new-test-secret',True)
        with self.assertRaises(AppError) as caught:self.c.key(cached)
        self.assertEqual(caught.exception.code,'configuration_changed')
        self.assertEqual(self.c.key(self.c.profile('real')),'new-test-secret')


if __name__=='__main__':unittest.main()
