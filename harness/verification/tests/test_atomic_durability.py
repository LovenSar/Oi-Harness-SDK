"""Atomic state commits must persist both contents and the renamed directory entry."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import runtime_support


class AtomicDurabilityTests(unittest.TestCase):
    def test_complete_json_replaces_existing_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            runtime_support.atomic_json(path, {'old': True})
            runtime_support.atomic_json(path, {'new': 2})
            self.assertEqual(runtime_support.read_artifact(path), {'new': 2})
            self.assertEqual([p.name for p in path.parent.iterdir()], ['state.json'])

    @unittest.skipIf(os.name == 'nt', 'Directory fsync requires POSIX')
    def test_directory_is_synced_after_replace(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            events = []
            original_sync, original_replace = os.fsync, os.replace

            def sync(fd):
                events.append('sync')
                return original_sync(fd)

            def replace(source, target):
                events.append('replace')
                return original_replace(source, target)

            with patch.object(runtime_support.os, 'fsync', side_effect=sync), \
                    patch.object(runtime_support.os, 'replace', side_effect=replace):
                runtime_support.atomic_json(path, {'receipt': 'accepted'})
            self.assertEqual(events, ['sync', 'replace', 'sync'])


if __name__ == '__main__':
    unittest.main()
