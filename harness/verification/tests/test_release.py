import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from harness.tools.deployment import release, volume_archive


class ReleaseOperationsTests(unittest.TestCase):
    def test_initialization_preserves_existing_secrets(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            (root/'.env.example').write_text('VERSION=test\n')
            with patch.object(release,'ROOT',root):
                release.initialize()
                token=(root/'secrets/gateway_token.txt').read_text()
                release.initialize()
            self.assertGreaterEqual(len(token),32)
            self.assertEqual(token,(root/'secrets/gateway_token.txt').read_text())

    def test_volume_roundtrip_pauses_restored_automation_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);volumes=root/'volumes';backup=root/'backup';backup.mkdir()
            for name in volume_archive.VOLUMES:(volumes/name).mkdir(parents=True)
            (volumes/'binshao_brain_data'/'record.txt').write_text('saved evidence')
            (volumes/'binshao_gateway_data'/'jobs.json').write_text(json.dumps({'job-x':{'state':'queued'}}))
            with patch.multiple(volume_archive,ROOT=volumes,BACKUP=backup):volume_archive.main('backup')
            restored=root/'restored'
            for name in volume_archive.VOLUMES:(restored/name).mkdir(parents=True)
            with patch.multiple(volume_archive,ROOT=restored,BACKUP=backup), patch.object(volume_archive.os,'chown',create=True):
                volume_archive.main('restore')
                self.assertEqual((restored/'binshao_brain_data'/'record.txt').read_text(),'saved evidence')
                self.assertTrue((restored/'binshao_brain_data'/'RESTORE_REQUIRES_REVIEW.json').exists())
                jobs=json.loads((restored/'binshao_gateway_data'/'jobs.json').read_text())
                self.assertEqual(jobs['job-x']['state'],'interrupted')
                with self.assertRaises(ValueError):volume_archive.main('restore')

    def test_bad_archive_checksum_is_rejected_before_any_restore(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);volumes=root/'volumes';backup=root/'backup';backup.mkdir()
            for name in volume_archive.VOLUMES:(volumes/name).mkdir(parents=True)
            with patch.multiple(volume_archive,ROOT=volumes,BACKUP=backup):volume_archive.main('backup')
            (backup/'binshao_runs.tar.gz').write_bytes(b'corrupt')
            with patch.multiple(volume_archive,ROOT=volumes,BACKUP=backup):
                with self.assertRaises(ValueError):volume_archive.main('restore')
            self.assertTrue(all(not list((volumes/name).iterdir()) for name in volume_archive.VOLUMES))
