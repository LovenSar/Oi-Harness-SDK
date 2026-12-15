"""Exercise restore failure boundaries using local volumes and real tar archives."""
import io
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness.tools.deployment import volume_archive


class VolumeArchiveSafetyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.empty_volumes(self.root / 'source')
        self.restored = self.empty_volumes(self.root / 'restored')
        self.backup = self.root / 'backup'
        self.backup.mkdir()
        (self.source / 'binshao_brain_data' / 'record.txt').write_text(
            'persistent brain evidence', encoding='utf-8')
        (self.source / 'binshao_gateway_data' / 'jobs.json').write_text(json.dumps({
            'queued-job': {'state': 'queued'},
            'running-job': {'state': 'running'},
            'done-job': {'state': 'done'},
        }), encoding='utf-8')
        (self.source / 'binshao_runs' / 'result.txt').write_text('saved result', encoding='utf-8')
        self.enterContext(patch.multiple(volume_archive, ROOT=self.restored, BACKUP=self.backup))
        # Production runs as root in a Linux helper; fixtures must not change host ownership.
        self.enterContext(patch.object(volume_archive.os, 'chown', create=True))

    def empty_volumes(self, root):
        for name in volume_archive.VOLUMES:
            (root / name).mkdir(parents=True)
        return root

    def make_backup(self):
        with patch.object(volume_archive, 'ROOT', self.source):
            volume_archive.main('backup')

    def replace_archive(self, volume, entries):
        """Write chosen members and update their checksum to exercise semantic checks."""
        target = self.backup / (volume + '.tar.gz')
        with tarfile.open(target, 'w:gz') as archive:
            for name, contents in entries:
                member = tarfile.TarInfo(name)
                if contents is None:
                    member.type = tarfile.DIRTYPE
                    archive.addfile(member)
                else:
                    payload = contents.encode('utf-8')
                    member.size = len(payload)
                    archive.addfile(member, io.BytesIO(payload))
        manifest_path = self.backup / 'manifest.json'
        manifest = json.loads(manifest_path.read_text('utf-8'))
        manifest[target.name] = volume_archive.checksum(target)
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')

    def assert_all_guards_exist(self, root=None):
        root = root or self.restored
        for name in volume_archive.VOLUMES:
            marker = root / name / volume_archive.INCOMPLETE
            self.assertTrue(marker.is_file(), str(marker))
            self.assertEqual(json.loads(marker.read_text('utf-8')),
                             {'reason': 'restore has not completed'})
        review = root / 'binshao_brain_data' / volume_archive.REVIEW
        self.assertTrue(review.is_file())
        self.assertEqual(json.loads(review.read_text('utf-8')),
                         {'reason': 'Volume restore requires review before resuming paid missions'})

    def assert_destinations_untouched(self):
        for name in volume_archive.VOLUMES:
            self.assertEqual(list((self.restored / name).iterdir()), [], name)

    def test_second_volume_extraction_failure_keeps_every_guard_and_restored_brain_data(self):
        self.make_backup()
        original_extract = tarfile.TarFile.extractall
        extracted = []

        def fail_on_second_volume(archive, destination, *args, **kwargs):
            self.assert_all_guards_exist()
            extracted.append(Path(destination).name)
            if len(extracted) == 2:
                self.assertEqual((self.restored / 'binshao_brain_data' / 'record.txt').read_text('utf-8'),
                                 'persistent brain evidence')
                raise OSError('simulated gateway volume write failure')
            return original_extract(archive, destination, *args, **kwargs)

        with patch.object(tarfile.TarFile, 'extractall', fail_on_second_volume), \
                self.assertRaisesRegex(OSError, 'simulated gateway volume write failure'):
            volume_archive.main('restore')

        self.assertEqual(extracted, ['binshao_brain_data', 'binshao_gateway_data'])
        self.assert_all_guards_exist()
        self.assertEqual((self.restored / 'binshao_brain_data' / 'record.txt').read_text('utf-8'),
                         'persistent brain evidence')
        self.assertFalse((self.restored / 'binshao_runs' / 'result.txt').exists())

    def test_success_removes_all_incomplete_guards_but_retains_review_and_interrupts_active_jobs(self):
        self.make_backup()

        volume_archive.main('restore')

        for name in volume_archive.VOLUMES:
            self.assertFalse((self.restored / name / volume_archive.INCOMPLETE).exists(), name)
        self.assertTrue((self.restored / 'binshao_brain_data' / volume_archive.REVIEW).is_file())
        self.assertEqual((self.restored / 'binshao_runs' / 'result.txt').read_text('utf-8'), 'saved result')
        jobs = json.loads((self.restored / 'binshao_gateway_data' / 'jobs.json').read_text('utf-8'))
        self.assertEqual(jobs['queued-job']['state'], 'interrupted')
        self.assertEqual(jobs['running-job']['state'], 'interrupted')
        self.assertEqual(jobs['done-job']['state'], 'done')

    def test_private_directory_modes_survive_data_filter_without_adding_special_bits(self):
        for original, expected in ((0o700, 0o700), (0o750, 0o750), (0o755, 0o755), (0o2777, 0o755), (0, 0o700)):
            with self.subTest(original=oct(original)):
                member = tarfile.TarInfo('private')
                member.type = tarfile.DIRTYPE
                member.mode = original
                filtered = volume_archive.restore_filter(member, str(self.restored / 'binshao_brain_data'))
                self.assertEqual(filtered.mode, expected)
                self.assertIsNone(filtered.uid)
                self.assertIsNone(filtered.gid)

    def test_directory_metadata_failure_is_fatal_and_keeps_restore_guards(self):
        self.make_backup()
        def fail_metadata(archive, member, target):
            if member.isdir(): raise tarfile.ExtractError('simulated permission failure')
        with patch.object(tarfile.TarFile, 'utime', fail_metadata), \
                self.assertRaisesRegex(tarfile.ExtractError, 'simulated permission failure'):
            volume_archive.main('restore')
        self.assert_all_guards_exist()
        volume_archive.os.chown.assert_any_call(self.restored / 'binshao_brain_data', 0, 0)

    def test_valid_checksum_unsafe_paths_are_rejected_before_any_destination_write(self):
        self.make_backup()
        for member in ('../escaped.txt', 'nested/../../escaped.txt', '/absolute.txt', 'nested\\escaped.txt'):
            with self.subTest(member=member):
                # The final volume must fail validation before the first volume is restored.
                self.replace_archive('binshao_runs', [(member, 'invalid payload')])

                with self.assertRaisesRegex(ValueError, 'unsafe path'):
                    volume_archive.main('restore')

                self.assert_destinations_untouched()
                self.assertFalse((self.restored / 'escaped.txt').exists())

    def test_valid_checksum_archive_with_incomplete_marker_is_rejected_before_any_write(self):
        self.make_backup()
        marker = volume_archive.INCOMPLETE
        for member in (marker, './' + marker, marker + '/child.txt', './' + marker + '/nested/child.txt'):
            with self.subTest(member=member):
                self.replace_archive('binshao_runs', [(member, 'old incomplete marker')])

                with self.assertRaisesRegex(ValueError, 'incomplete restore marker'):
                    volume_archive.main('restore')

                self.assert_destinations_untouched()

    def test_duplicate_normalized_archive_paths_are_rejected_before_any_write(self):
        self.make_backup()
        for first, second in (('foo.txt', './foo.txt'), ('nested/foo.txt', 'nested/./foo.txt'),
                              ('nested//foo.txt', './nested/foo.txt')):
            with self.subTest(first=first, second=second):
                self.replace_archive('binshao_runs', [(first, 'first value'), (second, 'replacement value')])

                with self.assertRaisesRegex(ValueError, 'duplicate path'):
                    volume_archive.main('restore')

                self.assert_destinations_untouched()

    def test_archived_review_file_or_directory_cannot_overwrite_fresh_review_guard(self):
        self.make_backup()
        review = volume_archive.REVIEW
        cases = (
            [(review, '{"reason": "old restore already reviewed"}')],
            [('./' + review, '{"reason": "old restore already reviewed"}')],
            [(review, None), (review + '/child.txt', 'old directory entry')],
        )
        for index, entries in enumerate(cases):
            with self.subTest(entries=entries):
                destination = self.empty_volumes(self.root / ('review-case-' + str(index)))
                self.replace_archive('binshao_brain_data', [('record.txt', 'persistent brain evidence'), *entries])

                with patch.object(volume_archive, 'ROOT', destination):
                    volume_archive.main('restore')

                marker = destination / 'binshao_brain_data' / review
                self.assertTrue(marker.is_file())
                self.assertEqual(json.loads(marker.read_text('utf-8')),
                                 {'reason': 'Volume restore requires review before resuming paid missions'})
                self.assertEqual((destination / 'binshao_brain_data' / 'record.txt').read_text('utf-8'),
                                 'persistent brain evidence')

    def test_invalid_restored_jobs_preserve_all_guards(self):
        self.make_backup()
        for index, invalid in enumerate(('[]', '{"job": "not an object"}', '{invalid json')):
            with self.subTest(jobs=invalid):
                destination = self.empty_volumes(self.root / ('invalid-jobs-' + str(index)))
                self.replace_archive('binshao_gateway_data', [('jobs.json', invalid)])

                with patch.object(volume_archive, 'ROOT', destination), self.assertRaises(ValueError):
                    volume_archive.main('restore')

                self.assert_all_guards_exist(destination)
                self.assertEqual((destination / 'binshao_brain_data' / 'record.txt').read_text('utf-8'),
                                 'persistent brain evidence')

    def test_incomplete_source_volume_refuses_backup_before_creating_archive(self):
        for name in volume_archive.VOLUMES:
            with self.subTest(volume=name):
                marker = self.source / name / volume_archive.INCOMPLETE
                marker.write_text('{}', encoding='utf-8')
                try:
                    with patch.object(volume_archive, 'ROOT', self.source), \
                            self.assertRaisesRegex(ValueError, 'Cannot back up an incomplete restore'):
                        volume_archive.main('backup')
                    self.assertEqual(list(self.backup.iterdir()), [])
                finally:
                    marker.unlink()

    def test_hardlinked_regular_files_restore_with_every_path_and_original_contents(self):
        original = self.source / 'binshao_brain_data' / 'record.txt'
        linked = original.with_name('linked-record.txt')
        try:
            os.link(original, linked)
        except (OSError, NotImplementedError) as exc:
            self.skipTest('Hard links are unavailable on this fixture filesystem: ' + str(exc))

        self.make_backup()
        volume_archive.main('restore')

        destination = self.restored / 'binshao_brain_data'
        self.assertEqual((destination / original.name).read_text('utf-8'), 'persistent brain evidence')
        self.assertEqual((destination / linked.name).read_text('utf-8'), 'persistent brain evidence')
        self.assertFalse((destination / original.name).is_symlink())
        self.assertFalse((destination / linked.name).is_symlink())

    def test_symlink_files_directories_and_broken_links_are_never_archived_or_followed(self):
        outside = self.root / 'outside-volume'
        outside.mkdir()
        secret = outside / 'must-not-back-up.txt'
        secret.write_text('outside volume sensitive contents', encoding='utf-8')
        brain = self.source / 'binshao_brain_data'
        links = ('file-link', 'directory-link', 'broken-link')
        try:
            (brain / links[0]).symlink_to(secret)
            (brain / links[1]).symlink_to(outside, target_is_directory=True)
            (brain / links[2]).symlink_to(outside / 'does-not-exist')
        except (OSError, NotImplementedError) as exc:
            self.skipTest('Symlinks are unavailable on this fixture filesystem: ' + str(exc))

        self.make_backup()
        volume_archive.main('restore')

        with tarfile.open(self.backup / 'binshao_brain_data.tar.gz') as archive:
            for member in archive:
                self.assertFalse(any(part in links for part in Path(member.name).parts), member.name)
        for name in links:
            self.assertFalse(os.path.lexists(self.restored / 'binshao_brain_data' / name), name)
        self.assertEqual((self.restored / 'binshao_brain_data' / 'record.txt').read_text('utf-8'),
                         'persistent brain evidence')
        self.assertEqual(secret.read_text('utf-8'), 'outside volume sensitive contents')


if __name__ == '__main__':
    unittest.main()
