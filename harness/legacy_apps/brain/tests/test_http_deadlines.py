import http.client
import io
import socket
import threading
import time
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from aovs.net import json_request
from aovs.http_transport import _Deadline
from aovs.util import AppError


class HTTPDeadlineTests(unittest.TestCase):
    def test_transport_timer_is_stopped_after_success_and_protocol_failure(self):
        for raw in (b'{"ok":true}', b'{invalid'):
            with self.subTest(raw=raw):
                response=MagicMock()
                response.__enter__.return_value=response
                response.read1.side_effect=io.BytesIO(raw).read1
                opener=Mock();opener.open.return_value=response
                deadline=_Deadline(5)
                with patch('aovs.net._Deadline',return_value=deadline), \
                        patch('aovs.net.urllib.request.build_opener',return_value=opener):
                    if raw==b'{"ok":true}':
                        self.assertEqual(json_request('http://fixture.invalid',None),{'ok':True})
                    else:
                        with self.assertRaises(AppError) as caught:
                            json_request('http://fixture.invalid',None)
                        self.assertEqual(caught.exception.code,'protocol')
                self.assertFalse(deadline.timer.is_alive())
                self.assertTrue(deadline.timer.finished.is_set())

    def test_slow_response_headers_stop_at_deadline_as_timeout(self):
        stop=threading.Event()
        class SlowHeaders(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_GET(self):
                self.connection.sendall(b'HTTP/1.1 200 OK\r\nX-Slow: ')
                for _ in range(50):
                    if stop.wait(.03):break
                    try:self.connection.sendall(b'x')
                    except OSError:break
        server=ThreadingHTTPServer(('127.0.0.1',0),SlowHeaders)
        thread=threading.Thread(target=lambda:server.serve_forever(poll_interval=.01),daemon=True)
        thread.start()
        deadline=_Deadline(.2)
        try:
            started=time.monotonic()
            with patch('aovs.net._Deadline',return_value=deadline),self.assertRaises(AppError) as caught:
                json_request(f'http://127.0.0.1:{server.server_port}/slow',None,timeout=.2)
            self.assertLess(time.monotonic()-started,.8)
            self.assertEqual(caught.exception.code,'timeout')
            self.assertFalse(deadline.timer.is_alive())
        finally:
            stop.set();server.shutdown();server.server_close();thread.join(2)

    def test_http_error_closes_response_and_preserves_status_and_retry_after(self):
        body = io.BytesIO(b'{"error":"busy"}')
        response = urllib.error.HTTPError('http://fixture.invalid', 429, 'busy', {'Retry-After': '12'}, body)
        opener = Mock()
        opener.open.side_effect = response
        with patch('aovs.net.urllib.request.build_opener', return_value=opener):
            with self.assertRaises(AppError) as caught:
                json_request('http://fixture.invalid', None)
        self.assertEqual(caught.exception.code, 'http_429')
        self.assertEqual(caught.exception.retry_after_seconds, 12)
        self.assertIn('busy', str(caught.exception))
        self.assertTrue(body.closed)

    def test_interrupted_error_body_does_not_mask_provider_status(self):
        class BrokenBody(io.BytesIO):
            def read1(self, size=-1):
                raise http.client.IncompleteRead(b'partial', 99)
        body = BrokenBody()
        response = urllib.error.HTTPError('http://fixture.invalid', 503, 'busy', {'Retry-After': '7'}, body)
        opener = Mock()
        opener.open.side_effect = response
        with patch('aovs.net.urllib.request.build_opener', return_value=opener):
            with self.assertRaises(AppError) as caught:
                json_request('http://fixture.invalid', None)
        self.assertEqual(caught.exception.code, 'http_503')
        self.assertEqual(caught.exception.retry_after_seconds, 7)
        self.assertTrue(body.closed)

    def test_body_socket_timeout_shrinks_and_includes_header_elapsed_time(self):
        clock = [0.0]
        sock = Mock()
        response = MagicMock()
        response.__enter__.return_value = response
        response.fp = SimpleNamespace(raw=SimpleNamespace(_sock=sock))
        chunks = iter([b'{"ok":', b'true}', b''])
        def read(size):
            chunk = next(chunks)
            clock[0] += 2
            return chunk
        response.read1.side_effect = read
        opener = Mock()
        def open_response(*args, **kwargs):
            clock[0] = 3
            return response
        opener.open.side_effect = open_response
        with patch('aovs.net.urllib.request.build_opener', return_value=opener), \
                patch('aovs.net.time.monotonic', side_effect=lambda: clock[0]):
            self.assertEqual(json_request('http://fixture.invalid', None, timeout=10), {'ok': True})
        self.assertEqual([call.args[0] for call in sock.settimeout.call_args_list], [7, 5, 3])
        response.__exit__.assert_called_once()

    def test_success_body_socket_timeout_is_classified_and_closed(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.read1.side_effect = socket.timeout('timed out')
        opener = Mock()
        opener.open.return_value = response
        with patch('aovs.net.urllib.request.build_opener', return_value=opener):
            with self.assertRaises(AppError) as caught:
                json_request('http://fixture.invalid', None)
        self.assertEqual(caught.exception.code, 'timeout')
        response.__exit__.assert_called_once()

    def test_error_diagnostic_body_is_capped_and_closed(self):
        body = io.BytesIO(b'x' * 5000)
        response = urllib.error.HTTPError('http://fixture.invalid', 400, 'bad request', {}, body)
        opener = Mock()
        opener.open.side_effect = response
        with patch('aovs.net.urllib.request.build_opener', return_value=opener):
            with self.assertRaises(AppError) as caught:
                json_request('http://fixture.invalid', None)
        self.assertEqual(str(caught.exception).count('x'), 4096)
        self.assertTrue(body.closed)

    def test_success_body_limit_remains_enforced(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.read1.side_effect = io.BytesIO(b'{"ok":true}').read1
        opener = Mock()
        opener.open.return_value = response
        with patch('aovs.net.urllib.request.build_opener', return_value=opener), \
                patch('aovs.net.MAX_RESPONSE', 4):
            with self.assertRaises(AppError) as caught:
                json_request('http://fixture.invalid', None)
        self.assertEqual(caught.exception.code, 'response_too_large')
        response.__exit__.assert_called_once()

    def test_slow_http_error_body_finishes_within_body_deadline(self):
        stop = threading.Event()
        class SlowError(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                self.send_response(429)
                self.send_header('Content-Length', '4096')
                self.send_header('Retry-After', '9')
                self.end_headers()
                # Every write is faster than the socket inactivity timeout.
                # A single buffered read(4096) therefore outlives that timeout.
                for _ in range(40):
                    if stop.wait(.03):
                        break
                    try:
                        self.wfile.write(b'x')
                        self.wfile.flush()
                    except OSError:
                        break
        server = ThreadingHTTPServer(('127.0.0.1', 0), SlowError)
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=.01), daemon=True)
        thread.start()
        try:
            started = time.monotonic()
            with self.assertRaises(AppError) as caught:
                json_request(f'http://127.0.0.1:{server.server_port}/slow', None, timeout=.2)
            self.assertLess(time.monotonic() - started, .8)
            self.assertEqual(caught.exception.code, 'http_429')
            self.assertEqual(caught.exception.retry_after_seconds, 9)
        finally:
            stop.set()
            server.shutdown()
            server.server_close()
            thread.join(2)


if __name__ == '__main__':
    unittest.main()
