"""Real branch snapshots and backups must share workspace-before-store ordering."""
import threading
import zipfile
from unittest.mock import patch

from aovs.branches import Snapshot
from test_runtime import Base


class BranchBackupLockOrderTests(Base):
    def test_snapshot_does_not_hold_store_while_backup_owns_workspace(self):
        run = self.run_record()
        workspace = self.app.workspace.root(self.p['id'])
        (workspace / 'sample.txt').write_text('stable fixture', encoding='utf-8')
        destination = self.root / 'backup.zip'
        backup_owns_workspace = threading.Event()
        release_backup = threading.Event()
        snapshot_waits_for_workspace = threading.Event()
        snapshot_owns_store = threading.Event()
        errors = []
        snapshots = []
        original_workspace = self.app.workspace.lock
        original_store = self.s.lock

        class TimedLock:
            def __init__(self, inner, name):
                self.inner, self.name = inner, name

            def acquire(self, *args, **kwargs):
                return self.inner.acquire(*args, **kwargs)

            def release(self):
                self.inner.release()

            def __enter__(self):
                thread = threading.current_thread()
                if self.name == 'workspace' and thread is snapshot_thread:
                    snapshot_waits_for_workspace.set()
                if not self.inner.acquire(timeout=3):
                    raise AssertionError('timed out acquiring ' + self.name)
                try:
                    if self.name == 'store' and thread is snapshot_thread:
                        snapshot_owns_store.set()
                    if self.name == 'workspace' and thread is backup_thread and not backup_owns_workspace.is_set():
                        backup_owns_workspace.set()
                        if not release_backup.wait(3):
                            raise AssertionError('backup release barrier was not reached')
                except BaseException:
                    self.inner.release()
                    raise
                return self

            def __exit__(self, *args):
                self.inner.release()

        def backup():
            try:self.app.backup(destination)
            except Exception as exc:errors.append(exc)

        def snapshot():
            try:snapshots.append(Snapshot(self.app.engine, run['id']))
            except Exception as exc:errors.append(exc)

        backup_thread = threading.Thread(target=backup)
        snapshot_thread = threading.Thread(target=snapshot)
        with patch.object(self.app.workspace, 'lock', TimedLock(original_workspace, 'workspace')), \
                patch.object(self.s, 'lock', TimedLock(original_store, 'store')):
            backup_thread.start()
            try:
                self.assertTrue(backup_owns_workspace.wait(3))
                snapshot_thread.start()
                self.assertTrue(snapshot_waits_for_workspace.wait(3))
                self.assertFalse(snapshot_owns_store.is_set(), 'snapshot must not hold store while waiting for workspace')
            finally:
                release_backup.set()
                backup_thread.join(6)
                if snapshot_thread.ident is not None:snapshot_thread.join(6)
        self.assertFalse(backup_thread.is_alive())
        self.assertFalse(snapshot_thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0].files['sample.txt'], b'stable fixture')
        with zipfile.ZipFile(destination) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(archive.read('workspaces/' + self.p['id'] + '/sample.txt'), b'stable fixture')
