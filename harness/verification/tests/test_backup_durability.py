"""A completed backup must persist every archive before publishing its manifest."""
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness.tools.deployment import volume_archive


class BackupDurabilityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / 'volumes'
        self.backup = self.root / 'backup'
        self.backup.mkdir()
        for name in volume_archive.VOLUMES:
            directory = self.source / name
            directory.mkdir(parents=True)
            (directory / 'record.txt').write_text('preserve source ' + name, encoding='utf-8')
        self.original_source = self.source_contents()
        self.enterContext(patch.multiple(volume_archive, ROOT=self.source, BACKUP=self.backup))

    def source_contents(self):
        return {str(path.relative_to(self.source)): path.read_bytes()
                for path in self.source.rglob('*') if path.is_file()}

    def test_closed_archives_are_synced_before_checksums_and_manifest_commit(self):
        events = []
        real_sync = volume_archive.sync_file
        real_checksum = volume_archive.checksum
        real_manifest = volume_archive.atomic_manifest

        def sync_file(path):
            path = Path(path)
            # A readable gzip footer and complete tar prove the writer was finalized.
            with tarfile.open(path) as archive:
                self.assertIn('./record.txt', archive.getnames())
                member = archive.extractfile('./record.txt')
                self.assertIsNotNone(member)
                with member:
                    self.assertTrue(member.read().startswith(b'preserve source '))
            self.assertFalse((self.backup / 'manifest.json').exists())
            events.append(('sync', path.name))
            return real_sync(path)

        def checksum(path):
            events.append(('checksum', Path(path).name))
            return real_checksum(path)

        def manifest(data):
            events.append(('manifest', tuple(data)))
            return real_manifest(data)

        with (
            patch.object(volume_archive, 'sync_file', side_effect=sync_file),
            patch.object(volume_archive, 'checksum', side_effect=checksum),
            patch.object(volume_archive, 'atomic_manifest', side_effect=manifest),
        ):
            volume_archive.main('backup')

        filenames = tuple(name + '.tar.gz' for name in volume_archive.VOLUMES)
        expected = [event for name in filenames for event in (('sync', name), ('checksum', name))]
        self.assertEqual(events, [*expected, ('manifest', filenames)])
        saved = json.loads((self.backup / 'manifest.json').read_text('utf-8'))
        self.assertEqual(saved, {name: real_checksum(self.backup / name) for name in filenames})
        self.assertEqual(self.source_contents(), self.original_source)

    def test_archive_sync_failure_never_publishes_manifest_or_changes_source(self):
        real_sync = volume_archive.sync_file
        for index, failed_volume in enumerate(volume_archive.VOLUMES):
            with self.subTest(volume=failed_volume):
                destination = self.root / ('failure-' + str(index))
                destination.mkdir()

                def fail_sync(path, failed_name=failed_volume + '.tar.gz'):
                    if Path(path).name == failed_name:
                        raise OSError('simulated archive sync failure')
                    return real_sync(path)

                with (
                    patch.object(volume_archive, 'BACKUP', destination),
                    patch.object(volume_archive, 'sync_file', side_effect=fail_sync),
                    patch.object(volume_archive, 'atomic_manifest') as commit,
                    self.assertRaisesRegex(OSError, 'simulated archive sync failure'),
                ):
                    volume_archive.main('backup')

                commit.assert_not_called()
                self.assertFalse((destination / 'manifest.json').exists())
                self.assertEqual(self.source_contents(), self.original_source)

    def test_manifest_temp_file_is_synced_before_replace_and_directory_sync_follows_replace(self):
        events = []
        original_sync = os.fsync
        original_replace = os.replace
        original_directory_sync = volume_archive.sync_directory
        manifest = {'example.tar.gz': 'fixture-digest'}

        def sync_file_descriptor(fd):
            events.append('file-sync')
            return original_sync(fd)

        def replace(source, destination):
            events.append('replace')
            self.assertEqual(json.loads(Path(source).read_text('utf-8')), manifest)
            self.assertEqual(Path(destination), self.backup / 'manifest.json')
            return original_replace(source, destination)

        def sync_directory(path):
            events.append('directory-sync')
            self.assertEqual(Path(path), self.backup)
            return original_directory_sync(path)

        with (
            patch.object(volume_archive.os, 'fsync', side_effect=sync_file_descriptor),
            patch.object(volume_archive.os, 'replace', side_effect=replace),
            patch.object(volume_archive, 'sync_directory', side_effect=sync_directory),
        ):
            volume_archive.atomic_manifest(manifest)

        self.assertLess(events.index('file-sync'), events.index('replace'))
        self.assertLess(events.index('replace'), events.index('directory-sync'))
        self.assertEqual(json.loads((self.backup / 'manifest.json').read_text('utf-8')), manifest)
        self.assertEqual(list(self.backup.iterdir()), [self.backup / 'manifest.json'])

    def test_manifest_replace_failure_removes_temporary_file_and_keeps_source_unchanged(self):
        replacements = []

        def fail_replace(source, destination):
            candidate = Path(source)
            replacements.append(candidate)
            self.assertEqual(candidate.parent, self.backup)
            self.assertEqual(Path(destination), self.backup / 'manifest.json')
            saved = json.loads(candidate.read_text('utf-8'))
            self.assertEqual(set(saved), {name + '.tar.gz' for name in volume_archive.VOLUMES})
            raise OSError('simulated manifest replace failure')

        with (
            patch.object(volume_archive.os, 'replace', side_effect=fail_replace),
            self.assertRaisesRegex(OSError, 'simulated manifest replace failure'),
        ):
            volume_archive.main('backup')

        self.assertEqual(len(replacements), 1)
        self.assertFalse(replacements[0].exists())
        self.assertFalse((self.backup / 'manifest.json').exists())
        self.assertEqual({path.name for path in self.backup.iterdir()},
                         {name + '.tar.gz' for name in volume_archive.VOLUMES})
        self.assertEqual(self.source_contents(), self.original_source)

    def test_manifest_file_sync_failure_does_not_publish_or_leave_a_temporary_file(self):
        with (
            patch.object(volume_archive.os, 'fsync', side_effect=OSError('simulated manifest sync failure')),
            patch.object(volume_archive.os, 'replace') as replace,
            self.assertRaisesRegex(OSError, 'simulated manifest sync failure'),
        ):
            volume_archive.atomic_manifest({'example.tar.gz': 'fixture-digest'})

        replace.assert_not_called()
        self.assertEqual(list(self.backup.iterdir()), [])
        self.assertEqual(self.source_contents(), self.original_source)

    def test_manifest_directory_sync_failure_is_reported(self):
        with (
            patch.object(volume_archive, 'sync_directory', side_effect=OSError('simulated directory sync failure')),
            self.assertRaisesRegex(OSError, 'simulated directory sync failure'),
        ):
            volume_archive.main('backup')

        self.assertEqual(self.source_contents(), self.original_source)
        self.assertFalse((self.backup / 'manifest.json').exists())
        self.assertEqual({path.name for path in self.backup.iterdir()},
                         {name + '.tar.gz' for name in volume_archive.VOLUMES})


if __name__ == '__main__':
    unittest.main()
