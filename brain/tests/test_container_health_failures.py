"""Docker recovery failures exercised without running a container or network request."""
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from aovs import container_runtime

PROBE_PATH = Path(__file__).resolve().parents[1] / 'deployment' / 'healthcheck.py'
spec = importlib.util.spec_from_file_location('workbench_health_probe', PROBE_PATH)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


class WatchdogFailureTests(unittest.TestCase):
    def service(self, last_success=0, restart_requested=False):
        return SimpleNamespace(directory=Path('/fixture'),
                               missions=SimpleNamespace(last_success=last_success, restart_requested=restart_requested))

    def test_diagnostic_disk_failure_still_exits_for_restart_once(self):
        for error in (OSError('disk full'), PermissionError('read-only diagnostic directory'), ValueError('bad diagnostic')):
            for explicit in (False, True):
                with self.subTest(error=type(error), explicit=explicit):
                    service = self.service(1000 if explicit else 0, explicit)
                    exit_process = Mock()
                    stop = Mock()
                    stop.wait.return_value = False
                    with patch.object(container_runtime, 'atomic_json', side_effect=error):
                        container_runtime.watchdog(service, stop, exit_fn=exit_process, clock=lambda: 1000)
                    exit_process.assert_called_once_with(75)
                    stop.wait.assert_called_once_with(5)

    def test_successful_diagnostic_is_written_before_restart(self):
        calls = []
        stop = Mock()
        stop.wait.return_value = False
        def record(path, value): calls.append(('record', value['reason']))
        with patch.object(container_runtime, 'atomic_json', side_effect=record):
            container_runtime.watchdog(self.service(), stop, exit_fn=lambda code: calls.append(('exit', code)), clock=lambda: 1000)
        self.assertEqual(calls, [('record', 'scheduler_heartbeat_stale'), ('exit', 75)])

    def test_healthy_scheduler_does_not_exit_or_write_diagnostics(self):
        stop = Mock()
        stop.wait.side_effect = [False, True]
        exit_process = Mock()
        with patch.object(container_runtime, 'atomic_json') as record:
            container_runtime.watchdog(self.service(1000), stop, exit_fn=exit_process, clock=lambda: 1000)
        exit_process.assert_not_called()
        record.assert_not_called()


class WorkbenchHealthProbeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'runtime').mkdir()
        self.enterContext(patch.dict(os.environ, {'AOVS_DATA': str(self.root), 'AOVS_INTERNAL_PORT': '8765'}))
        self.enterContext(patch.object(probe.time, 'time', return_value=1000))
        self.opener = Mock()
        self.opener.open.return_value = io.BytesIO(b'{"status":"ok"}')
        self.build_opener = self.enterContext(patch.object(probe.urllib.request, 'build_opener', return_value=self.opener))
        self.heartbeat()

    def heartbeat(self, **values):
        data = {'updated_epoch': 1000, 'scheduler_last_success': 1000, **values}
        (self.root / 'runtime' / 'heartbeat.json').write_text(json.dumps(data), encoding='utf-8')

    def test_fresh_heartbeat_and_local_response_are_healthy(self):
        self.assertEqual(probe.main(), 0)
        handlers = self.build_opener.call_args.args
        self.assertEqual(handlers[0].proxies, {})
        self.assertIsInstance(handlers[1], probe.NoRedirect)
        self.opener.open.assert_called_once_with('http://127.0.0.1:8765/health', timeout=5)

    def test_nonfinite_future_stale_boolean_or_missing_timestamp_fails_before_http(self):
        for key in ('updated_epoch', 'scheduler_last_success'):
            for stamp in (float('nan'), float('inf'), float('-inf'), 1006, 819, True, None, '1000', 10**500):
                with self.subTest(key=key, stamp=str(stamp)[:30]):
                    self.heartbeat(**{key: stamp})
                    self.assertEqual(probe.main(), 1)
        self.opener.open.assert_not_called()

    def test_oversized_heartbeat_or_response_is_rejected(self):
        path = self.root / 'runtime' / 'heartbeat.json'
        path.write_bytes(b' ' * (probe.MAX_RESPONSE + 1))
        self.assertEqual(probe.main(), 1)
        self.opener.open.assert_not_called()
        self.heartbeat()
        self.opener.open.return_value = io.BytesIO(b' ' * (probe.MAX_RESPONSE + 1))
        self.assertEqual(probe.main(), 1)

    def test_missing_heartbeat_and_http_failure_return_unhealthy_without_traceback(self):
        (self.root / 'runtime' / 'heartbeat.json').unlink()
        self.assertEqual(probe.main(), 1)
        self.heartbeat()
        self.opener.open.side_effect = TimeoutError('local health timeout')
        self.assertEqual(probe.main(), 1)


if __name__ == '__main__': unittest.main()
