"""Real local sockets exercise slow upstreams without external services or workers."""
import json
from pathlib import Path
import socket
import ssl
import tempfile
import threading
import time
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from harness.legacy_apps.brain.aovs.net import json_request as aovs_json_request
from harness.legacy_apps.brain.aovs.util import AppError
from adapters.ctf.http_support import (HTTP_TIMING, current_timing, openai_chat_base,
                          request_bytes, request_json)
from oi_core.transport.http import close_pooled_clients
from oi_core.transport.json_codec import dumps_bytes

# Public, self-signed localhost test identity; never used by the application.
CERTIFICATE = """-----BEGIN CERTIFICATE-----
MIIDBDCCAeygAwIBAgIUUgL9pUWd6R4xlExlGJ3SKQ0Hs6gwDQYJKoZIhvcNAQEL
BQAwKTEnMCUGA1UEAwweQmluc2hhbyBsb2NhbGhvc3QgZml4dHVyZSBvbmx5MB4X
DTIwMDEwMTAwMDAwMFoXDTQwMDEwMTAwMDAwMFowKTEnMCUGA1UEAwweQmluc2hh
byBsb2NhbGhvc3QgZml4dHVyZSBvbmx5MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8A
MIIBCgKCAQEAuUjrzILzkGsscx2c+BgB4CRGwUqSeoQAPxVN+x9zzB4wKEWeKWZS
OkVxXjJ9012a0Dg0JT/pQNlzg0WxmxrPwWZA1BQZVJarP6lEHRf7RViHQSK2WGtZ
c1YXp4Do8LsyyM3IoXM2rmJ7caytkrxnKx351IwEqMjF7S0D/kEaZ4v3M+eYvUxj
2p8175Pxm6HqPirqCxvUZ7e22iz7KylyTd/iIo5PZcrjMy73iz+fY9hmdM+8RJo5
C+T3WrsbX/p0sAsh0GFLkL3fbrYsouHPHy7ObgTFBW5ab1SRIQarAryw6g2O//Gz
uuVdXQZRBNPkVFqOL5LvrPcBkkmd1OoHOwIDAQABoyQwIjAPBgNVHREECDAGhwR/
AAABMA8GA1UdEwEB/wQFMAMBAf8wDQYJKoZIhvcNAQELBQADggEBAHANFpncriW7
GJTi5ffjomLstRpc592rj3TnKl1/r7C7QUzHXNNzcUTxIwQ8R5Insxm2hCA5cTd2
++tLh3qgvuwYhpnZzK5WwSTHp6LNwokltKgphdEuXQsUtv7pYpfu2lJkw8a2Juxr
TYqTVHawpNEH2dWo50qXvlyGuDfa7e1Ubrq9i9emZUmJO6N8iLH1Kx59c73Ifhul
4ufNxdCWp/cAwAFM6YiS2hXpR+pgeSB0NRSBx2uGZE4YWwdkKRHyJ7yeO5WdpyLl
n6dBQNsEJn5jwEGt5uxQm4zORqPb+XNMqbGnT0v+0EcjuDa3AUi7zmLB0sTL01H7
wKtL6VEaJhI=
-----END CERTIFICATE-----
"""
PRIVATE_KEY = """-----BEGIN PRIVATE KEY-----
MIIEvAIBADANBgkqhkiG9w0BAQEFAASCBKYwggSiAgEAAoIBAQC5SOvMgvOQayxz
HZz4GAHgJEbBSpJ6hAA/FU37H3PMHjAoRZ4pZlI6RXFeMn3TXZrQODQlP+lA2XOD
RbGbGs/BZkDUFBlUlqs/qUQdF/tFWIdBIrZYa1lzVhengOjwuzLIzcihczauYntx
rK2SvGcrHfnUjASoyMXtLQP+QRpni/cz55i9TGPanzXvk/Gboeo+KuoLG9Rnt7ba
LPsrKXJN3+Iijk9lyuMzLveLP59j2GZ0z7xEmjkL5Pdauxtf+nSwCyHQYUuQvd9u
tiyi4c8fLs5uBMUFblpvVJEhBqsCvLDqDY7/8bO65V1dBlEE0+RUWo4vku+s9wGS
SZ3U6gc7AgMBAAECggEAO+ExM3rutDGuv9VGMXeww3t10moDRMz8N2bvOMVFayYm
ch1tq/uBf4uJw+OVfoW1zq0bTR6Gh4q/JiGT8IiNs/cT5HZKaWf4GC7f8HcboaGm
tIo/W/v1gKzGIEAtB/+3veWjfWn6tgjl1Cr2PYHd5bVeVC6cIuAf9zKhI75uhh/N
EXru4ItXNw7YVLmubBQvJVILt/WkIZ2glM85n9ZGb0ewvowqjtPPJz1D472LQ/ew
9vh6t3hlZeDw2mpOX92F4Ti1hJ7h/HO0gfesUsqt+qaOdQlMAipzMagjNx2JCF2T
eR1K9UfCNMdgxyHSoTKyNQgg0roDvf0Ifi4f4DMYIQKBgQDbojLJ/e8SCsu7o4tz
NkVidbbbPc7NMWHoV8jTGmBetE4utke6cNYCokUd2CiXVNP3kmMaHp7mnc1rFsxy
hBZLF+YtL7BqARJJZiEq0jtM9Pbpcn0AzDKBM5sm9v0cn+xEivXqCunWcNgkv+HH
Ysxf1FkXYX2JCiOHIAqODaEfxQKBgQDX9sCl/zRrphPJizL0AQ6m5o83cB5ritNK
TD6PoyJxkZDtUPLIRAZCJI/KHpj0BkdudywRr8hmziFUVchb3Q2G3y8TT/IeY/GU
5ryTdM1e2uwGGwHtkTJOw8g/MTtmkrHrAmakry8g+CHAAT0sbkgRlNC1FyaVMdQg
C8QvkCH6/wKBgDMzdr+cERWVqrUNhT7QkhBH/N7TY9h2AKsXe9uqtHifc/Jzz/jo
wRtQFOjGMYBF6Dw4xh2asdR1SSQD5plzrXbIFYLHMUslAMxXoLfI1sYz/TOi2v1K
nSN9klfdEFiR95RrCLUM4kJ5gAnhKZM/twFIEZTfx1IhKPMhRxSinMM5AoGAckSJ
Ikup/Nte1ODmEN0OV5jeZkLYlaZarZEx+OYkL1sKB8cw7m2vsgeOXS9bVqKL4RMF
KkaMDnk6gVjyLkkEAzzLt7gxL4tKI7MCTDMdBvdmssRPfNe6epp0tZrjBx7PLL2U
ecaHdTZVBTaim4Oudj77PxYEwCQhTONs5o2orRkCgYBWawxki6uXtQ+NElVbFayd
47eex1/CuEVBSJM8eTCRqf/odn0Nhv83+FaOqpjjdum3DNe4pje0p+qH72KDrBO2
xGqnUgobkah/uTCUoBBi8QPDblATzZ5tqmQvEcT25MDwdlPmrpojgvtXow1M882c
tF+Q7DB1lzeHoX3IO5+Mtg==
-----END PRIVATE KEY-----
"""


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False


class SlowHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def drip(self, data):
        try:
            for byte in data:
                self.connection.sendall(bytes([byte]))
                if self.server.stop.wait(.04):
                    return
        except OSError:
            pass

    def do_CONNECT(self):
        self.server.requests.append((self.path, self.headers.get('Authorization')))
        self.drip(b'HTTP/1.1 200 Connection Established\r\n\r\n')

    def do_POST(self):
        self.server.bodies.append(self.rfile.read(int(self.headers.get('Content-Length', 0))))
        self.do_GET()

    def do_GET(self):
        self.server.requests.append((self.path, self.headers.get('Authorization')))
        if self.path == '/headers':
            self.drip(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}')
        elif self.path in ('/body', '/chunked'):
            self.send_response(200)
            if self.path == '/chunked':
                self.send_header('Transfer-Encoding', 'chunked')
                body = b'2\r\n{}\r\n0\r\n\r\n'
            else:
                body = json.dumps({'content': 'slow ' * 100}).encode()
                self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.drip(body)
        elif self.path == '/redirect':
            self.send_response(302)
            self.send_header('Location', '/target')
            self.end_headers()
        elif self.path == '/context-error':
            body = b'{"error":{"message":"maximum context length exceeded"}}'
            self.send_response(400)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            body = b'{"ok":true}' if self.path != '/large' else b' ' * 2000
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)


class HttpDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.server = LocalServer(('127.0.0.1', 0), SlowHandler)
        self.server.stop = threading.Event()
        self.server.requests = []
        self.server.bodies = []
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.addCleanup(close_pooled_clients)
        self.enterContext(patch('urllib.request.getproxies', return_value={}))
        self.base = f'http://127.0.0.1:{self.server.server_port}'

    def stop_server(self):
        self.server.stop.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def assert_no_deadline_thread(self):
        self.assertFalse([t for t in threading.enumerate() if t.name == 'binshao-http-deadline'])

    def assert_no_cancel_thread(self):
        self.assertFalse([t for t in threading.enumerate() if t.name == 'binshao-http-cancel'])

    def test_slow_headers_and_bodies_have_one_total_deadline(self):
        for route in ('/headers', '/body', '/chunked'):
            with self.subTest(route=route):
                start = time.monotonic()
                with self.assertRaises(TimeoutError):
                    request_json(self.base + route, 'scoped-token', timeout=.18)
                self.assertLess(time.monotonic() - start, 1.5)
                self.assert_no_deadline_thread()

    def test_success_keeps_post_body_auth_and_cleans_timer(self):
        self.assertEqual(request_json(self.base + '/ok', 'scoped-token', 'POST', {'a': 1}), {'ok': True})
        self.assertEqual(self.server.requests, [('/ok', 'Bearer scoped-token')])
        self.assertEqual(json.loads(self.server.bodies[0]), {'a': 1})
        self.assert_no_deadline_thread()

    def test_timing_probe_records_request_lifecycle(self):
        self.assertIsNone(current_timing())
        timing = {}
        token = HTTP_TIMING.set(timing)
        try:
            self.assertIs(current_timing(), timing)
            self.assertEqual(request_json(self.base + '/ok', 'scoped-token', 'POST',
                                          {'a': 1}), {'ok': True})
        finally:
            HTTP_TIMING.reset(token)

        self.assertIsNone(current_timing())
        for key in ('request_started_at', 'headers_at', 'first_byte_at', 'ended_at'):
            self.assertIsInstance(timing.get(key), float)
        self.assertLessEqual(timing['request_started_at'], timing['headers_at'])
        self.assertLessEqual(timing['headers_at'], timing['first_byte_at'])
        self.assertLessEqual(timing['first_byte_at'], timing['ended_at'])
        self.assertEqual(timing['status_code'], 200)
        self.assertEqual(timing['request_bytes'], len(dumps_bytes({'a': 1})))
        self.assertEqual(timing['response_bytes'], len(b'{"ok":true}'))
        self.assertNotIn('error', timing)
        self.assertNotIn('error_at', timing)
        self.assert_no_deadline_thread()

    def test_timing_probe_records_http_error_status(self):
        timing = {}
        token = HTTP_TIMING.set(timing)
        try:
            with self.assertRaises(urllib.error.HTTPError) as caught:
                request_json(self.base + '/context-error', 'scoped-token')
        finally:
            HTTP_TIMING.reset(token)

        self.assertEqual(caught.exception.code, 400)
        self.assertEqual(timing['status_code'], 400)
        self.assertEqual(timing['error'], 'http_status')
        self.assertIsInstance(timing['error_at'], float)
        self.assertNotIn('first_byte_at', timing)
        self.assertNotIn('response_bytes', timing)
        self.assert_no_deadline_thread()

    def test_model_transport_cancellation_interrupts_inflight_response(self):
        cancel_event = threading.Event()
        cancellation = threading.Thread(target=lambda: (time.sleep(.2), cancel_event.set()))
        cancellation.start()
        started = time.monotonic()

        with self.assertRaises(AppError) as caught:
            aovs_json_request(self.base + '/body', {}, timeout=3,
                              cancel_event=cancel_event)

        cancellation.join(timeout=1)
        self.assertEqual(caught.exception.code, 'cancelled')
        self.assertLess(time.monotonic() - started, 1.5)
        self.assert_no_deadline_thread()
        self.assert_no_cancel_thread()

    def test_size_limit_and_redirect_close_response_and_timer(self):
        with self.assertRaisesRegex(ValueError, 'size limit'):
            request_json(self.base + '/large', 'scoped-token', maximum=100)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            request_json(self.base + '/redirect', 'scoped-token')
        self.assertEqual(caught.exception.code, 302)
        self.assertTrue(caught.exception.fp.closed)
        self.assertNotIn('/target', [path for path, _ in self.server.requests])
        self.assert_no_deadline_thread()

    def test_http_error_body_is_bounded_and_available_for_model_classification(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            request_json(self.base + '/context-error', 'scoped-token')
        self.assertEqual(caught.exception.code, 400)
        self.assertIn(b'maximum context length', caught.exception.response_body)
        self.assertLessEqual(len(caught.exception.response_body), 64 * 1024)
        self.assertTrue(caught.exception.fp.closed)
        self.assert_no_deadline_thread()

    def test_attachment_bytes_share_size_and_time_limits(self):
        self.assertEqual(request_bytes(self.base + '/large', ''), b' ' * 2000)
        with self.assertRaisesRegex(ValueError, 'size limit'):
            request_bytes(self.base + '/large', '', maximum=100)
        start = time.monotonic()
        with self.assertRaises(TimeoutError):
            request_bytes(self.base + '/body', '', timeout=.18)
        self.assertLess(time.monotonic() - start, 1.5)
        self.assert_no_deadline_thread()

    def test_http_proxy_is_preserved(self):
        with patch('urllib.request.getproxies', return_value={'http': self.base}), \
                patch('urllib.request.proxy_bypass', return_value=False):
            self.assertEqual(request_json('http://fixture.invalid/path', 'scoped-token'), {'ok': True})
        self.assertEqual(self.server.requests, [('http://fixture.invalid/path', 'Bearer scoped-token')])
        self.assert_no_deadline_thread()

    def test_https_proxy_slow_connect_headers_obey_deadline(self):
        with patch('urllib.request.getproxies', return_value={'https': self.base}), \
                patch('urllib.request.proxy_bypass', return_value=False):
            start = time.monotonic()
            with self.assertRaises((TimeoutError, urllib.error.URLError)):
                request_json('https://fixture.invalid/path', 'scoped-token', timeout=.18)
            self.assertLess(time.monotonic() - start, 1.5)
        self.assertEqual(self.server.requests, [('fixture.invalid:443', None)])
        self.assert_no_deadline_thread()

    def test_connection_setup_cost_is_not_charged_to_the_request_budget(self):
        # 准备连接（构建客户端与 TLS 上下文）是一次性开销，不是网络读写。
        # Windows 上首次加载 CA 证书包约 300ms；若把它算进请求预算，180ms 的
        # 请求会在 CONNECT 发出前就已到期，代理根本收不到请求。
        original = ssl.create_default_context

        def slow_context(*args, **kwargs):
            time.sleep(.3)
            return original(*args, **kwargs)

        # 两个名字必须指向同一个慢函数：``ssl._create_default_https_context`` 决定
        # 走池化客户端路径，``ssl.create_default_context`` 决定 TLS 上下文构建。
        with patch('urllib.request.getproxies', return_value={'https': self.base}), \
                patch('urllib.request.proxy_bypass', return_value=False), \
                patch('ssl.create_default_context', slow_context), \
                patch('ssl._create_default_https_context', slow_context):
            start = time.monotonic()
            with self.assertRaises((TimeoutError, urllib.error.URLError)):
                request_json('https://fixture.invalid/path', 'scoped-token', timeout=.18)
            self.assertLess(time.monotonic() - start, 1.5)
        # 代理必须真的收到了 CONNECT：预算只约束网络阶段，不约束准备阶段。
        self.assertEqual(self.server.requests, [('fixture.invalid:443', None)])
        self.assert_no_deadline_thread()

    def test_tls_handshake_stall_obeys_deadline(self):
        # A plain HTTP peer never answers the TLS ClientHello.
        start = time.monotonic()
        with self.assertRaises((TimeoutError, urllib.error.URLError)):
            request_json(self.base.replace('http:', 'https:') + '/ok', '', timeout=.18)
        self.assertLess(time.monotonic() - start, 1.5)
        self.assert_no_deadline_thread()

    def test_overdue_dns_never_connects_after_resolver_returns(self):
        def lookup(*_):
            time.sleep(.08)
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, '', ('127.0.0.1', 1))]
        with patch('socket.getaddrinfo', side_effect=lookup), patch('oi_core.transport.http.socket.socket') as connection:
            with self.assertRaises(TimeoutError):
                request_json('http://fixture.invalid/path', '', timeout=.02)
        connection.assert_not_called()
        self.assert_no_deadline_thread()

    def test_tls_certificate_verification_and_slow_body(self):
        # Convert this fixture into a TLS server with an explicitly trusted test CA.
        self.stop_server()
        with tempfile.TemporaryDirectory() as directory:
            certificate, key = Path(directory) / 'certificate.pem', Path(directory) / 'key.pem'
            certificate.write_text(CERTIFICATE, 'ascii')
            key.write_text(PRIVATE_KEY, 'ascii')
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certificate, key)
            self.server = LocalServer(('127.0.0.1', 0), SlowHandler)
            self.server.stop = threading.Event()
            self.server.requests, self.server.bodies = [], []
            self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
            self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
            self.thread.start()
            url = f'https://127.0.0.1:{self.server.server_port}'
            with self.assertRaises(urllib.error.URLError) as caught:
                request_json(url + '/ok', '', timeout=2)
            self.assertIsInstance(caught.exception.reason, ssl.SSLCertVerificationError)
            client_context = ssl.create_default_context(cafile=str(certificate))
            with patch('ssl._create_default_https_context', return_value=client_context):
                self.assertEqual(request_json(url + '/ok', ''), {'ok': True})
                start = time.monotonic()
                with self.assertRaises(TimeoutError):
                    request_json(url + '/body', '', timeout=.18)
                self.assertLess(time.monotonic() - start, 1.5)
            self.assert_no_deadline_thread()

    def test_invalid_limits_fail_before_network(self):
        for timeout in (False, 0, -1, float('nan'), float('inf'), '30'):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                request_json(self.base, '', timeout=timeout)
        for maximum in (False, 0, -1, 1.5):
            with self.subTest(maximum=maximum), self.assertRaises(ValueError):
                request_json(self.base, '', maximum=maximum)
        self.assertEqual(self.server.requests, [])
        self.assert_no_deadline_thread()


class OpenAIChatBaseTests(unittest.TestCase):
    def test_anthropic_prefix_is_stripped_before_v1(self):
        self.assertEqual(
            openai_chat_base("https://api.minimaxi.com/anthropic"),
            "https://api.minimaxi.com/v1")

    def test_existing_v1_is_preserved(self):
        self.assertEqual(openai_chat_base("https://svip.xty.app/v1"),
                         "https://svip.xty.app/v1")
        self.assertEqual(openai_chat_base("https://gw.example/v1/"),
                         "https://gw.example/v1")

    def test_bare_host_gets_v1_and_scheme(self):
        self.assertEqual(openai_chat_base("https://api.minimaxi.com"),
                         "https://api.minimaxi.com/v1")
        self.assertEqual(openai_chat_base("api.minimaxi.com"),
                         "https://api.minimaxi.com/v1")
        self.assertEqual(openai_chat_base(""), "https://api.openai.com/v1")


if __name__ == '__main__':
    unittest.main()
