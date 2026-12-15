"""Gateway health checks must keep their credential local and parse bounded data."""
import importlib.util
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from harness.tools.deployment import gateway_healthcheck


class GatewayHealthProbeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.token = 'fixture-private-gateway-token-0123456789'
        secret = self.root / 'gateway-token.txt'
        secret.write_text(self.token + '\n', encoding='utf-8')
        self.enterContext(patch.dict(os.environ, {
            'CORTEX_GATEWAY_TOKEN_FILE': str(secret),
            'HTTP_PROXY': 'http://must-not-use-proxy.invalid:3128',
            'HTTPS_PROXY': 'http://must-not-use-proxy.invalid:3128',
            'NO_PROXY': '',
        }))
        self.response = MagicMock()
        self.response.__enter__.return_value = self.response
        self.response.read.return_value = b'{"ok":true}'
        self.opener = Mock()
        self.opener.open.return_value = self.response
        self.build_opener = self.enterContext(patch.object(
            gateway_healthcheck.urllib.request, 'build_opener', return_value=self.opener))
        self.enterContext(patch.object(
            gateway_healthcheck.urllib.request, 'urlopen',
            side_effect=AssertionError('Default urllib opener must not receive a credential')))

    def test_import_is_safe_without_reading_credentials_or_sending_requests(self):
        spec = importlib.util.spec_from_file_location('gateway_healthcheck_import_test', gateway_healthcheck.__file__)
        module = importlib.util.module_from_spec(spec)
        with (
            patch.object(Path, 'read_text', side_effect=AssertionError('Import must not read credentials')),
            patch.object(urllib.request, 'build_opener', side_effect=AssertionError('Import must not open HTTP')),
        ):
            spec.loader.exec_module(module)

        self.assertTrue(callable(module.check))
        self.assertTrue(callable(module.main))
        self.opener.open.assert_not_called()

    def test_probe_disables_ambient_proxy_and_sends_token_only_to_loopback(self):
        self.assertIs(gateway_healthcheck.check(), True)

        handlers = self.build_opener.call_args.args
        proxies = [handler for handler in handlers if isinstance(handler, urllib.request.ProxyHandler)]
        self.assertEqual(len(proxies), 1)
        self.assertEqual(proxies[0].proxies, {})
        request = self.opener.open.call_args.args[0]
        self.assertEqual(request.full_url, 'http://127.0.0.1:8780/health')
        self.assertEqual(request.get_header('Authorization'), 'Bearer ' + self.token)
        self.assertEqual(self.opener.open.call_args.kwargs['timeout'], 5)
        self.response.read.assert_called_once_with(65537)

    def test_redirect_handler_never_forwards_gateway_credential(self):
        self.assertIs(gateway_healthcheck.check(), True)
        redirects = [handler for handler in self.build_opener.call_args.args
                     if isinstance(handler, urllib.request.HTTPRedirectHandler)]
        self.assertEqual(len(redirects), 1)
        request = self.opener.open.call_args.args[0]
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                try:
                    redirected = redirects[0].redirect_request(
                        request, None, status, 'redirect', {}, 'http://credential-leak.invalid/collect')
                except urllib.error.HTTPError:
                    continue
                self.assertIsNone(redirected)
        self.assertEqual(self.opener.open.call_count, 1)

    def test_only_json_boolean_true_is_healthy(self):
        for payload in ({'ok': False}, {'ok': 'false'}, {'ok': 'true'}, {'ok': 1}, {'ok': 0},
                        {'ok': None}, {}, [], True, 1, 'ok'):
            with self.subTest(payload=payload):
                self.response.read.return_value = json.dumps(payload).encode('utf-8')
                self.assertIs(gateway_healthcheck.check(), False)

    def test_oversized_response_is_rejected_before_json_parsing(self):
        self.response.read.return_value = b'x' * 65537
        with (
            patch.object(gateway_healthcheck.json, 'loads') as loads,
            self.assertRaises(ValueError),
        ):
            gateway_healthcheck.check()

        self.response.read.assert_called_once_with(65537)
        loads.assert_not_called()

    def test_invalid_json_is_not_healthy(self):
        self.response.read.return_value = b'{invalid json'
        with self.assertRaises(ValueError):
            gateway_healthcheck.check()

    def test_network_timeout_propagates_to_main_failure_boundary(self):
        self.opener.open.side_effect = TimeoutError('local health socket timed out')
        with self.assertRaises(TimeoutError):
            gateway_healthcheck.check()

    def test_main_returns_failure_for_probe_io_or_value_errors(self):
        for failure in (OSError('missing credential or socket failed'), TimeoutError('timeout'),
                        ValueError('malformed health response')):
            with (
                self.subTest(error=type(failure).__name__),
                patch.object(gateway_healthcheck, 'check', side_effect=failure),
            ):
                self.assertEqual(gateway_healthcheck.main(), 1)

    def test_main_exit_status_reflects_health_boolean(self):
        for health, expected in ((True, 0), (False, 1)):
            with (
                self.subTest(healthy=health),
                patch.object(gateway_healthcheck, 'check', return_value=health),
            ):
                self.assertEqual(gateway_healthcheck.main(), expected)


if __name__ == '__main__':
    unittest.main()
