"""Serialize local release mutations across processes without invoking Docker."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness.tools.deployment import release

SOURCE_ROOT = Path(release.__file__).resolve().parents[3]
CHILD_PROGRAM = """
import os
import sys
from pathlib import Path
from harness.tools.deployment import release
release.ROOT = Path(sys.argv[1])
try:
    with release.operation_lock():
        print('ACQUIRED', flush=True)
        if sys.argv[2] == 'abrupt-exit':
            os._exit(23)
except ValueError:
    print('REJECTED', flush=True)
"""


class ReleaseOperationExclusionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.enterContext(patch.object(release, 'ROOT', self.root))

    def child(self, mode='acquire'):
        return subprocess.run(
            [sys.executable, '-c', CHILD_PROGRAM, str(self.root), mode],
            cwd=SOURCE_ROOT, capture_output=True, text=True, encoding='utf-8',
            timeout=15, check=False,
        )

    def test_nested_lock_refuses_second_operation_and_preserves_first_owner(self):
        with release.operation_lock():
            self.assertTrue((self.root / '.release-operation.lock').is_file())
            with self.assertRaises(ValueError), release.operation_lock():
                self.fail('An operation acquired the lock while another owner held it')
            # A failed competitor must not unlock the first operation.
            result = self.child()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), 'REJECTED')

        with release.operation_lock():
            pass

    def test_lock_is_released_after_exception(self):
        with self.assertRaisesRegex(RuntimeError, 'simulated operation failure'), release.operation_lock():
            raise RuntimeError('simulated operation failure')

        with release.operation_lock():
            pass

    def test_second_process_is_rejected_while_parent_holds_lock_then_can_acquire(self):
        with release.operation_lock():
            blocked = self.child()

        self.assertEqual(blocked.returncode, 0, blocked.stderr)
        self.assertEqual(blocked.stdout.strip(), 'REJECTED')
        admitted = self.child()
        self.assertEqual(admitted.returncode, 0, admitted.stderr)
        self.assertEqual(admitted.stdout.strip(), 'ACQUIRED')

    def test_abrupt_process_exit_releases_lock_without_context_cleanup(self):
        exited = self.child('abrupt-exit')

        self.assertEqual(exited.returncode, 23, exited.stderr)
        self.assertEqual(exited.stdout.strip(), 'ACQUIRED')
        with release.operation_lock():
            pass

    def test_conflicting_mutation_commands_refuse_before_preflight_or_docker(self):
        restore_source = self.root / 'restore-source'
        restore_source.mkdir()
        commands = (
            ['init'],
            ['set-secret', 'solver_api_key'],
            ['backup', str(self.root / 'backup-output')],
            ['restore', str(restore_source)],
            ['build'], ['pull'], ['push'], ['up'], ['stop'],
        )
        with release.operation_lock():
            for arguments in commands:
                with (
                    self.subTest(command=arguments[0]),
                    patch.object(sys, 'argv', ['release.py', *arguments]),
                    patch.object(release, 'doctor') as doctor,
                    patch.object(release, 'compose') as compose,
                    patch.object(release, 'run') as run,
                    patch.object(release, 'initialize') as initialize,
                    patch.object(release, 'set_secret') as set_secret,
                    patch.object(release, 'archive') as archive,
                ):
                    with self.assertRaises(ValueError):
                        release.main()

                    for function in (doctor, compose, run, initialize, set_secret, archive):
                        function.assert_not_called()

        self.assertFalse((self.root / 'backup-output').exists())
        self.assertFalse((self.root / '.env').exists())
        self.assertFalse((self.root / 'secrets').exists())

    def test_read_only_status_remains_available_during_an_operation(self):
        with (
            release.operation_lock(),
            patch.object(sys, 'argv', ['release.py', 'status']),
            patch.object(release, 'doctor', return_value={}) as doctor,
            patch.object(release, 'compose') as compose,
            patch.object(release, 'run') as run,
        ):
            release.main()

        doctor.assert_called_once_with(require_keys=False)
        compose.assert_called_once_with('ps')
        run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
