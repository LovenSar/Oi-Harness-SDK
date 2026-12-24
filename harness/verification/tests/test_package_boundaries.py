"""Small delivery fixtures exercise boundaries without copying vendored archives."""
import contextlib
import io
import json
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from harness.tools import verify_package
from harness.tools.deployment import build_source_package as packaging


class PackageBoundaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.source = self.directory / 'source'
        self.source.mkdir()
        self.destination = self.directory / 'delivery'
        self.enterContext(patch.object(packaging, 'SOURCE', self.source))
        self.enterContext(patch('builtins.print'))
        self.enterContext(patch.object(packaging, 'ROOT_FILES', ['main.py', '.env.example', 'verify_package.py', 'pyproject.toml', 'LICENSE', 'README.md']))
        self.enterContext(patch.object(packaging, 'DIRECTORIES', ['harness/tools/deployment', 'harness/src/oi_core']))
        self.enterContext(patch.object(packaging, 'KB_DIRECTORIES', []))
        self.enterContext(patch.object(packaging, 'KB_FILES', []))
        self.enterContext(patch.object(packaging, 'VENDOR_FILES', ['tool.tgz']))
        for name in ('main.py', '.env.example', 'verify_package.py', 'pyproject.toml',
                     'LICENSE', 'README.md',
                     'harness/tools/deployment/validate.py', 'harness/src/oi_core/service.py', 'harness/tools/vendor/tool.tgz'):
            self.write(name)

    def write(self, name, content='fixture'):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')
        return path

    def verify(self, root):
        with patch.object(verify_package, 'ROOT', root):
            return verify_package.main()

    def test_complete_collection_copies_only_source_and_verifies_manifest(self):
        for name in ('secrets/api.txt', 'gateway.env', 'jobs.json', 'harness/tools/vendor/extra.tgz',
                     'harness/tools/deployment/.ruff_cache/cache', 'harness/tools/deployment/__pycache__/module.pyc',
                     'harness/tools/deployment/secrets/token', 'harness/src/oi_core/data/live.sqlite3',
                     'harness/src/oi_core/.env.production', 'harness/src/oi_core/private.key',
                     'harness/src/oi_core/state.db-wal', 'harness/src/oi_core/verification/results.json'):
            self.write(name, 'private-data')
        packaging.package(self.destination)
        self.assertEqual(self.verify(self.destination), 0)
        manifest = json.loads((self.destination / 'MANIFEST.json').read_text('utf-8'))['sha256']
        self.assertEqual(set(manifest), {'main.py', '.env.example', 'verify_package.py', 'pyproject.toml',
            'LICENSE', 'README.md', 'harness/tools/deployment/validate.py',
            'harness/src/oi_core/service.py', 'harness/tools/vendor/tool.tgz', 'DELIVERY.json'})
        self.assertFalse(any('private-data' in p.read_text('utf-8') for p in self.destination.rglob('*') if p.is_file()))

    def test_runtime_and_skill_files_are_packaged(self):
        self.write('harness/src/oi_core/state.py', 'runtime fixture')
        self.write('knowledge/skills/injection/SKILL.md', 'skill fixture')
        with patch.object(packaging, 'DIRECTORIES', ['harness/src/oi_core', 'knowledge/skills']):
            packaging.package(self.destination)
        self.assertTrue((self.destination / 'harness/src/oi_core/state.py').is_file())
        self.assertTrue((self.destination / 'knowledge/skills/injection/SKILL.md').is_file())
        self.assertEqual(self.verify(self.destination), 0)

    def test_generated_kb_artifacts_are_packaged_with_corpus(self):
        self.write('knowledge_local/corpus/solve/test.md', 'sanitized corpus fixture')
        self.write('knowledge_local/index/knowledge.sqlite', 'sqlite fixture')
        self.write('knowledge_local/manifest.json', '{}')
        with patch.object(packaging, 'KB_DIRECTORIES', ['knowledge_local/corpus']), \
                patch.object(packaging, 'KB_FILES', [
                    'knowledge_local/index/knowledge.sqlite',
                    'knowledge_local/manifest.json']):
            packaging.package(self.destination)
        self.assertTrue((self.destination / 'knowledge_local/corpus/solve/test.md').is_file())
        self.assertTrue((self.destination / 'knowledge_local/index/knowledge.sqlite').is_file())
        self.assertTrue((self.destination / 'knowledge_local/manifest.json').is_file())
        self.assertEqual(self.verify(self.destination), 0)

    def test_formal_source_and_requirements_exclude_generated_files_and_retired_backup(self):
        included = ('harness/verification/requirements-dev.txt',
                    'harness/verification/specs/Model.tla',
                    'harness/verification/specs/Model.cfg',
                    'harness/verification/lean/Model.lean')
        excluded = ('harness/verification/specs/states/current',
                    'harness/verification/specs/tools/tlc.jar',
                    'harness/verification/lean/.lake/build/compiled',
                    'harness/verification/lean/Model.olean',
                    'harness/verification/lean/Model.ilean',
                    'harness/src/oi_sdk.egg-info/PKG-INFO',
                    'backups/retired/compose.yaml',
                    'harness/legacy_apps/brain/deployment/profiles.json')
        for name in included + excluded:
            self.write(name)
        with patch.object(packaging, 'ROOT_FILES', packaging.ROOT_FILES + [included[0]]), \
                patch.object(packaging, 'DIRECTORIES', ['harness/verification/specs',
                                                        'harness/verification/lean',
                                                        'harness/src']):
            packaging.package(self.destination)
        for name in included:
            self.assertTrue((self.destination / name).is_file(), name)
        for name in excluded:
            self.assertFalse((self.destination / name).exists(), name)
        self.assertEqual(self.verify(self.destination), 0)

    def test_missing_required_input_fails_before_destination_exists(self):
        (self.source / 'README.md').unlink()
        with self.assertRaises(FileNotFoundError): packaging.package(self.destination)
        self.assertFalse(self.destination.exists())

    def test_actual_persistent_secret_names_runtime_trees_and_private_key_files_are_omitted(self):
        excluded = ('harness/tools/deployment/secrets.json', 'harness/src/oi_core/secrets.json', 'harness/src/oi_core/Secrets.JSON',
                    'harness/src/oi_core/config-transaction.json',
                    'harness/tools/deployment/runtime/private-settings.json', 'harness/src/oi_core/runtime/access.json',
                    'harness/tools/deployment/test-artifacts/token-response.json', 'harness/tools/deployment/client.pem',
                    'harness/src/oi_core/client.p12', 'harness/src/oi_core/client.pfx', 'harness/src/oi_core/CLIENT.PEM')
        for name in excluded: self.write(name, 'sensitive fixture')
        self.write('harness/tools/deployment/public-example.crt', 'public certificate fixture')
        packaging.package(self.destination)
        for name in excluded:
            with self.subTest(name=name): self.assertFalse((self.destination / name).exists())
        self.assertTrue((self.destination / 'harness/tools/deployment/public-example.crt').is_file())
        self.assertEqual(self.verify(self.destination), 0)

    def test_packaging_exclusions_do_not_create_new_manifest_verification_exemptions(self):
        packaging.package(self.destination)
        for name in ('secrets.json', 'runtime/private.json', 'harness/tools/deployment/secrets.json',
                     'harness/src/oi_core/config-transaction.json',
                     'harness/src/oi_core/runtime/access.json', 'harness/tools/deployment/client.pem', 'harness/src/oi_core/client.pfx'):
            with self.subTest(name=name):
                path = self.destination / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('unexpected sensitive file', encoding='utf-8')
                self.assertEqual(self.verify(self.destination), 1)
                path.unlink()
                self.assertEqual(self.verify(self.destination), 0)

    def test_local_docs_archives_are_excluded_from_packaging_and_verification(self):
        self.assertTrue(verify_package.ignored_verification_path(Path('docs/work/note.md')))
        self.assertTrue(verify_package.ignored_verification_path(Path('docs/archive/note.md')))
        self.assertTrue(packaging.omit(Path('docs/work/note.md')))
        self.assertTrue(packaging.omit(Path('docs/archive/note.md')))
        self.assertFalse(verify_package.ignored_verification_path(Path('docs/README.md')))
        for prefix in ('harness/docs/work', 'harness/docs/archive'):
            self.assertTrue(verify_package.ignored_verification_path(Path(prefix + '/note.md')))
            self.assertTrue(packaging.omit(Path(prefix + '/note.md')))
        self.assertFalse(verify_package.ignored_verification_path(Path('harness/docs/README.md')))

    def test_nested_env_log_and_database_files_are_excluded_from_verification(self) -> None:
        for name in ('competition/run/.env', 'harness/tools/run/.env.local',
                     'harness/verification/specs/run.log', 'state.db', 'nested/state.sqlite3',
                     'harness/src/oi_core/state.db-wal'):
            self.assertTrue(verify_package.ignored_verification_path(Path(name)), name)
        for name in ('.env.example', 'harness/src/oi_core/logging.py', 'docs/README.md'):
            self.assertFalse(verify_package.ignored_verification_path(Path(name)), name)

    def test_required_directory_or_file_with_wrong_type_fails_preflight(self):
        target = self.source / 'pyproject.toml'
        target.unlink()
        target.mkdir()
        with self.assertRaisesRegex(ValueError, 'Required file'): packaging.package(self.destination)
        self.assertFalse(self.destination.exists())

    def test_existing_destination_and_destination_within_source_are_never_modified(self):
        self.destination.mkdir()
        (self.destination / 'keep.txt').write_text('preserved', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'already exist'): packaging.package(self.destination)
        self.assertEqual((self.destination / 'keep.txt').read_text('utf-8'), 'preserved')
        with self.assertRaisesRegex(ValueError, 'separate'): packaging.package(self.source / 'new-package')
        self.assertFalse((self.source / 'new-package').exists())

    def test_symlinked_required_file_and_parent_are_rejected_without_reading_outside(self):
        outside = self.directory / 'outside'
        outside.mkdir()
        secret = outside / 'secret'
        secret.write_text('external sensitive bytes', encoding='utf-8')
        required = self.source / 'main.py'
        required.unlink()
        try: required.symlink_to(secret)
        except OSError as exc: self.skipTest('Host does not permit symlinks: ' + str(exc))
        with self.assertRaisesRegex(ValueError, 'Links'): packaging.package(self.destination)
        self.assertFalse(self.destination.exists())
        required.unlink()
        required.write_text('fixture', encoding='utf-8')
        # An ignored path cannot bypass the link check either.
        (self.source / 'harness/tools/deployment/secrets').symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'Links'): packaging.package(self.destination)
        self.assertFalse(self.destination.exists())

    def test_windows_reparse_parent_and_special_file_fail_before_copy(self):
        actual = Path.lstat
        cases = ((self.source / 'harness' / 'src', stat.S_IFDIR | 0o755, 0x400),
                 (self.source / 'harness/tools/deployment/validate.py', stat.S_IFIFO | 0o600, 0))
        for path, mode, attributes in cases:
            with self.subTest(path=path):
                def metadata(candidate, *args, path=path, mode=mode, attributes=attributes, **kwargs):
                    if candidate == path:
                        return SimpleNamespace(st_mode=mode, st_file_attributes=attributes)
                    return actual(candidate, *args, **kwargs)
                with patch.object(Path, 'lstat', metadata), self.assertRaises(ValueError):
                    packaging.package(self.destination)
                self.assertFalse(self.destination.exists())

    def test_source_replacement_after_preflight_is_rejected_before_copying_bytes(self):
        collection = packaging.collect()
        path = self.source / 'main.py'
        path.write_text('replacement content must not be copied', encoding='utf-8')
        with patch.object(packaging, 'collect', return_value=collection), \
                self.assertRaisesRegex(ValueError, 'File changed'):
            packaging.package(self.destination)
        self.assertFalse((self.destination / 'MANIFEST.json').exists())
        self.assertFalse((self.destination / 'main.py').exists())

    def test_nested_runtime_named_directory_is_checked_but_root_runtime_is_allowed(self):
        packaging.package(self.destination)
        (self.destination / 'secrets').mkdir()
        (self.destination / 'secrets/api').write_text('runtime-secret', encoding='utf-8')
        (self.destination / '.env').write_text('runtime-settings', encoding='utf-8')
        self.assertEqual(self.verify(self.destination), 0)
        nested = self.destination / 'harness/tools/vendor/secrets'
        nested.mkdir()
        (nested / 'api').write_text('unexpected secret', encoding='utf-8')
        self.assertEqual(self.verify(self.destination), 1)

    def test_manifest_schema_digest_paths_and_duplicate_keys_are_rejected(self):
        packaging.package(self.destination)
        manifest_path = self.destination / 'MANIFEST.json'
        original = manifest_path.read_text('utf-8')
        invalid = [json.dumps({'schema': 999, 'sha256': {}}), json.dumps({'schema': True, 'sha256': {}}),
                   '{"schema":1,"sha256":{},"sha256":{}}', json.dumps({'schema': 1, 'sha256': []})]
        for name in ('../outside', '/absolute', './main.py', 'nested\\file', 'x//y', '.', '.env'):
            invalid.append(json.dumps({'schema': 1, 'sha256': {name: 'a' * 64}}))
        invalid.append(json.dumps({'schema': 1, 'sha256': {'main.py': 'invalid'}}))
        for document in invalid:
            with self.subTest(document=document), contextlib.redirect_stderr(io.StringIO()):
                manifest_path.write_text(document, encoding='utf-8')
                self.assertEqual(self.verify(self.destination), 1)
        manifest_path.write_text(original, encoding='utf-8')
        self.assertEqual(self.verify(self.destination), 0)

    def test_verifier_rejects_reparse_or_special_entries_before_hashing_or_descending(self):
        packaging.package(self.destination)
        actual = Path.lstat
        for path, mode, attributes in ((self.destination / 'harness/tools/vendor', stat.S_IFDIR | 0o755, 0x400),
                                       (self.destination / 'main.py', stat.S_IFIFO | 0o600, 0)):
            with self.subTest(path=path):
                def metadata(candidate, *args, path=path, mode=mode, attributes=attributes, **kwargs):
                    if candidate == path:
                        return SimpleNamespace(st_mode=mode, st_file_attributes=attributes)
                    return actual(candidate, *args, **kwargs)
                with patch.object(Path, 'lstat', metadata), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(self.verify(self.destination), 1)


if __name__ == '__main__': unittest.main()
