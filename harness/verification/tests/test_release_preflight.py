"""Validate deployment preflight using resolved Compose data and fake Docker metadata."""
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness.tools.deployment import release


class ReleasePreflightTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = {
            'services': {'gateway': {'environment': {'CORTEX_COMPETITION': 'resolved-competition'}}},
            'secrets': {
                name: {'file': str(self.root / 'secrets' / (name + '.txt'))}
                for name in release.SECRET_NAMES
            },
        }
        self.enterContext(patch.object(release, 'ROOT', self.root))
        self.enterContext(patch.object(release.shutil, 'which', return_value='/usr/bin/docker'))
        self.enterContext(patch.object(release, 'run', side_effect=self.fake_run))
        self.enterContext(patch.object(release, 'compose', side_effect=self.fake_compose))

    def fake_run(self, args, **kwargs):
        self.assertTrue(kwargs.get('capture'))
        if args == ['docker', 'info', '--format', '{{json .}}']:
            return json.dumps({'OSType': 'linux', 'Architecture': 'amd64', 'SecurityOptions': []})
        if args == ['docker', 'version', '--format', '{{.Server.Version}}']:
            return '26.1.4\n'
        if args == ['docker', 'compose', 'version', '--short']:
            return 'v2.24.7\n'
        raise AssertionError('Unexpected Docker command: ' + repr(args))

    def fake_compose(self, *args, **kwargs):
        self.assertEqual(args, ('config', '--format', 'json'))
        self.assertTrue(kwargs.get('capture'))
        return json.dumps(self.config)

    def write_secrets(self):
        directory = self.root / 'secrets'
        directory.mkdir(exist_ok=True)
        for name in release.SECRET_NAMES:
            (directory / (name + '.txt')).write_text('fixture-' + name + '-x' * 32, encoding='utf-8')

    def test_build_and_pull_prerequisites_do_not_require_env_or_secret_files(self):
        self.assertFalse((self.root / '.env').exists())
        self.assertFalse((self.root / 'secrets').exists())

        actual = release.doctor(require_keys=False)

        self.assertEqual(actual, self.config)
        self.assertFalse((self.root / '.env').exists())
        self.assertFalse((self.root / 'secrets').exists())

    def test_runtime_preflight_refuses_each_missing_or_empty_secret(self):
        self.write_secrets()
        for name in release.SECRET_NAMES:
            path = self.root / 'secrets' / (name + '.txt')
            original = path.read_text('utf-8')
            for missing in (True, False):
                with self.subTest(secret=name, missing=missing):
                    if missing:
                        path.unlink()
                    else:
                        path.write_text(' \n\t ', encoding='utf-8')
                    try:
                        with self.assertRaisesRegex(ValueError, name):
                            release.doctor(require_keys=True)
                    finally:
                        path.write_text(original, encoding='utf-8')

    def test_runtime_preflight_refuses_short_gateway_token(self):
        self.write_secrets()
        (self.root / 'secrets' / 'gateway_token.txt').write_text('x' * 31, encoding='utf-8')

        with (
            patch.dict(os.environ, {'CORTEX_COMPETITION': 'valid-raw-competition'}),
            self.assertRaisesRegex(ValueError, '(?i)gateway'),
        ):
            release.doctor(require_keys=True)

    def test_runtime_preflight_accepts_32_character_gateway_token(self):
        self.write_secrets()
        (self.root / 'secrets' / 'gateway_token.txt').write_text('x' * 32, encoding='utf-8')
        with patch.object(release, 'settings', side_effect=AssertionError('Use resolved Compose environment')):
            self.assertEqual(release.doctor(require_keys=True), self.config)

    def test_runtime_preflight_rejects_missing_empty_or_whitespace_resolved_competition(self):
        self.write_secrets()
        original = copy.deepcopy(self.config['services']['gateway']['environment'])
        for missing, competition in ((True, None), (False, ''), (False, '   ')):
            with self.subTest(missing=missing, competition=competition):
                environment = self.config['services']['gateway']['environment']
                if missing:
                    environment.pop('CORTEX_COMPETITION', None)
                else:
                    environment['CORTEX_COMPETITION'] = competition
                try:
                    # A nonempty raw environment value must not override an empty resolved value.
                    with (
                        patch.dict(os.environ, {'CORTEX_COMPETITION': 'misleading-raw-value'}),
                        self.assertRaises(ValueError),
                    ):
                        release.doctor(require_keys=True)
                finally:
                    self.config['services']['gateway']['environment'] = copy.deepcopy(original)

    def test_compose_resolves_quoted_empty_env_value_before_required_configuration_check(self):
        self.write_secrets()
        (self.root / '.env').write_text('CORTEX_COMPETITION=""\n', encoding='utf-8')
        self.config['services']['gateway']['environment']['CORTEX_COMPETITION'] = ''

        with (
            patch.object(release, 'settings', side_effect=AssertionError('Do not parse dotenv independently')),
            self.assertRaises(ValueError),
        ):
            release.doctor(require_keys=True)

    def test_runtime_preflight_uses_compose_resolved_competition_without_env_file(self):
        self.write_secrets()
        self.assertFalse((self.root / '.env').exists())

        with patch.object(release, 'settings', side_effect=AssertionError('Do not parse dotenv independently')):
            self.assertEqual(release.doctor(require_keys=True), self.config)

    def test_runtime_preflight_reads_each_secret_from_its_resolved_compose_file(self):
        directory = self.root / 'resolved-credentials'
        directory.mkdir()
        for index, name in enumerate(release.SECRET_NAMES):
            path = directory / (name + '.credential')
            path.write_text('fixture-value-' + name + '-x' * 32, encoding='utf-8')
            # Cover canonical absolute Compose paths and defensive ROOT-relative handling.
            source = str(path) if index % 2 == 0 else str(path.relative_to(self.root))
            self.config['secrets'][name]['file'] = source

        self.assertFalse((self.root / 'secrets').exists())
        self.assertEqual(release.doctor(require_keys=True), self.config)

    def test_runtime_preflight_does_not_substitute_default_secret_for_missing_configured_file(self):
        self.write_secrets()
        for name in release.SECRET_NAMES:
            with self.subTest(secret=name):
                previous = self.config['secrets'][name]['file']
                self.config['secrets'][name]['file'] = str(self.root / 'missing-credentials' / name)
                try:
                    with self.assertRaisesRegex(ValueError, name):
                        release.doctor(require_keys=True)
                finally:
                    self.config['secrets'][name]['file'] = previous


if __name__ == '__main__':
    unittest.main()
