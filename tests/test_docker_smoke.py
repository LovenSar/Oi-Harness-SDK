"""Docker smoke orchestration regressions; no daemon or external connections."""
import copy
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from deployment import docker_smoke


class SmokeIsolationTests(unittest.TestCase):
    project = 'binshao-smoke-012345abcdef'

    def base_config(self):
        service = {'image': 'local/test:latest', 'build': '.', 'container_name': 'production',
                   'profiles': ['build'], 'restart': 'unless-stopped', 'ports': ['8765:8765'],
                   'volumes': [{'source': 'production-data', 'target': '/data'}],
                   'environment': {'CHAMPION_IMAGE': 'local/champion:test'}}
        return {
            'name': 'binshao',
            'services': {name: copy.deepcopy(service) for name in ('gateway', 'workbench', 'fixture', 'champion-image')},
            'volumes': {'runs': {'name': 'binshao_runs'}},
            'networks': {'agents': {'name': 'binshao_agents'}},
            'secrets': {name: {'file': '/production/' + name} for name in docker_smoke.SECRET_NAMES},
        }

    def test_generated_stack_is_independent_of_production_resources(self):
        base = self.base_config()
        original = copy.deepcopy(base)
        config = docker_smoke.isolated_config(base, self.project, Path('/temporary-fixture'))

        self.assertEqual(base, original)
        self.assertEqual(set(config['services']), {'gateway', 'workbench', 'fixture'})
        for service in config['services'].values():
            self.assertNotIn('build', service)
            self.assertNotIn('container_name', service)
            self.assertNotIn('profiles', service)
            self.assertNotIn('ports', service)
            self.assertEqual(service['pull_policy'], 'never')
            self.assertEqual(service['restart'], 'no')
        for name, volume in config['volumes'].items():
            self.assertEqual(volume, {'name': self.project + '_' + name})
        for network in config['networks'].values():
            self.assertTrue(network['internal'])
            self.assertTrue(network['name'].startswith(self.project + '_'))
        for secret in config['secrets'].values():
            self.assertEqual(Path(secret['file']).parent, Path('/temporary-fixture'))
        gateway = config['services']['gateway']
        env = gateway['environment']
        self.assertEqual(env['CORTEX_STACK_ID'], self.project)
        self.assertEqual(env['CORTEX_RUNS_VOLUME'], self.project + '_runs')
        self.assertEqual(env['CORTEX_DOCKER_NETWORK'], self.project + '_agents')
        self.assertEqual(env['CORTEX_PLATFORM_URL'], 'http://fixture:8080')
        self.assertEqual(env['LLM_BASE_URL'], 'http://fixture:8080/v1')
        self.assertEqual([v['source'] for v in gateway['volumes'] if v['type'] == 'volume'], ['gateway_data', 'runs'])
        self.assertEqual(config['services']['workbench']['environment']['AOVS_CTFY_BASE_URL'], 'http://fixture:8080')

    def test_cleanup_scope_cannot_be_production_or_arbitrary_project(self):
        for project in ('binshao', 'binshao-smoke-', 'binshao-smoke-012345abcdef more'):
            with self.subTest(project=project):
                with self.assertRaisesRegex(RuntimeError, 'project identity'):
                    docker_smoke.SmokeStack(project, Path('fixture.json'))
                with self.assertRaisesRegex(RuntimeError, 'project identity'):
                    docker_smoke.isolated_config(self.base_config(), project, Path('/tmp'))

    def test_compose_uses_explicit_project_and_config(self):
        config = Path('isolated.json')
        stack = docker_smoke.SmokeStack(self.project, config)
        with patch.dict(os.environ, {'COMPOSE_PROJECT_NAME': 'binshao', 'COMPOSE_FILE': 'production.yaml'}), \
                patch.object(docker_smoke, 'run', return_value='') as run:
            stack.compose('down', '--volumes')
        command = run.call_args.args[0]
        self.assertEqual(command[command.index('--project-name') + 1], self.project)
        self.assertEqual(command[command.index('-f') + 1], str(config))

    def test_startup_failure_still_cleans_up_and_preserves_primary_failure(self):
        stack = Mock()
        failure = subprocess.CalledProcessError(1, ['docker', 'compose', 'up'])
        stack.compose.side_effect = failure
        stack.finish.side_effect = RuntimeError('cleanup failure')
        with self.assertRaises(subprocess.CalledProcessError) as raised:
            docker_smoke.exercise(stack)
        self.assertIs(raised.exception, failure)
        stack.finish.assert_called_once_with()
        self.assertIn('cleanup failure', '\n'.join(failure.__notes__))

    def test_fixture_execution_restart_and_final_cleanup(self):
        stack = Mock()
        stack.gateway.side_effect = [
            {'exit_code': 0, 'output': 'ISOLATION_OK'},
            {'job_id': 'fixture-job'},
            {'state': 'done', 'result': {'verification_source': 'launcher_platform'}},
            {'state': 'done'},
        ]
        with patch.object(docker_smoke, 'restore_roundtrip') as restore, patch('builtins.print'):
            docker_smoke.exercise(stack)
        restore.assert_called_once_with(stack, 'fixture-job')
        payload = stack.gateway.call_args_list[0].args[1]['code']
        self.assertNotIn('1.1.1.1', payload)
        self.assertNotIn('assert ', payload)
        self.assertIn('/sys/class/net', payload)
        self.assertIn((('restart', 'gateway'), {}), [(call.args, call.kwargs) for call in stack.compose.call_args_list])
        stack.finish.assert_called_once_with()

    def test_log_directory_failure_does_not_skip_scoped_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # This prevents mkdir without changing permissions or relying on host ACLs.
            (root / 'verification').write_text('cannot be a log directory', encoding='utf-8')
            stack = docker_smoke.SmokeStack(self.project, root / 'compose.json')
            with patch.object(docker_smoke, 'ROOT', root), \
                    patch.object(stack, 'compose', return_value='') as compose, \
                    patch.object(docker_smoke, 'run', return_value='abcdef123456\n') as run:
                with self.assertRaisesRegex(RuntimeError, 'log collection'):
                    stack.finish()
            self.assertEqual(compose.call_args_list[0].args, ('stop', 'workbench', 'gateway', 'fixture'))
            self.assertEqual(compose.call_args_list[1].args, ('rm', '-f', '-s', 'workbench', 'gateway', 'fixture'))
            self.assertEqual(compose.call_args_list[-1].args, ('down', '--volumes', '--remove-orphans'))
            self.assertEqual(run.call_args_list[0].args[0],
                             ['docker', 'ps', '-aq', '--filter', 'label=aovs.stack=' + self.project])
            self.assertEqual(run.call_args_list[1].args[0], ['docker', 'rm', '-f', 'abcdef123456'])

    def test_partial_service_stop_forces_service_removal_before_worker_sweep(self):
        calls = []
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stack = docker_smoke.SmokeStack(self.project, root / 'compose.json')
            def compose(*args, **kwargs):
                calls.append(args)
                if args[0] == 'stop': raise subprocess.CalledProcessError(1, args)
                return 'fixture log'
            def run(args, **kwargs):
                calls.append(tuple(args))
                return ''
            with patch.object(docker_smoke, 'ROOT', root), patch.object(stack, 'compose', side_effect=compose), \
                    patch.object(docker_smoke, 'run', side_effect=run):
                with self.assertRaisesRegex(RuntimeError, 'stop:'):
                    stack.finish()
            remove_at = next(i for i, call in enumerate(calls) if call[:3] == ('rm', '-f', '-s'))
            sweep_at = next(i for i, call in enumerate(calls) if call[:3] == ('docker', 'ps', '-aq'))
            self.assertLess(remove_at, sweep_at)
            self.assertEqual(calls[-1], ('down', '--volumes', '--remove-orphans'))

    def test_unknown_container_output_does_not_reach_destructive_command(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stack = docker_smoke.SmokeStack(self.project, root / 'compose.json')
            with patch.object(docker_smoke, 'ROOT', root), patch.object(stack, 'compose', return_value='') as compose, \
                    patch.object(docker_smoke, 'run', return_value='--all') as run:
                with self.assertRaisesRegex(RuntimeError, 'Invalid Docker container ID'):
                    stack.finish()
            self.assertEqual(run.call_count, 1)
            self.assertEqual(compose.call_args_list[-1].args, ('down', '--volumes', '--remove-orphans'))

    def test_bundled_nuclei_check_has_no_network_and_is_scoped_for_cleanup(self):
        stack = Mock(project=self.project)
        stack.gateway.side_effect = RuntimeError('stop after image probe')
        with patch.object(docker_smoke, 'run', return_value='/opt/nuclei-templates/http/exposures/configs/git-config.yaml') as run:
            with self.assertRaisesRegex(RuntimeError, 'stop after image probe'):
                docker_smoke.exercise(stack, 'local/champion:test')
        command = run.call_args.args[0]
        self.assertIn('--network=none', command)
        self.assertIn('aovs.stack=' + self.project, command)
        self.assertIn('--pull=never', command)
        self.assertIn('-duc', command)
        self.assertEqual(run.call_args.kwargs['timeout'], 120)
        stack.finish.assert_called_once_with()


class ImageAcceptanceTests(unittest.TestCase):
    def base_config(self):
        config = SmokeIsolationTests().base_config()
        for role in docker_smoke.IMAGE_SERVICES:
            config['services'][role]['image'] = 'local/' + role + ':candidate'
        config['services']['fixture']['image'] = docker_smoke.SANDBOX_IMAGE
        return config

    def inspect(self, reference):
        roles = {role: 'local/' + role + ':candidate' for role in docker_smoke.IMAGE_SERVICES}
        roles['sandbox'] = docker_smoke.SANDBOX_IMAGE
        number = list(roles.values()).index(reference) + 1
        return {'Id': 'sha256:' + str(number) * 64, 'Os': 'linux', 'Architecture': 'amd64'}

    def test_all_service_and_spawned_images_stay_pinned_after_tag_drift_and_restore(self):
        base = self.base_config()
        original = copy.deepcopy(base)
        with patch.object(docker_smoke, 'run', side_effect=lambda args, **kw: json.dumps([self.inspect(args[-1])])) as run:
            pinned, images = docker_smoke.pin_images(base)
        self.assertEqual(base, original)
        self.assertEqual(run.call_count, 4)  # sandbox and fixture share one inspected image
        for role in docker_smoke.IMAGE_SERVICES:
            self.assertEqual(pinned['services'][role]['image'], images[role]['id'])
        self.assertEqual(pinned['services']['fixture']['image'], images['sandbox']['id'])
        self.assertEqual(pinned['services']['gateway']['environment']['CHAMPION_IMAGE'], images['champion-image']['id'])
        self.assertEqual(pinned['services']['gateway']['environment']['AOVS_SANDBOX_IMAGE'], images['sandbox']['id'])
        # A later tag mapping has no role in construction of either stack.
        with patch.object(docker_smoke, 'run', side_effect=AssertionError('tag re-resolved')):
            first = docker_smoke.isolated_config(pinned, SmokeIsolationTests.project, Path('/fixture'))
            restored = docker_smoke.isolated_config(first, 'binshao-smoke-abcdef012345', Path('/fixture'))
        for role in ('workbench', 'gateway', 'fixture'):
            self.assertEqual(first['services'][role]['image'], restored['services'][role]['image'])
            self.assertRegex(restored['services'][role]['image'], r'^sha256:[a-f0-9]{64}$')
        self.assertEqual(restored['services']['gateway']['environment']['AOVS_SANDBOX_IMAGE'], images['sandbox']['id'])

    def test_invalid_image_os_architecture_or_id_is_rejected(self):
        for changes in ({'Os': 'windows'}, {'Architecture': 'arm64'}, {'Id': 'short-id'}):
            image = {**self.inspect('local/workbench:candidate'), **changes}
            with self.subTest(changes=changes), patch.object(docker_smoke, 'run', return_value=json.dumps([image])):
                with self.assertRaises(RuntimeError): docker_smoke.pin_images(self.base_config())

    def test_main_records_exact_images_and_all_checks_without_secrets(self):
        report, captured = self.run_main()
        self.assertEqual(report['status'], 'passed')
        self.assertFalse(report['production_accepted'])
        self.assertTrue(report['started_utc'])
        self.assertTrue(report['finished_utc'])
        self.assertEqual(set(report['images']), {*docker_smoke.IMAGE_SERVICES, 'sandbox', 'fixture'})
        self.assertTrue(all(check['status'] == 'passed' for check in report['checks'].values()))
        self.assertEqual(captured['services']['gateway']['image'], report['images']['gateway']['id'])
        self.assertEqual(captured['services']['gateway']['environment']['CHAMPION_IMAGE'], report['images']['champion-image']['id'])
        self.assertNotIn('DO_NOT_RECORD_SECRET', json.dumps(report))
        self.assertNotIn('secrets', report)

    def test_cleanup_failure_is_failed_report_even_when_all_functional_checks_pass(self):
        report, _ = self.run_main(cleanup_failure=RuntimeError('DO_NOT_RECORD_SECRET cleanup failure'))
        self.assertEqual(report['status'], 'failed')
        self.assertEqual(report['checks']['source_resource_cleanup']['status'], 'failed')
        self.assertEqual(report['checks']['backup_restore_no_replay_and_cleanup']['status'], 'passed')
        self.assertEqual(report['checks']['isolated_docker_acceptance']['status'], 'failed')
        self.assertEqual(report['error_type'], 'RuntimeError')
        self.assertNotIn('DO_NOT_RECORD_SECRET', json.dumps(report))
        self.assertFalse(report['production_accepted'])

    def test_inspection_failure_records_partial_identity_and_unrun_checks(self):
        report, captured = self.run_main(inspect_failure=True)
        self.assertEqual(report['status'], 'failed')
        self.assertEqual(report['checks']['image_identity']['status'], 'failed')
        self.assertEqual(report['checks']['isolated_docker_acceptance']['status'], 'not_run')
        self.assertEqual(set(report['images']), {'workbench'})
        self.assertFalse(captured)
        self.assertFalse(report['production_accepted'])

    def test_unfinished_checks_can_never_be_finalized_as_passed(self):
        with tempfile.TemporaryDirectory() as td:
            report = docker_smoke.AcceptanceReport(Path(td) / 'report.json', SmokeIsolationTests.project)
            with docker_smoke.acceptance_check(report, 'preflight'): pass
            report.finish()
            self.assertEqual(report.data['status'], 'failed')

    def run_main(self, cleanup_failure=None, inspect_failure=False):
        config = self.base_config()
        captured = {}
        stack = Mock(project=SmokeIsolationTests.project)
        stack.gateway.side_effect = [
            {'exit_code': 0, 'output': 'ISOLATION_OK'}, {'job_id': 'job-test'},
            {'state': 'done', 'result': {'verification_source': 'launcher_platform'}}, {'state': 'done'}]
        if cleanup_failure: stack.finish.side_effect = cleanup_failure
        def construct(project, path):
            captured.update(json.loads(path.read_text('utf-8')))
            return stack
        def run(args, **kwargs):
            if args[:3] == ['docker', 'image', 'inspect']:
                if inspect_failure and args[-1] == 'local/gateway:candidate':
                    raise RuntimeError('DO_NOT_RECORD_SECRET inspection failed')
                return json.dumps([self.inspect(args[-1])])
            if args[:2] == ['docker', 'compose']: return json.dumps(config)
            if args[:2] == ['docker', 'run']: return '/opt/nuclei-templates/http/exposures/configs/git-config.yaml'
            raise AssertionError(args)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with patch.object(docker_smoke, 'ROOT', root), \
                    patch.dict(os.environ, {'BINSHAO_DISPOSABLE_TEST_HOST': '1'}), \
                    patch.object(docker_smoke, 'run', side_effect=run), \
                    patch.object(docker_smoke, 'SmokeStack', side_effect=construct), \
                    patch.object(docker_smoke, 'restore_roundtrip'), \
                    patch.object(docker_smoke.secrets, 'token_urlsafe', return_value='DO_NOT_RECORD_SECRET'), \
                    patch('builtins.print') as printing:
                if cleanup_failure or inspect_failure:
                    with self.assertRaises(RuntimeError): docker_smoke.main()
                    printing.assert_not_called()
                else: docker_smoke.main()
            report = json.loads((root / 'verification/docker-acceptance.json').read_text('utf-8'))
        return report, captured


class RestoreSmokeTests(unittest.TestCase):
    project = SmokeIsolationTests.project

    def make_stack(self, root):
        base = SmokeIsolationTests().base_config()
        config = docker_smoke.isolated_config(base, self.project, root)
        path = root / 'compose.json'
        path.write_text(json.dumps(config), encoding='utf-8')
        return docker_smoke.SmokeStack(self.project, path)

    def test_archive_helper_mounts_only_own_volumes_with_production_internal_names(self):
        with tempfile.TemporaryDirectory() as td:
            stack = self.make_stack(Path(td))
            with patch.object(docker_smoke, 'run', return_value='') as run:
                stack.volume_helper('archive-code', ('backup',), backup=Path(td) / 'backup', mode='backup')
            command = run.call_args.args[0]
            for key in docker_smoke.VOLUME_KEYS:
                self.assertIn('type=volume,source=' + self.project + '_' + key
                              + ',target=/volumes/binshao_' + key + ',readonly', command)
            self.assertIn('--network=none', command)
            self.assertIn('aovs.stack=' + self.project, command)
            self.assertEqual(run.call_args.kwargs['input'], 'archive-code')
            self.assertEqual(command[-3:], ['local/test:latest', '-', 'backup'])
            self.assertEqual(run.call_args.kwargs['timeout'], 300)
            with patch.object(docker_smoke, 'run', return_value='') as run:
                stack.volume_helper('archive-code', ('restore',), backup=Path(td) / 'backup',
                                    mode='restore', writable=True)
            command = run.call_args.args[0]
            self.assertIn('type=bind,source=' + str(Path(td) / 'backup') + ',target=/backup,readonly', command)
            self.assertIn('type=volume,source=' + self.project + '_brain_data,target=/volumes/binshao_brain_data', command)

    def test_altered_volume_identity_is_rejected_before_any_docker_command(self):
        with tempfile.TemporaryDirectory() as td:
            stack = self.make_stack(Path(td))
            config = json.loads(stack.config_path.read_text('utf-8'))
            config['volumes']['runs']['name'] = 'binshao_runs'
            stack.config_path.write_text(json.dumps(config), encoding='utf-8')
            with patch.object(docker_smoke, 'run') as run:
                with self.assertRaisesRegex(RuntimeError, 'outside isolated'):
                    stack.volume_helper('code')
            run.assert_not_called()

    def test_live_volume_blocks_backup_before_seed_or_archive(self):
        with tempfile.TemporaryDirectory() as td:
            stack = self.make_stack(Path(td))
            with patch.object(stack, 'compose') as compose, patch.object(docker_smoke, 'run', return_value='abcdef123456'):
                with self.assertRaisesRegex(RuntimeError, 'running writer'):
                    docker_smoke.restore_roundtrip(stack, 'done-job')
            self.assertEqual([call.args for call in compose.call_args_list], [('stop', 'workbench', 'gateway')])

    def test_restore_roundtrip_uses_production_script_new_volumes_and_final_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            stack = self.make_stack(Path(td))
            restored = Mock(spec=docker_smoke.SmokeStack, project='binshao-smoke-abcdef012345')
            restored.volume_names.return_value = {key: restored.project + '_' + key for key in docker_smoke.VOLUME_KEYS}
            restored.volume_helper.return_value = 'RESTORE_INSPECTION_OK'
            restored.gateway.side_effect = [{'ok': True}, {'state': 'done'}, {'state': 'failed'}]
            source_responses = [None, '{"project_id":"P1","source_id":"S1","mission_id":"M1"}',
                                '{"pending_job_id":"job-restore-pending","pending_intent_id":2}']
            inspected = {}
            def finish():
                path = constructor.call_args.args[1]
                inspected.update(json.loads(path.read_text('utf-8')))
            restored.finish.side_effect = finish
            with patch.object(stack, 'compose', side_effect=source_responses) as compose, \
                    patch.object(stack, 'assert_volumes_idle') as idle, \
                    patch.object(stack, 'volume_helper', return_value='') as backup, \
                    patch.object(docker_smoke, 'SmokeStack', return_value=restored) as constructor, \
                    patch.object(docker_smoke.secrets, 'token_hex', return_value='abcdef012345'), \
                    patch.object(docker_smoke, 'run', return_value='') as run, \
                    patch.object(docker_smoke.time, 'sleep'):
                docker_smoke.restore_roundtrip(stack, 'done-job')
            self.assertFalse(constructor.call_args.args[1].exists())
            self.assertEqual(inspected['name'], restored.project)
            self.assertEqual(inspected['secrets']['gateway_token']['file'], str(Path(td) / 'gateway_token.txt'))
            self.assertEqual(idle.call_count, 2)
            self.assertEqual(compose.call_args_list[0].args, ('stop', 'workbench', 'gateway'))
            archive_code = (docker_smoke.ROOT / 'deployment/volume_archive.py').read_text('utf-8')
            self.assertEqual(backup.call_args.args, (archive_code, ('backup',)))
            self.assertEqual(restored.volume_helper.call_args_list[0].args, (archive_code, ('restore',)))
            self.assertTrue(restored.volume_helper.call_args_list[0].kwargs['writable'])
            created = [call.args[0][-1] for call in run.call_args_list if call.args[0][:3] == ['docker', 'volume', 'create']]
            self.assertEqual(created, list(restored.volume_names.return_value.values()))
            self.assertEqual(restored.volume_helper.call_count, 3)
            self.assertEqual(restored.assert_volumes_idle.call_count, 2)
            restored.finish.assert_called_once_with()

    def test_restore_helper_failure_still_cleans_second_stack_and_preserves_error(self):
        with tempfile.TemporaryDirectory() as td:
            stack = self.make_stack(Path(td))
            restored = Mock(spec=docker_smoke.SmokeStack, project='binshao-smoke-abcdef012345')
            restored.volume_names.return_value = {key: restored.project + '_' + key for key in docker_smoke.VOLUME_KEYS}
            failure = RuntimeError('restore failed')
            restored.volume_helper.side_effect = failure
            restored.finish.side_effect = RuntimeError('cleanup failed')
            with patch.object(stack, 'compose', side_effect=[None, '{}', '{}']), \
                    patch.object(stack, 'assert_volumes_idle'), patch.object(stack, 'volume_helper'), \
                    patch.object(docker_smoke, 'SmokeStack', return_value=restored), \
                    patch.object(docker_smoke.secrets, 'token_hex', return_value='abcdef012345'), \
                    patch.object(docker_smoke, 'run', return_value=''):
                with self.assertRaisesRegex(RuntimeError, 'restore failed') as raised:
                    docker_smoke.restore_roundtrip(stack, 'done-job')
            self.assertIs(raised.exception, failure)
            self.assertIn('cleanup failed', '\n'.join(failure.__notes__))
            restored.finish.assert_called_once_with()

    def test_existing_restore_volume_collision_is_not_deleted(self):
        with tempfile.TemporaryDirectory() as td:
            stack = self.make_stack(Path(td))
            restored = Mock(spec=docker_smoke.SmokeStack)
            with patch.object(stack, 'compose', side_effect=[None, '{}', '{}']), \
                    patch.object(stack, 'assert_volumes_idle'), \
                    patch.object(stack, 'volume_helper') as backup, \
                    patch.object(docker_smoke, 'SmokeStack', return_value=restored), \
                    patch.object(docker_smoke.secrets, 'token_hex', return_value='abcdef012345'), \
                    patch.object(docker_smoke, 'run', return_value='binshao-smoke-abcdef012345_runs'):
                with self.assertRaisesRegex(RuntimeError, 'volumes already exist'):
                    docker_smoke.restore_roundtrip(stack, 'done-job')
            backup.assert_not_called()
            restored.finish.assert_not_called()

    def test_fixture_programs_and_inspector_cover_real_local_archive_and_recovery(self):
        # This validates the exact helper programs against real databases/archives;
        # Docker mount/ownership behavior still belongs to the opt-in Docker run.
        from collections import deque
        import gateway
        from cortex import Cortex
        from deployment import volume_archive
        from runtime_support import atomic_json

        def program(code, *arguments):
            output = io.StringIO()
            with patch.object(sys, 'argv', ['smoke-fixture', *map(str, arguments)]), \
                    patch.object(sys, 'path', [str(docker_smoke.ROOT / 'brain'), *sys.path]), \
                    contextlib.redirect_stdout(output):
                exec(compile(code, '<docker-smoke-fixture>', 'exec'), {'__name__': '__main__'})
            return output.getvalue()

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source, restored, backup = root / 'source', root / 'restored', root / 'backup'
            backup.mkdir()
            for volume_root in (source, restored):
                for name in volume_archive.VOLUMES:
                    (volume_root / name).mkdir(parents=True)
            expected = {'completed_job_id': 'job-completed'}
            expected.update(json.loads(program(docker_smoke.BRAIN_RESTORE_SEED, source / 'binshao_brain_data')))
            state, runs = source / 'binshao_gateway_data', source / 'binshao_runs'
            cx = Cortex(str(state / 'cortex.db'))
            try:
                iid = cx.open_intent('SMOKE-COMPLETED', 0, 20, 'version')
                cx.claim(iid)
                cx.complete(iid, {'solved': True}, 1)
                cx.add_fact('SMOKE-COMPLETED', 'flag_submitted', {'correct': True}, 'platform')
            finally: cx.close()
            result = {'verification_source': 'launcher_platform'}
            completed = {'id': 'job-completed', 'challenge_id': 'SMOKE-COMPLETED', 'state': 'done',
                         'intent_id': iid, 'tier': 0, 'timeout': 300, 'meta': {}, 'result': result}
            atomic_json(state / 'jobs.json', {'job-completed': completed})
            atomic_json(runs / '.verified/job-completed.json', result)
            expected.update(json.loads(program(docker_smoke.GATEWAY_RESTORE_SEED, state, runs, 'job-completed')))
            # Production uses /runs in both containers; the local fixture uses temp roots.
            jobs = json.loads((state / 'jobs.json').read_text('utf-8'))
            jobs['job-restore-pending']['run_dir'] = str(restored / 'binshao_runs/RESTORE-PENDING/job-restore-pending')
            atomic_json(state / 'jobs.json', jobs)
            with patch.object(volume_archive, 'BACKUP', backup), patch.object(volume_archive.os, 'chown', create=True):
                with patch.object(volume_archive, 'ROOT', source): volume_archive.main('backup')
                with patch.object(volume_archive, 'ROOT', restored): volume_archive.main('restore')
            self.assertIn('RESTORE_INSPECTION_OK', program(docker_smoke.RESTORE_INSPECT, restored, json.dumps(expected), 'stopped'))
            cx = Cortex(str(restored / 'binshao_gateway_data/cortex.db'))
            try:
                with patch.multiple(gateway, cx=cx, RUNS_DIR=restored / 'binshao_runs',
                                    JOBS_FILE=restored / 'binshao_gateway_data/jobs.json', jobs={}, queue=deque()):
                    gateway.load_jobs()
                    gateway.reconcile()
                    self.assertFalse(gateway.queue)
            finally: cx.close()
            program('from pathlib import Path\nimport sys\nfrom aovs.service import Workbench\nw=Workbench(Path(sys.argv[1]));w.close()',
                    restored / 'binshao_brain_data')
            self.assertIn('RESTORE_INSPECTION_OK', program(docker_smoke.RESTORE_INSPECT, restored, json.dumps(expected), 'started'))


if __name__ == '__main__': unittest.main()
