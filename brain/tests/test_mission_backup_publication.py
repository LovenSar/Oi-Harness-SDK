"""Automatic retention only follows durable publication of a final archive."""
from unittest.mock import patch

from test_unattended import Base


class MissionBackupPublicationTests(Base):
    def setUp(self):
        super().setUp()
        self.folder = self.root / 'auto_backups'
        self.folder.mkdir()
        self.old = self.folder / 'aovs-auto-20000101T000000.zip'
        self.old.write_bytes(b'previous recovery point')
        self.m.settings['backup_keep'] = 1

    def test_backup_receives_final_target_before_retention(self):
        def backup(target):
            self.assertEqual(target.parent, self.folder)
            self.assertTrue(target.name.startswith('aovs-auto-'))
            self.assertEqual(target.suffix, '.zip')
            self.assertTrue(self.old.exists())
            self.assertEqual(self.m.last_backup, 0)
            target.write_bytes(b'durably published fixture')

        with patch.object(self.w, 'backup', side_effect=backup) as mocked:
            self.m.maintenance(force=True)
        mocked.assert_called_once()
        self.assertEqual(self.m.last_backup, self.clock())
        self.assertFalse(self.old.exists())
        self.assertEqual(len(list(self.folder.glob('*.zip'))), 1)

    def test_failed_publication_preserves_last_good_backup_and_timestamp(self):
        with patch.object(self.w, 'backup', side_effect=OSError('file sync failed')):
            with self.assertRaisesRegex(OSError, 'file sync failed'):
                self.m.maintenance(force=True)
        self.assertEqual(self.old.read_bytes(), b'previous recovery point')
        self.assertEqual(self.m.last_backup, 0)
        self.assertFalse(any(item['code'] == 'backup' for item in self.m.alerts()))

    def test_directory_sync_failure_does_not_prune_old_recovery_point(self):
        def backup(target):
            # A complete new ZIP can exist after replace but before directory sync.
            target.write_bytes(b'complete archive with unconfirmed durability')
            raise OSError('directory sync failed')

        with patch.object(self.w, 'backup', side_effect=backup):
            with self.assertRaisesRegex(OSError, 'directory sync failed'):
                self.m.maintenance(force=True)
        self.assertEqual(self.old.read_bytes(), b'previous recovery point')
        self.assertEqual(self.m.last_backup, 0)
        self.assertEqual(len(list(self.folder.glob('*.zip'))), 2)
        self.assertFalse(any(item['code'] == 'backup' for item in self.m.alerts()))
