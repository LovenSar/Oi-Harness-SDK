"""Release helper interruptions and cleanup use mocked daemon state, never Docker."""
import contextlib
import io
import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from harness.tools.deployment import release


class ArchiveHelperLifecycleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'harness' / 'tools' / 'deployment').mkdir(parents=True)
        (self.root / 'harness/tools/deployment/volume_archive.py').write_text('# fixture', encoding='utf-8')
        self.config = {'volumes': {key: {'name': 'binshao_' + key} for key in ('brain_data', 'gateway_data', 'runs')}}
        self.helper = None
        self.running = False
        self.calls = []
        self.failure = None
        self.cleanup_failure = False
        self.ownership_failure = False
        self.exit_code = 0
        self.remove_ineffective = False
        self.after_start = None
        self.foreign_active_helper = False
        self.enterContext(patch.object(release, 'ROOT', self.root))
        self.enterContext(patch.object(release, 'doctor', return_value=self.config))
        self.enterContext(patch.object(release, 'locked_images', return_value={'workbench': {'id': 'sha256:' + 'a' * 64}}))
        self.enterContext(patch.object(release, 'run', side_effect=self.fake_run))
        self.enterContext(patch.object(release, 'compose', side_effect=self.compose))
        self.enterContext(patch('builtins.print'))

    def compose(self, *args, **kwargs):
        self.calls.append(('compose', *args))
        if args[0] == 'ps': return 'gateway\nworkbench'
        if args[0] == 'start': self.assertFalse(self.running, 'must never restart services with a live archive helper')
        return ''

    def fake_run(self, command, **kwargs):
        self.calls.append(tuple(command))
        if command[:3] == ['docker', 'volume', 'inspect']: return '[]'
        if command[:4] == ['docker', 'ps', '-q', '--filter']:
            return 'f' * 64 if self.foreign_active_helper and command[4].startswith('label=') else ''
        if command[:2] == ['docker', 'create']:
            self.helper = {'Name': '/' + command[command.index('--name') + 1],
                           'Config': {'Labels': dict([command[command.index('--label') + 1].split('=', 1)])}}
            if self.ownership_failure: self.helper['Config']['Labels'] = {'unrelated': 'container'}
            return 'c' * 64
        if command[:2] == ['docker', 'start']:
            self.running = True
            if self.after_start: self.after_start()
            if self.failure: raise self.failure
            self.running = False
            return ''
        if command[:3] == ['docker', 'ps', '-aq']:
            if self.cleanup_failure: raise subprocess.CalledProcessError(1, command, stderr='daemon unavailable')
            return 'c' * 64 if self.helper else ''
        if command[:3] == ['docker', 'container', 'inspect']:
            if '--format' in command: return json.dumps({'Running': self.running, 'ExitCode': self.exit_code})
            return json.dumps([self.helper])
        if command[:3] == ['docker', 'rm', '-f']:
            if not self.remove_ineffective: self.helper, self.running = None, False
            return ''
        raise AssertionError(command)

    def has_restart(self):
        return any(call[:2] == ('compose', 'start') for call in self.calls)

    def test_client_interrupt_removes_owned_helper_before_resuming_services(self):
        failure = KeyboardInterrupt('attached Docker client interrupted')
        self.failure = failure
        with self.assertRaises(KeyboardInterrupt) as raised:
            release.archive('backup', self.root / 'backup')
        self.assertIs(raised.exception, failure)
        self.assertFalse(self.running)
        remove = next(i for i, call in enumerate(self.calls) if call[:3] == ('docker', 'rm', '-f'))
        resumed = next(i for i, call in enumerate(self.calls) if call[:2] == ('compose', 'start'))
        self.assertLess(remove, resumed)
        self.assertIsNone(self.helper)

    def test_unknown_daemon_state_keeps_services_stopped_and_error_note_visible(self):
        self.failure = subprocess.CalledProcessError(1, ['docker', 'start'])
        self.cleanup_failure = True
        with self.assertRaises(subprocess.CalledProcessError) as raised:
            release.archive('backup', self.root / 'backup')
        self.assertIs(raised.exception, self.failure)
        self.assertTrue(self.running)
        self.assertFalse(self.has_restart())
        error_output = io.StringIO()
        # setUp suppresses noisy normal output; restore real print for the CLI assertion.
        import builtins
        with patch.object(release, 'main', side_effect=raised.exception), \
                patch.object(builtins, 'print', ORIGINAL_PRINT), contextlib.redirect_stderr(error_output):
            self.assertEqual(release.cli(), 1)
        self.assertIn('services remain stopped', error_output.getvalue())

    def test_ownership_mismatch_never_removes_unrelated_container_or_starts_services(self):
        self.ownership_failure = True
        with self.assertRaisesRegex(ValueError, 'ownership mismatch'):
            release.archive('backup', self.root / 'backup')
        self.assertFalse(any(call[:3] == ('docker', 'rm', '-f') for call in self.calls))
        self.assertFalse(self.has_restart())
        self.assertIsNotNone(self.helper)

    def test_successful_remove_command_without_actual_removal_is_not_trusted(self):
        self.remove_ineffective = True
        with self.assertRaisesRegex(ValueError, 'still exists'):
            release.archive('backup', self.root / 'backup')
        self.assertFalse(self.has_restart())

    def test_preexisting_active_helper_is_rejected_without_stopping_any_services(self):
        self.foreign_active_helper = True
        with self.assertRaisesRegex(ValueError, 'Active archive helper'):
            release.archive('backup', self.root / 'backup')
        self.assertFalse(any(call[0] == 'compose' for call in self.calls))
        self.assertFalse((self.root / 'backup').exists())

    def test_other_operation_helper_cannot_be_removed_or_bypassed_before_restart(self):
        self.after_start = lambda: setattr(self, 'foreign_active_helper', True)
        with self.assertRaisesRegex(ValueError, 'Active archive helper'):
            release.archive('backup', self.root / 'backup')
        self.assertIsNone(self.helper)
        self.assertTrue(self.foreign_active_helper)
        self.assertFalse(self.has_restart())

    def test_helper_nonzero_exit_is_not_success_even_if_attached_client_returns_zero(self):
        self.exit_code = 2
        with self.assertRaisesRegex(ValueError, 'did not finish successfully'):
            release.archive('backup', self.root / 'backup')
        self.assertTrue(self.has_restart())
        self.assertIsNone(self.helper)

    def test_parallel_backup_cannot_reach_stop_or_restart_while_first_helper_is_running(self):
        entered = threading.Event()
        proceed = threading.Event()
        first_errors = []
        def pause_helper():
            entered.set()
            if not proceed.wait(5): raise TimeoutError('test helper did not receive release')
        self.after_start = pause_helper
        def first_backup():
            try: release.archive('backup', self.root / 'first')
            except (AssertionError, OSError, ValueError) as exc: first_errors.append(exc)
        thread = threading.Thread(target=first_backup)
        thread.start()
        try:
            self.assertTrue(entered.wait(5))
            before = list(self.calls)
            with self.assertRaisesRegex(ValueError, 'Another release operation'):
                release.archive('backup', self.root / 'second')
            self.assertEqual(self.calls, before)
            self.assertFalse(self.has_restart())
        finally:
            proceed.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(first_errors, [])
        self.assertTrue(self.has_restart())
        self.assertIsNone(self.helper)


ORIGINAL_PRINT = print

if __name__ == '__main__': unittest.main()
