"""Immutable release identities and local lifecycle orchestration; no Docker daemon."""
import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness.tools.deployment import release


class ReleaseImageIdentityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = {'services': {
            name: {'image': 'registry.example/team/binshao-' + name + ':fixture'}
            for name in release.IMAGE_SERVICES
        }}
        self.metadata = {}
        for index, (name, reference) in enumerate(release.image_references(self.config).items(), 1):
            self.metadata[reference] = {'Id': 'sha256:' + str(index) * 64,
                'RepoDigests': [], 'Os': 'linux', 'Architecture': 'amd64'}
        self.commands = []
        self.compose_commands = []
        self.overrides = []
        self.compose_failure = None
        self.pull_failure = None
        self.after_push = None
        self.after_build = None
        self.active_helpers = False
        self.doctor = self.enterContext(patch.object(release, 'doctor', return_value=self.config))
        self.enterContext(patch.object(release, 'ROOT', self.root))
        self.enterContext(patch.object(release, 'run', side_effect=self.fake_run))
        self.enterContext(patch.object(release, 'compose', side_effect=self.fake_compose))
        self.enterContext(patch('builtins.print'))

    def fake_run(self, args, **kwargs):
        args = list(args)
        self.commands.append(args)
        if args == ['docker', 'ps', '-q', '--filter', 'label=' + release.HELPER_LABEL]:
            return 'c' * 64 if self.active_helpers else ''
        if args[:3] == ['docker', 'image', 'inspect']:
            return json.dumps([self.metadata[args[3]]])
        if args == ['docker', 'pull', release.SANDBOX_IMAGE]:
            if self.pull_failure is not None: raise self.pull_failure
            return ''
        if args == [sys.executable, str(self.root / 'harness' / 'tools' / 'deployment' / 'validate.py')]: return ''
        raise AssertionError('Unexpected command: ' + repr(args))

    def fake_compose(self, *args, **kwargs):
        self.compose_commands.append(args)
        if self.compose_failure is not None: raise self.compose_failure
        if kwargs.get('override') is not None:
            path = kwargs['override']
            self.overrides.append((path, json.loads(path.read_text('utf-8'))))
        if args[0] == 'push' and self.after_push is not None: self.after_push()
        if args[0] == 'build' and self.after_build is not None: self.after_build()
        return ''

    def invoke(self, command):
        with patch.object(sys, 'argv', ['release.py', command]): release.main()

    def make_lock(self):
        images = release.inspect_images(self.config)
        release.record_images(images, 'build')
        self.commands.clear()
        return images

    def lock(self):
        return json.loads((self.root / 'release-lock.json').read_text('utf-8'))

    def test_missing_old_or_malformed_lock_never_starts_or_publishes(self):
        images = self.make_lock()
        path = self.root / 'release-lock.json'
        cases = (None, '{broken', '[]', json.dumps({'images': images}),
                 json.dumps({'schema_version': release.LOCK_VERSION,
                             'images': {key: value for key, value in images.items() if key != 'sandbox'}}))
        for command in ('up', 'push'):
            for content in cases:
                with self.subTest(command=command, content=content):
                    if content is None: path.unlink(missing_ok=True)
                    else: path.write_text(content, 'utf-8')
                    self.compose_commands.clear()
                    with self.assertRaisesRegex(ValueError, '(?i)(lock|build or pull)'):
                        self.invoke(command)
                    self.assertEqual(self.compose_commands, [])

    def test_changed_tag_identity_is_refused_for_every_image_before_up_or_push(self):
        self.make_lock()
        for reference in self.metadata:
            original = self.metadata[reference]['Id']
            self.metadata[reference]['Id'] = 'sha256:' + 'a' * 64
            try:
                for command in ('up', 'push'):
                    with self.subTest(reference=reference, command=command):
                        self.compose_commands.clear()
                        with self.assertRaisesRegex(ValueError, 'identity changed'):
                            self.invoke(command)
                        self.assertEqual(self.compose_commands, [])
            finally:
                self.metadata[reference]['Id'] = original

    def test_reference_change_is_refused_even_when_image_id_is_identical(self):
        self.make_lock()
        old = self.config['services']['gateway']['image']
        self.config['services']['gateway']['image'] = 'registry.example/team/gateway:other-release'
        self.metadata[self.config['services']['gateway']['image']] = copy.deepcopy(self.metadata[old])
        with self.assertRaisesRegex(ValueError, 'identity changed: gateway'):
            self.invoke('up')
        self.assertEqual(self.compose_commands, [])

    def test_runtime_pins_service_and_future_job_images_and_disables_pull(self):
        images = self.make_lock()
        self.invoke('up')
        self.doctor.assert_called_once_with(require_keys=True)
        self.assertEqual(len(self.overrides), 1)
        path, override = self.overrides[0]
        self.assertFalse(path.exists(), 'Transient Compose overlay must be cleaned after startup')
        for name in release.IMAGE_SERVICES:
            self.assertEqual(override['services'][name]['image'], images[name]['id'])
            self.assertEqual(override['services'][name]['pull_policy'], 'never')
        environment = override['services']['gateway']['environment']
        self.assertEqual(environment['CHAMPION_IMAGE'], images['champion-image']['id'])
        self.assertEqual(environment['AOVS_SANDBOX_IMAGE'], images['sandbox']['id'])
        self.assertNotIn('environment', override['services']['workbench'])
        command = self.compose_commands[-1]
        self.assertEqual(command[command.index('--pull') + 1], 'never')
        self.assertIn('--force-recreate', command)
        self.assertIn('--no-build', command)

    def test_up_refuses_daemon_helper_left_after_previous_release_process_exited(self):
        self.make_lock()
        self.active_helpers = True
        with self.assertRaisesRegex(ValueError, 'Active archive helper'):
            self.invoke('up')
        self.assertEqual(self.compose_commands, [])

    def test_compose_overlay_is_explicit_after_base_file(self):
        with patch.object(release, 'compose', new=ORIGINAL_COMPOSE), patch.object(release, 'run', return_value='') as run:
            release.compose('up', '--no-build', override=Path('/temporary/locked.json'))
        command = run.call_args.args[0]
        configs = [command[index + 1] for index, arg in enumerate(command) if arg == '-f']
        self.assertEqual(configs, [str(self.root / 'compose.yaml'), str(Path('/temporary/locked.json'))])

    def test_build_and_pull_capture_four_images_without_configured_keys(self):
        for operation in ('build', 'pull'):
            with self.subTest(operation=operation):
                self.commands.clear()
                self.compose_commands.clear()
                self.doctor.reset_mock()
                self.invoke(operation)
                self.doctor.assert_called_once_with(require_keys=False)
                self.assertFalse((self.root / '.env').exists())
                self.assertFalse((self.root / 'secrets').exists())
                self.assertIn(['docker', 'pull', release.SANDBOX_IMAGE], self.commands)
                lock = self.lock()
                self.assertEqual(set(lock['images']), set(release.IMAGE_SERVICES) | {'sandbox'})
                self.assertEqual(lock['operation'], operation)
                self.assertEqual(lock['schema_version'], release.LOCK_VERSION)
                self.assertIs(lock['production_accepted'], False)
                if operation == 'build':
                    self.assertEqual(self.compose_commands[0], ('build', '--pull'))
                else:
                    self.assertEqual(self.compose_commands[0], ('pull', *release.IMAGE_SERVICES))

    def test_failed_build_or_sandbox_pull_preserves_previous_lock(self):
        self.make_lock()
        old = (self.root / 'release-lock.json').read_bytes()
        self.compose_failure = subprocess.CalledProcessError(1, ['docker', 'compose', 'build'])
        with self.assertRaises(subprocess.CalledProcessError): self.invoke('build')
        self.assertEqual((self.root / 'release-lock.json').read_bytes(), old)
        self.compose_failure = None
        self.pull_failure = subprocess.CalledProcessError(1, ['docker', 'pull'])
        with self.assertRaises(subprocess.CalledProcessError): self.invoke('pull')
        self.assertEqual((self.root / 'release-lock.json').read_bytes(), old)

    def test_wrong_platform_or_invalid_image_id_never_records_or_starts(self):
        self.make_lock()
        old = (self.root / 'release-lock.json').read_bytes()
        reference = self.config['services']['workbench']['image']
        for field, value in (('Architecture', 'arm64'), ('Os', 'windows'), ('Id', 'not-an-id')):
            original = self.metadata[reference][field]
            self.metadata[reference][field] = value
            try:
                for operation in ('up', 'build', 'pull'):
                    with self.subTest(field=field, operation=operation):
                        with self.assertRaises(ValueError): self.invoke(operation)
                        self.assertEqual((self.root / 'release-lock.json').read_bytes(), old)
            finally:
                self.metadata[reference][field] = original

    def test_push_verifies_before_and_after_and_only_updates_digest_metadata(self):
        original = self.make_lock()
        def add_digests():
            for reference, metadata in self.metadata.items():
                metadata['RepoDigests'] = [reference.split(':')[0] + '@sha256:' + 'b' * 64]
        self.after_push = add_digests
        self.invoke('push')
        self.assertEqual(self.compose_commands, [('push', *release.IMAGE_SERVICES)])
        self.assertEqual(len(self.commands), 8)
        for name in release.IMAGE_SERVICES:
            self.assertEqual(self.overrides[0][1]['services'][name]['image'], original[name]['reference'])
        for name, image in self.lock()['images'].items():
            self.assertEqual(image['id'], original[name]['id'])
            self.assertEqual(image['reference'], original[name]['reference'])
            self.assertTrue(image['digests'])
        self.assertIs(self.lock()['production_accepted'], False)

    def test_concurrent_retag_during_push_does_not_replace_verified_lock(self):
        self.make_lock()
        old = (self.root / 'release-lock.json').read_bytes()
        def retag():
            self.metadata[self.config['services']['gateway']['image']]['Id'] = 'sha256:' + 'b' * 64
        self.after_push = retag
        with self.assertRaisesRegex(ValueError, 'identity changed'):
            self.invoke('push')
        self.assertEqual((self.root / 'release-lock.json').read_bytes(), old)

    def test_concurrent_lock_replacement_cannot_redefine_the_images_being_pushed(self):
        self.make_lock()
        def replace_everything():
            self.metadata[self.config['services']['gateway']['image']]['Id'] = 'sha256:' + 'b' * 64
            release.record_images(release.inspect_images(self.config), 'build')
        self.after_push = replace_everything
        with self.assertRaisesRegex(ValueError, 'identity changed'):
            self.invoke('push')
        self.assertEqual(self.lock()['operation'], 'build')

    def test_default_local_repository_cannot_be_pushed_even_with_quoted_raw_env(self):
        reference = self.config['services']['workbench']['image']
        self.config['services']['workbench']['image'] = 'local/binshao-workbench:fixture'
        self.metadata[self.config['services']['workbench']['image']] = self.metadata.pop(reference)
        self.make_lock()
        (self.root / '.env').write_text('REGISTRY=""\n', 'utf-8')
        with self.assertRaisesRegex(ValueError, 'Set REGISTRY'):
            self.invoke('push')
        self.assertEqual(self.compose_commands, [])

    def test_atomic_lock_failure_retains_previous_identity(self):
        images = self.make_lock()
        old = (self.root / 'release-lock.json').read_bytes()
        with patch.object(release.os, 'replace', side_effect=OSError('disk fault')), \
                self.assertRaisesRegex(OSError, 'disk fault'):
            release.record_images(images, 'pull')
        self.assertEqual((self.root / 'release-lock.json').read_bytes(), old)
        self.assertEqual(list(self.root.glob('.release-lock-*')), [])


ORIGINAL_COMPOSE = release.compose

if __name__ == '__main__': unittest.main()
