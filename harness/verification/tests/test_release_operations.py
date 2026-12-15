"""Release lifecycle regressions without a Docker daemon or external calls."""
import copy
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness.tools.deployment import release


class ReleaseLifecycleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'harness' / 'tools' / 'deployment').mkdir(parents=True)
        (self.root / 'harness' / 'tools' / 'deployment' / 'volume_archive.py').write_text(
            '# helper fixture; never executed\n', encoding='utf-8')
        self.config = {
            'services': {'workbench': {'image': 'local/binshao-workbench:test'}},
            'volumes': {
                'brain_data': {'name': 'binshao_brain_data'},
                'gateway_data': {'name': 'binshao_gateway_data'},
                'runs': {'name': 'binshao_runs'},
            },
        }
        self.commands = []
        self.running = ['gateway', 'workbench']
        self.busy_volume = None
        self.stop_error = None
        self.helper = None
        self.workbench_image_id = 'sha256:' + 'a' * 64
        self.enterContext(patch.object(release, 'ROOT', self.root))
        self.enterContext(patch.object(release, 'doctor', return_value=self.config))
        self.enterContext(patch.object(release, 'locked_images', return_value={
            'workbench': {'id': self.workbench_image_id},
        }))
        self.enterContext(patch.object(release, 'run', side_effect=self.fake_run))

    def fake_run(self, args, **kwargs):
        args = list(args)
        self.commands.append(args)
        if args[:2] == ['docker', 'compose']:
            # Exercise the real compose wrapper as well as the archive lifecycle.
            command = args[args.index('--profile') + 2:]
            if command == ['ps', '--services', '--status', 'running']:
                return '\n'.join(self.running)
            if command == ['stop', 'workbench', 'gateway']:
                if self.stop_error is not None:
                    raise self.stop_error
                return ''
            if command and command[0] == 'start':
                return ''
        elif args[:3] in (['docker', 'image', 'inspect'], ['docker', 'volume', 'inspect'],
                          ['docker', 'volume', 'create']):
            return '[]'
        elif args[:4] == ['docker', 'ps', '-q', '--filter']:
            return 'orphan-task-container\n' if args[4] == 'volume=' + str(self.busy_volume) else ''
        elif args[:3] == ['docker', 'ps', '-aq']:
            return 'c' * 64 if self.helper else ''
        elif args[:2] == ['docker', 'create']:
            self.helper = {'Name': '/' + args[args.index('--name') + 1],
                           'Config': {'Labels': dict([args[args.index('--label') + 1].split('=', 1)])}}
            return 'c' * 64
        elif args[:2] == ['docker', 'start']:
            self.assertIn('input', kwargs)
            return ''
        elif args[:3] == ['docker', 'container', 'inspect']:
            if '--format' in args: return json.dumps({'Running': False, 'ExitCode': 0})
            return json.dumps([self.helper])
        elif args[:3] == ['docker', 'rm', '-f']:
            self.helper = None
            return ''
        raise AssertionError('Unexpected command: ' + repr(args))

    def compose_commands(self, operation):
        result = []
        for command in self.commands:
            if command[:2] == ['docker', 'compose']:
                arguments = command[command.index('--profile') + 2:]
                if arguments[0] == operation:
                    result.append(arguments)
        return result

    def helper_commands(self):
        return [command for command in self.commands if command[:2] == ['docker', 'create']]

    def test_partial_stop_failure_still_restarts_original_services(self):
        failure = subprocess.CalledProcessError(1, ['docker', 'compose', 'stop'])
        self.stop_error = failure

        with self.assertRaises(subprocess.CalledProcessError) as raised:
            release.archive('backup', self.root / 'backup')

        self.assertIs(raised.exception, failure)
        self.assertEqual(len(self.compose_commands('stop')), 1)
        restarted = self.compose_commands('start')
        self.assertEqual(len(restarted), 1)
        self.assertEqual(restarted[0][-2:], ['gateway', 'workbench'])
        self.assertNotIn('--no-deps', restarted[0])
        self.assertEqual(self.compose_commands('up'), [])
        self.assertEqual(self.helper_commands(), [])

    def test_build_only_service_never_triggers_an_implicit_start_of_every_service(self):
        self.running = ['champion-image']

        release.archive('backup', self.root / 'backup')

        self.assertEqual(self.compose_commands('up'), [])
        self.assertEqual(self.compose_commands('start'), [])
        self.assertEqual(len(self.helper_commands()), 1)
        command = self.helper_commands()[0]
        self.assertEqual(command[-3:], [self.workbench_image_id, '-', 'backup'])
        self.assertNotIn(self.config['services']['workbench']['image'], command)

    def test_image_identity_failure_refuses_archive_before_stopping_services_or_running_helper(self):
        for mode in ('backup', 'restore'):
            with self.subTest(mode=mode):
                destination = self.root / mode
                if mode == 'restore':
                    destination.mkdir()
                with (
                    patch.object(release, 'locked_images', side_effect=ValueError('locked image identity changed')),
                    self.assertRaisesRegex(ValueError, 'locked image identity changed'),
                ):
                    release.archive(mode, destination)

                self.assertEqual(self.commands, [])
                self.assertEqual(self.compose_commands('stop'), [])
                self.assertEqual(self.helper_commands(), [])
                if mode == 'backup':
                    self.assertFalse(destination.exists())

    def test_workbench_only_restart_does_not_start_its_stopped_dependency(self):
        self.running = ['workbench']

        release.archive('backup', self.root / 'backup')

        restarted = self.compose_commands('start')
        self.assertEqual(len(restarted), 1)
        self.assertNotIn('--no-deps', restarted[0])
        self.assertEqual(self.compose_commands('up'), [])
        self.assertEqual(restarted[0][-1], 'workbench')
        self.assertNotIn('gateway', restarted[0])
        self.assertNotIn('champion-image', restarted[0])

    def test_running_volume_user_blocks_backup_and_restore_before_helper(self):
        for mode in ('backup', 'restore'):
            with self.subTest(mode=mode):
                self.commands.clear()
                self.running = ['gateway', 'workbench'] if mode == 'backup' else []
                self.busy_volume = 'binshao_runs'
                destination = self.root / mode
                if mode == 'restore':
                    destination.mkdir()

                with self.assertRaisesRegex(ValueError, 'Volume still used by running containers'):
                    release.archive(mode, destination)

                self.assertEqual(self.helper_commands(), [])
                self.assertIn(['docker', 'ps', '-q', '--filter', 'volume=binshao_runs'], self.commands)
                self.assertEqual(len(self.compose_commands('start')), 1 if mode == 'backup' else 0)
                self.assertEqual(self.compose_commands('up'), [])

    def test_compose_project_and_config_identity_override_environment(self):
        with patch.dict(os.environ, {'COMPOSE_PROJECT_NAME': 'another-stack',
                                     'COMPOSE_FILE': 'another-compose.yaml'}), \
                patch.object(release, 'run', return_value='{}') as run:
            release.compose('config', '--format', 'json', capture=True)

        command = run.call_args.args[0]
        self.assertEqual(command[command.index('--project-name') + 1], 'binshao')
        self.assertEqual(command[command.index('--project-directory') + 1], str(self.root))
        self.assertEqual(command[command.index('-f') + 1], str(self.root / 'compose.yaml'))
        self.assertNotIn('another-stack', command)
        self.assertNotIn('another-compose.yaml', command)
        self.assertTrue(run.call_args.kwargs['capture'])

    def test_noncanonical_volume_configuration_is_rejected_without_stopping_services(self):
        config = copy.deepcopy(self.config)
        config['volumes']['brain_data']['name'] = 'another-stack_brain_data'
        with (
            patch.object(release, 'doctor', return_value=config),
            self.assertRaisesRegex(ValueError, 'canonical binshao volume names'),
        ):
            release.archive('backup', self.root / 'backup')

        self.assertEqual(self.commands, [])
        self.assertFalse((self.root / 'backup').exists())

    def test_secret_replace_failure_preserves_previous_value_and_removes_temporary_file(self):
        directory = self.root / 'secrets'
        directory.mkdir()
        secret = directory / 'solver_api_key.txt'
        secret.write_text('previous-secret', encoding='utf-8')
        candidates = []

        def fail_replace(source, destination):
            candidate = Path(source)
            candidates.append(candidate)
            self.assertEqual(candidate.parent, secret.parent)
            self.assertEqual(Path(destination), secret)
            self.assertEqual(candidate.read_text('utf-8'), 'replacement-secret')
            self.assertEqual(secret.read_text('utf-8'), 'previous-secret')
            raise OSError('simulated atomic replacement failure')

        with (
            patch.object(release.getpass, 'getpass', return_value='replacement-secret'),
            patch.object(release.os, 'replace', side_effect=fail_replace),
            self.assertRaisesRegex(OSError, 'simulated atomic replacement failure'),
        ):
            release.set_secret('solver_api_key')

        self.assertEqual(len(candidates), 1)
        self.assertFalse(candidates[0].exists())
        self.assertEqual(list(directory.iterdir()), [secret])
        self.assertEqual(secret.read_text('utf-8'), 'previous-secret')


if __name__ == '__main__':
    unittest.main()
