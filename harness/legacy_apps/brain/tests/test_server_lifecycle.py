import http.client
import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from aovs.server import Server
from aovs.service import DataLock, Workbench
from aovs.util import AppError


class ServerLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)
        self.workbench=Workbench(self.root)
        self.settings=patch.multiple(Server,max_connections=1,header_timeout=.3,body_timeout=.3)
        self.settings.start()
        with patch.object(self.workbench.tickets,'start'),patch.object(self.workbench.missions,'start'):
            self.server=Server(self.workbench,0,token='test-token')
        self.thread=threading.Thread(target=self.server.serve_forever,kwargs={'poll_interval':.01},daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join(2)
        self.workbench.close();self.settings.stop();self.temp.cleanup()

    def connect(self):
        sock=socket.create_connection(('127.0.0.1',self.server.port),timeout=2)
        self.addCleanup(sock.close)
        return sock

    def post_headers(self,length):
        return (f'POST /api/projects HTTP/1.1\r\nHost: 127.0.0.1:{self.server.port}\r\n'
                f'X-AOVS-Token: test-token\r\nContent-Type: application/json\r\nContent-Length: {length}\r\n\r\n').encode()

    def health(self):
        self.assertTrue(self.server.connection_slots.acquire(timeout=2))
        self.server.connection_slots.release()
        conn=http.client.HTTPConnection('127.0.0.1',self.server.port,timeout=2)
        try:
            conn.request('GET','/health')
            response=conn.getresponse()
            self.assertEqual(response.status,200)
            response.read()
        finally:conn.close()

    def test_close_drains_active_http_writer_before_releasing_directory(self):
        entered=threading.Event();release=threading.Event();closed=threading.Event();errors=[]
        original=self.workbench.store.create_project
        def create(*args,**kwargs):
            entered.set()
            if not release.wait(5):raise RuntimeError('test writer timed out')
            return original(*args,**kwargs)
        def close():
            try:
                self.server.server_close();self.workbench.close();closed.set()
            except Exception as exc:errors.append(exc)
        sock=self.connect();body=json.dumps({'title':'shutdown writer'}).encode()
        closing=threading.Thread(target=close,daemon=True)
        try:
            with patch.object(self.workbench.store,'create_project',side_effect=create):
                sock.sendall(self.post_headers(len(body))+body)
                self.assertTrue(entered.wait(2))
                self.server.shutdown();closing.start()
                self.assertFalse(closed.wait(.1))
                with self.assertRaises(AppError):DataLock(self.root)
                release.set();closing.join(3)
            self.assertTrue(closed.is_set())
            self.assertFalse(errors)
            self.assertEqual(self.workbench.store.projects()[0]['title'],'shutdown writer')
            lock=DataLock(self.root);lock.close()
        finally:
            release.set()
            if closing.ident:closing.join(3)

    def drip(self,sock):
        stopped=threading.Event()
        def send():
            while not stopped.wait(.04):
                try:sock.sendall(b' ')
                except OSError:return
        thread=threading.Thread(target=send,daemon=True);thread.start()
        self.addCleanup(thread.join,1)
        self.addCleanup(stopped.set)
        return stopped

    def test_slow_headers_release_bounded_connection_slot_at_deadline(self):
        sock=self.connect()
        sock.sendall(b'GET /health HTTP/1.1\r\nX-Slow: ')
        stopped=self.drip(sock)
        start=time.monotonic()
        try:
            self.assertEqual(sock.recv(1024),b'')
        except (ConnectionResetError,ConnectionAbortedError):
            # Windows may report a closed connection as reset/aborted when the
            # peer still drips bytes. A socket timeout remains a test failure.
            pass
        self.assertLess(time.monotonic()-start,1.5)
        stopped.set()
        self.health()

    def test_slow_body_times_out_without_writing_or_holding_capacity(self):
        sock=self.connect();sock.sendall(self.post_headers(10000)+b'{')
        stopped=self.drip(sock)
        response=http.client.HTTPResponse(sock)
        response.begin()
        self.assertEqual(response.status,408)
        response.read();stopped.set()
        self.assertEqual(self.workbench.store.projects(),[])
        self.health()

    def test_incomplete_body_never_executes_valid_json_prefix(self):
        body=b'{"title":"must not be created"}'
        sock=self.connect();sock.sendall(self.post_headers(len(body)+50)+body)
        sock.shutdown(socket.SHUT_WR)
        response=http.client.HTTPResponse(sock);response.begin()
        self.assertEqual(response.status,400)
        response.read()
        self.assertEqual(self.workbench.store.projects(),[])


if __name__=='__main__':unittest.main()
