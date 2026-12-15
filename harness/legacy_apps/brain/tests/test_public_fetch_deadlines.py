import http.client
import socket
import socketserver
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from aovs.http_transport import _Deadline
from aovs.net import PinnedHTTP, PinnedHTTPS, fetch_public
from aovs.util import AppError


class PublicFetchDeadlines(unittest.TestCase):
    def setUp(self):
        self.stop=threading.Event();self.requests=[];self.deadlines=[]
        owner=self
        class Fixture(BaseHTTPRequestHandler):
            protocol_version='HTTP/1.1'
            def log_message(self,*args):pass
            def do_GET(self):
                self.close_connection=True
                owner.requests.append((self.path,dict(self.headers)))
                if self.path=='/slow-header':
                    self.connection.sendall(b'HTTP/1.1 200 OK\r\nX-Slow: ')
                    owner.drip(self.connection)
                    return
                if self.path=='/slow-body':
                    self.send_response(200);self.send_header('Content-Length','1000');self.end_headers()
                    owner.drip(self.connection)
                    return
                if self.path=='/redirect':
                    self.send_response(302);self.send_header('Location','http://second.fixture/final')
                    self.send_header('Content-Length','1000');self.end_headers()
                    return
                if self.path=='/delayed-redirect':
                    owner.stop.wait(.12)
                    self.send_response(302);self.send_header('Location','http://second.fixture/slow-body')
                    self.send_header('Content-Length','0');self.end_headers()
                    return
                if self.path=='/private':
                    self.send_response(302);self.send_header('Location','http://private.fixture/final')
                    self.send_header('Content-Length','1000');self.end_headers()
                    return
                if self.path=='/error':
                    self.send_response(503);self.send_header('Content-Length','1000');self.end_headers()
                    return
                raw=b'downloaded evidence' if self.path=='/final' else b'x'*257
                self.send_response(200);self.send_header('Content-Type','text/plain')
                self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
        self.server=ThreadingHTTPServer(('127.0.0.1',0),Fixture)
        self.thread=threading.Thread(target=self.server.serve_forever,kwargs={'poll_interval':.01},daemon=True)
        self.thread.start()
        self.resolver=patch('aovs.net.public_addresses',return_value=['127.0.0.1']).start()
        self.pinned=patch('aovs.net.PinnedHTTP',side_effect=lambda host,port,ip,deadline:
                         PinnedHTTP(host,self.server.server_port,ip,deadline)).start()
        def deadline(seconds):
            result=_Deadline(seconds);self.deadlines.append(result);return result
        self.deadline_patch=patch('aovs.net._Deadline',side_effect=deadline);self.deadline_patch.start()

    def tearDown(self):
        self.stop.set();self.server.shutdown();self.server.server_close();self.thread.join(2)
        self.deadline_patch.stop();patch.stopall()
        for deadline in self.deadlines:
            self.assertFalse(deadline.timer.is_alive())
            self.assertTrue(all(sock.fileno()==-1 for sock in deadline.sockets))

    def drip(self,connection):
        for _ in range(100):
            if self.stop.wait(.025):break
            try:connection.sendall(b'x')
            except OSError:break

    def assert_timeout(self,path):
        start=time.monotonic()
        with self.assertRaises(AppError) as caught:
            fetch_public('http://public.fixture/'+path,timeout=.35)
        self.assertEqual(caught.exception.code,'timeout')
        self.assertEqual(caught.exception.status,504)
        self.assertLess(time.monotonic()-start,1)

    def test_slow_response_headers_obey_total_deadline(self):
        self.assert_timeout('slow-header')

    def test_slow_response_body_obeys_total_deadline(self):
        self.assert_timeout('slow-body')

    def test_redirects_share_one_deadline(self):
        self.assert_timeout('delayed-redirect')
        self.assertEqual([call.args for call in self.resolver.call_args_list],[('public.fixture',80),('second.fixture',80)])

    def test_pinned_numeric_ip_has_no_second_dns_lookup_or_proxy(self):
        with patch('aovs.net.socket.getaddrinfo',side_effect=AssertionError('second DNS lookup')), \
                patch.dict('os.environ',{'HTTP_PROXY':'http://unreachable.invalid:1','HTTPS_PROXY':'http://unreachable.invalid:1'}):
            url,content_type,raw=fetch_public('http://public.fixture/final#fragment',timeout=2)
        self.assertEqual((url,content_type,raw),('http://public.fixture/final','text/plain',b'downloaded evidence'))
        self.resolver.assert_called_once_with('public.fixture',80)
        self.assertTrue(self.requests[0][1]['Host'].startswith('public.fixture'))

    def test_redirect_revalidates_target_and_closes_unread_body(self):
        closed=[];original=http.client.HTTPResponse.close
        def close(response):
            if response.status in {302,200}:closed.append(response)
            original(response)
        with patch.object(http.client.HTTPResponse,'close',close):
            url,_,raw=fetch_public('http://public.fixture/redirect',timeout=2)
        self.assertEqual(url,'http://second.fixture/final')
        self.assertEqual(raw,b'downloaded evidence')
        self.assertEqual([call.args for call in self.resolver.call_args_list],[('public.fixture',80),('second.fixture',80)])
        self.assertTrue(any(response.status==302 for response in closed))
        self.assertTrue(all(response.fp is None for response in closed))

    def test_redirect_to_private_target_is_rejected_before_connection(self):
        def resolve(host,port):
            if host=='private.fixture':raise AppError('private address',403,'network_policy')
            return ['127.0.0.1']
        self.resolver.side_effect=resolve
        with self.assertRaises(AppError) as caught:
            fetch_public('http://public.fixture/private',timeout=2)
        self.assertEqual(caught.exception.code,'network_policy')
        self.assertEqual(self.pinned.call_count,1)
        self.assertEqual([request[0] for request in self.requests],['/private'])

    def test_non_success_response_closes_without_waiting_for_body(self):
        closed=[];original=http.client.HTTPResponse.close
        def close(response):
            if response.status==503:closed.append(response)
            original(response)
        start=time.monotonic()
        with patch.object(http.client.HTTPResponse,'close',close),self.assertRaises(AppError) as caught:
            fetch_public('http://public.fixture/error',timeout=2)
        self.assertEqual(caught.exception.code,'fetch_http')
        self.assertLess(time.monotonic()-start,1)
        self.assertTrue(closed)
        self.assertTrue(all(response.fp is None for response in closed))

    def test_output_limit_is_enforced_and_exact_size_is_accepted(self):
        with self.assertRaises(AppError) as caught:
            fetch_public('http://public.fixture/large',timeout=2,limit=256)
        self.assertEqual(caught.exception.code,'response_too_large')
        self.assertEqual(caught.exception.status,413)
        self.assertEqual(len(fetch_public('http://public.fixture/large',timeout=2,limit=257)[2]),257)

    def test_tls_handshake_stall_obeys_total_deadline(self):
        received=threading.Event();stop=threading.Event()
        class StalledTLS(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.settimeout(2)
                if self.request.recv(4096):received.set()
                stop.wait(2)
        class TLSFixture(socketserver.ThreadingTCPServer):daemon_threads=True
        server=TLSFixture(('127.0.0.1',0),StalledTLS)
        thread=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.01},daemon=True);thread.start()
        try:
            start=time.monotonic()
            with patch('aovs.net.PinnedHTTPS',side_effect=lambda host,port,ip,deadline:
                       PinnedHTTPS(host,server.server_address[1],ip,deadline)),self.assertRaises(AppError) as caught:
                fetch_public('https://public.fixture/final',timeout=.2)
            self.assertTrue(received.wait(1))
            self.assertEqual(caught.exception.code,'timeout')
            self.assertLess(time.monotonic()-start,1)
        finally:
            stop.set();server.shutdown();server.server_close();thread.join(2)


if __name__=='__main__':unittest.main()
