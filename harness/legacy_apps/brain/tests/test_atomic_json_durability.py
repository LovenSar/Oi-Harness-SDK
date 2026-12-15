import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from aovs.util import atomic_json


class AtomicJsonDurabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'state.json'
        self.directory_fd = 987654
        self.events = []

    def platform(self, name):
        def replace(source, target):
            self.events.append('replace')
            os.replace(source, target)

        def open_directory(path, flags):
            self.assertEqual(path, self.path.parent)
            self.assertEqual(flags, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
            self.events.append('open_directory')
            return self.directory_fd

        return SimpleNamespace(
            name=name, fdopen=os.fdopen, chmod=os.chmod, path=os.path, unlink=os.unlink,
            O_RDONLY=os.O_RDONLY, O_DIRECTORY=getattr(os, 'O_DIRECTORY', 0),
            replace=Mock(side_effect=replace), open=Mock(side_effect=open_directory),
            fsync=Mock(side_effect=lambda fd: self.events.append('fsync_directory' if fd == self.directory_fd else 'fsync_file')),
            close=Mock(side_effect=lambda fd: self.events.append('close_directory')),
        )

    def test_posix_syncs_file_then_replacement_directory(self):
        platform = self.platform('posix')
        with patch('aovs.util.os', platform):
            atomic_json(self.path, {'saved': True})
        self.assertEqual(json.loads(self.path.read_text('utf-8')), {'saved': True})
        self.assertEqual(self.events, ['fsync_file', 'replace', 'open_directory', 'fsync_directory', 'close_directory'])
        platform.close.assert_called_once_with(self.directory_fd)
        self.assertEqual(list(self.path.parent.glob('.save-*')), [])

    def test_windows_skips_directory_sync(self):
        platform = self.platform('nt')
        with patch('aovs.util.os', platform):
            atomic_json(self.path, {'saved': True})
        self.assertEqual(self.events, ['fsync_file', 'replace'])
        platform.open.assert_not_called()
        platform.close.assert_not_called()

    def test_directory_sync_failure_closes_handle_and_is_reported(self):
        platform = self.platform('posix')
        failure = OSError('directory sync failed')
        def sync(fd):
            if fd == self.directory_fd:
                raise failure
        platform.fsync.side_effect = sync
        with patch('aovs.util.os', platform), self.assertRaises(OSError) as caught:
            atomic_json(self.path, {'saved': True})
        self.assertIs(caught.exception, failure)
        platform.close.assert_called_once_with(self.directory_fd)
        # Replacement happened, but durability was not acknowledged to the caller.
        self.assertEqual(json.loads(self.path.read_text('utf-8')), {'saved': True})
        self.assertEqual(list(self.path.parent.glob('.save-*')), [])

    def test_failed_replacement_retains_old_file_and_removes_temp(self):
        self.path.write_text('{"saved": false}', encoding='utf-8')
        platform = self.platform('posix')
        platform.replace.side_effect = OSError('replace failed')
        with patch('aovs.util.os', platform), self.assertRaises(OSError):
            atomic_json(self.path, {'saved': True})
        platform.open.assert_not_called()
        self.assertEqual(json.loads(self.path.read_text('utf-8')), {'saved': False})
        self.assertEqual(list(self.path.parent.glob('.save-*')), [])


if __name__ == '__main__':
    unittest.main()
