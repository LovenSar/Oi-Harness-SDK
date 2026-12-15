import os
import json
import sqlite3
import stat
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from aovs.service import Workbench
from aovs.util import AppError,digest


class WorkbenchBackupDurabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve()
        self.data=self.root/'data'
        self.workbench=Workbench(self.data,lock=False)
        self.addCleanup(self.workbench.close)
        self.destination=self.root/'archives'/'backup.zip'
        self.destination.parent.mkdir()
        self.events=[]
        self.directory_fd=987654

    def platform(self,name='nt'):
        def replace(source,destination):
            self.events.append('replace')
            self.assertEqual(Path(source).parent,self.destination.parent)
            self.assertEqual(destination,self.destination)
            os.replace(source,destination)

        def open_directory(path,flags,mode=0o777):
            if flags & os.O_CREAT:return os.open(path,flags,mode)
            self.assertEqual(path,self.destination.parent)
            self.assertEqual(flags,os.O_RDONLY|getattr(os,'O_DIRECTORY',0))
            self.events.append('open_directory')
            return self.directory_fd

        def fsync(fd):
            if fd==self.directory_fd:
                self.events.append('sync_directory')
            else:
                self.events.append('sync_file')
                os.fsync(fd)

        return SimpleNamespace(
            name=name,fdopen=os.fdopen,O_RDONLY=os.O_RDONLY,
            O_WRONLY=os.O_WRONLY,O_CREAT=os.O_CREAT,O_EXCL=os.O_EXCL,
            O_DIRECTORY=getattr(os,'O_DIRECTORY',0),
            fsync=Mock(side_effect=fsync),replace=Mock(side_effect=replace),
            open=Mock(side_effect=open_directory),
            close=Mock(side_effect=lambda fd:self.events.append('close_directory')),
        )

    def assert_no_temporaries(self):
        self.assertEqual(list((self.data/'.backup-work').glob('research.sqlite3*')),[])
        self.assertEqual(list(self.destination.parent.glob('.aovs-backup-*.partial')),[])

    def test_large_database_scratch_uses_data_volume_and_is_not_archived(self):
        with self.workbench.store.transaction() as connection:
            connection.execute('CREATE TABLE backup_fixture(data BLOB)')
            connection.execute('INSERT INTO backup_fixture VALUES (zeroblob(4194304))')
        real_backup=self.workbench.store.backup
        snapshots=[]

        def bounded_system_temp(destination):
            # Model a container with /tmp too small for the raw database.
            if not destination.is_relative_to(self.data):
                raise sqlite3.OperationalError('database or disk is full')
            self.assertEqual(destination.parent.parent,self.data)
            real_backup(destination)
            snapshots.append(destination)

        with patch.object(self.workbench.store,'backup',side_effect=bounded_system_temp):
            self.workbench.backup(self.destination)
        with zipfile.ZipFile(self.destination) as archive:
            self.assertIsNone(archive.testzip())
            self.assertGreater(archive.getinfo('research.sqlite3').file_size,4*1024*1024)
            self.assertFalse(any('.backup-' in name for name in archive.namelist()))
            database=self.root/'restored.sqlite3'
            database.write_bytes(archive.read('research.sqlite3'))
        connection=sqlite3.connect(database)
        try:
            self.assertEqual(connection.execute('PRAGMA integrity_check').fetchone()[0],'ok')
            self.assertEqual(connection.execute('SELECT length(data) FROM backup_fixture').fetchone()[0],4194304)
        finally:connection.close()
        self.assertEqual(len(snapshots),1)
        self.assertFalse(snapshots[0].exists())
        self.assert_no_temporaries()

    def test_output_inside_workspace_overwrites_without_archiving_itself(self):
        self.destination=self.data/'workspaces'/'fixture'/'backup.zip'
        self.destination.parent.mkdir(parents=True)
        self.destination.write_bytes(b'previous backup')
        (self.destination.parent/'input.txt').write_text('keep this content',encoding='utf-8')
        self.workbench.backup(self.destination)
        with zipfile.ZipFile(self.destination) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(archive.read('workspaces/fixture/input.txt'),b'keep this content')
            self.assertNotIn('workspaces/fixture/backup.zip',archive.namelist())
            self.assertFalse(any('.backup-' in name for name in archive.namelist()))
        self.assert_no_temporaries()

    def test_posix_publishes_only_after_file_sync_then_syncs_directory(self):
        self.destination.write_bytes(b'previous backup')
        platform=self.platform('posix')
        with patch('aovs.service.os',platform):
            self.workbench.backup(self.destination)
        self.assertEqual(self.events,['sync_file','replace','open_directory','sync_directory','close_directory'])
        platform.close.assert_called_once_with(self.directory_fd)
        with zipfile.ZipFile(self.destination) as archive:self.assertIsNone(archive.testzip())
        self.assert_no_temporaries()

    def test_windows_still_syncs_completed_zip_before_replacement(self):
        platform=self.platform()
        with patch('aovs.service.os',platform):
            self.workbench.backup(self.destination)
        self.assertEqual(self.events,['sync_file','replace'])
        self.assertNotIn('open_directory',self.events)
        self.assert_no_temporaries()

    def test_archive_write_failure_preserves_previous_backup(self):
        self.destination.write_bytes(b'previous backup')
        with patch('aovs.service.zipfile.ZipFile.write',side_effect=OSError('disk full')):
            with self.assertRaisesRegex(OSError,'disk full'):
                self.workbench.backup(self.destination)
        self.assertEqual(self.destination.read_bytes(),b'previous backup')
        self.assert_no_temporaries()

    def test_file_sync_failure_preserves_previous_backup(self):
        self.destination.write_bytes(b'previous backup')
        platform=self.platform()
        platform.fsync.side_effect=OSError('file sync failed')
        with patch('aovs.service.os',platform):
            with self.assertRaisesRegex(OSError,'file sync failed'):
                self.workbench.backup(self.destination)
        platform.replace.assert_not_called()
        self.assertEqual(self.destination.read_bytes(),b'previous backup')
        self.assert_no_temporaries()

    def test_replace_failure_preserves_previous_backup(self):
        self.destination.write_bytes(b'previous backup')
        platform=self.platform()
        platform.replace.side_effect=OSError('replace failed')
        with patch('aovs.service.os',platform):
            with self.assertRaisesRegex(OSError,'replace failed'):
                self.workbench.backup(self.destination)
        self.assertNotIn('open_directory',self.events)
        self.assertEqual(self.destination.read_bytes(),b'previous backup')
        self.assert_no_temporaries()

    def test_directory_sync_failure_is_reported_and_closes_directory(self):
        platform=self.platform('posix')
        sync=platform.fsync.side_effect
        def fail_directory_sync(fd):
            if fd==self.directory_fd:raise OSError('directory sync failed')
            sync(fd)
        platform.fsync.side_effect=fail_directory_sync
        with patch('aovs.service.os',platform):
            with self.assertRaisesRegex(OSError,'directory sync failed'):
                self.workbench.backup(self.destination)
        platform.close.assert_called_once_with(self.directory_fd)
        # The published ZIP is complete, but success is withheld until durable.
        with zipfile.ZipFile(self.destination) as archive:self.assertIsNone(archive.testzip())
        self.assert_no_temporaries()

    def test_snapshot_failure_cleans_scratch_without_touching_destination(self):
        self.destination.write_bytes(b'previous backup')
        with patch.object(self.workbench.store,'backup',side_effect=sqlite3.OperationalError('disk full')):
            with self.assertRaisesRegex(sqlite3.OperationalError,'disk full'):
                self.workbench.backup(self.destination)
        self.assertEqual(self.destination.read_bytes(),b'previous backup')
        self.assert_no_temporaries()

    def test_config_archive_uses_locked_committed_copy_not_transaction_files(self):
        config=self.workbench.config
        original_name=config.data['profiles']['demo']['name']
        # A two-file commit can leave the on-disk config ahead of committed data.
        config.path.write_text('{incomplete configuration',encoding='utf-8')
        real_backup=self.workbench.store.backup
        class TracedLock:
            def __init__(self,lock):self.lock=lock;self.held=False
            def __enter__(self):self.lock.acquire();self.held=True
            def __exit__(self,*args):self.held=False;self.lock.release()
        lock=TracedLock(config.lock)
        ready=config._check_ready
        def check_ready():
            self.assertTrue(lock.held)
            ready()
        def backup_and_change_config(destination):
            config.data['profiles']['demo']['name']='new committed profile name'
            real_backup(destination)
        with patch.object(config,'lock',lock),patch.object(config,'_check_ready',side_effect=check_ready), \
                patch.object(self.workbench.store,'backup',side_effect=backup_and_change_config):
            self.workbench.backup(self.destination)
        with zipfile.ZipFile(self.destination) as archive:
            saved=json.loads(archive.read('config.json'))
            self.assertEqual(saved['profiles']['demo']['name'],original_name)
            self.assertNotIn('secrets.json',archive.namelist())
            self.assertNotIn('config-transaction.json',archive.namelist())
        self.assert_no_temporaries()

    def test_unavailable_config_refuses_backup_without_replacing_previous_file(self):
        self.destination.write_bytes(b'previous backup')
        self.workbench.config._write_failed=True
        with self.assertRaises(AppError) as caught:
            self.workbench.backup(self.destination)
        self.assertEqual(caught.exception.code,'configuration_unavailable')
        self.assertEqual(self.destination.read_bytes(),b'previous backup')
        self.assert_no_temporaries()

    def test_owned_crash_leftovers_are_reclaimed_and_fixed_slots_reused(self):
        self.workbench.backup(self.destination)
        scratch=self.data/'.backup-work'
        partial=self.destination.parent/('.aovs-backup-'+digest(str(self.data))[:16]+'.partial')
        for name in ('research.sqlite3','research.sqlite3-wal','research.sqlite3-shm','research.sqlite3-journal'):
            (scratch/name).write_bytes(b'orphan')
        partial.write_bytes(b'incomplete ZIP')
        real_backup=self.workbench.store.backup
        def check_before_copy(destination):
            self.assertFalse(destination.exists())
            self.assertFalse(partial.exists())
            real_backup(destination)
        with patch.object(self.workbench.store,'backup',side_effect=check_before_copy):
            self.workbench.backup(self.destination)
        self.assert_no_temporaries()

    def test_unknown_scratch_file_and_unowned_partial_are_preserved(self):
        scratch=self.data/'.backup-work'
        scratch.mkdir()
        unknown=scratch/'user-data.txt';unknown.write_bytes(b'keep me')
        with self.assertRaises(AppError):self.workbench.backup(self.destination)
        self.assertEqual(unknown.read_bytes(),b'keep me')
        unknown.unlink()
        partial=self.destination.parent/('.aovs-backup-'+digest(str(self.data))[:16]+'.partial')
        partial.write_bytes(b'not an owned staging file')
        with self.assertRaises(AppError):self.workbench.backup(self.destination)
        self.assertEqual(partial.read_bytes(),b'not an owned staging file')

    def test_internal_destination_is_rejected_without_deleting_it(self):
        self.workbench.backup(self.destination)
        for path in (self.data/'.backup-work'/'owner.json',
                     self.destination.parent/('.aovs-backup-'+digest(str(self.data))[:16]+'.owner.json')):
            before=path.read_bytes()
            with self.assertRaises(AppError):self.workbench.backup(path)
            self.assertEqual(path.read_bytes(),before)

    def test_startup_reclaims_owned_auto_backup_before_config_needs_disk(self):
        automatic=self.data/'auto_backups'/'fixture.zip'
        self.workbench.backup(automatic)
        scratch=self.data/'.backup-work'/'research.sqlite3'
        scratch.write_bytes(b'full disk snapshot')
        partial=automatic.parent/('.aovs-backup-'+digest(str(self.data))[:16]+'.partial')
        partial.write_bytes(b'full disk ZIP')
        self.workbench.close()
        from aovs.config import Config
        def config_requires_space(directory):
            if scratch.exists() or partial.exists():raise OSError('no space left on device')
            return Config(directory)
        with patch('aovs.service.Config',side_effect=config_requires_space):
            restored=Workbench(self.data)
        restored.close()
        self.assertFalse(scratch.exists())
        self.assertFalse(partial.exists())
        self.assertTrue(automatic.exists())

    def test_unlocked_test_instance_does_not_reclaim_another_instance_snapshot(self):
        self.workbench.backup(self.destination)
        snapshot=self.data/'.backup-work'/'research.sqlite3'
        snapshot.write_bytes(b'active snapshot')
        other=Workbench(self.data,lock=False)
        other.close()
        self.assertEqual(snapshot.read_bytes(),b'active snapshot')

    def test_concurrent_backups_serialize_snapshot_and_keep_both_archives_valid(self):
        entered=threading.Event();release=threading.Event();attempting=threading.Event()
        calls=[];errors=[]
        real_backup=self.workbench.store.backup
        def hold_first(destination):
            calls.append(destination)
            if len(calls)==1:
                entered.set()
                if not release.wait(5):raise AssertionError('second thread did not start')
            real_backup(destination)
        def run_backup(destination,second=False):
            if second:attempting.set()
            try:self.workbench.backup(destination)
            except Exception as exc:errors.append(exc)
        other=self.destination.with_name('other.zip')
        with patch.object(self.workbench.store,'backup',side_effect=hold_first):
            first=threading.Thread(target=run_backup,args=(self.destination,))
            second=threading.Thread(target=run_backup,args=(other,True))
            first.start()
            try:
                self.assertTrue(entered.wait(5))
                second.start();self.assertTrue(attempting.wait(5))
            finally:
                release.set();first.join(5)
                if second.ident is not None:second.join(5)
        self.assertFalse(first.is_alive());self.assertFalse(second.is_alive())
        self.assertEqual(errors,[]);self.assertEqual(len(calls),2)
        self.assertEqual(calls[0],calls[1])
        for path in (self.destination,other):
            with zipfile.ZipFile(path) as archive:self.assertIsNone(archive.testzip())
        self.assert_no_temporaries()

    def test_parent_path_cannot_bypass_reserved_owner_destination(self):
        self.workbench.backup(self.destination)
        owner=self.data/'.backup-work'/'owner.json'
        before=owner.read_bytes()
        destination=self.data/'workspaces'/'..'/'.backup-work'/'owner.json'
        with self.assertRaises(AppError):self.workbench.backup(destination)
        self.assertEqual(owner.read_bytes(),before)

    def test_nonregular_owner_is_rejected_before_reading(self):
        self.workbench.backup(self.destination)
        owner=self.data/'.backup-work'/'owner.json'
        lstat=Path.lstat
        def fifo_metadata(path,*args,**kwargs):
            if path==owner:return SimpleNamespace(st_mode=stat.S_IFIFO,st_file_attributes=0)
            return lstat(path,*args,**kwargs)
        with patch.object(Path,'lstat',fifo_metadata),patch('aovs.util.read_bytes_limited') as read:
            with self.assertRaises(AppError):self.workbench.backup(self.destination)
        read.assert_not_called()

    def test_resolved_output_directory_change_is_rejected(self):
        resolve=Path.resolve
        elsewhere=self.root/'elsewhere';elsewhere.mkdir()
        sentinel=elsewhere/'keep.txt';sentinel.write_bytes(b'keep')
        def redirected_parent(path,*args,**kwargs):
            if path==self.destination.parent:return elsewhere
            return resolve(path,*args,**kwargs)
        with patch.object(Path,'resolve',redirected_parent):
            with self.assertRaises(AppError):self.workbench.backup(self.destination)
        self.assertEqual(sentinel.read_bytes(),b'keep')
        self.assertFalse(self.destination.exists())

    def test_live_database_and_config_files_cannot_be_backup_destinations(self):
        for name in ('research.sqlite3','config.json','secrets.json','config-transaction.json','.instance.lock'):
            destination=self.data/name
            before=destination.read_bytes() if destination.exists() else None
            with self.subTest(name=name),self.assertRaises(AppError):self.workbench.backup(destination)
            if before is None:self.assertFalse(destination.exists())
            else:self.assertEqual(destination.read_bytes(),before)

    def test_case_aliases_cannot_overwrite_config_or_internal_owner(self):
        self.workbench.backup(self.destination)
        owner=self.destination.parent/('.aovs-backup-'+digest(str(self.data))[:16]+'.owner.json')
        config=self.data/'config.json'
        for actual in (owner,config):
            before=actual.read_bytes()
            with self.assertRaises(AppError):self.workbench.backup(actual.with_name(actual.name.upper()))
            self.assertEqual(actual.read_bytes(),before)

    def test_windows_filename_aliases_streams_and_devices_are_rejected(self):
        config=self.data/'config.json';before=config.read_bytes()
        for name in ('config.json.','config.json ','config.json:stream','CON.zip','COM1.zip','LPT9.zip'):
            with self.subTest(name=name),self.assertRaises(AppError):
                self.workbench.backup(self.data/name)
        self.assertEqual(config.read_bytes(),before)


if __name__=='__main__':unittest.main()
