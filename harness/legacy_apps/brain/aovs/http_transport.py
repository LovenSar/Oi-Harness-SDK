"""Deadline-aware urllib transport shared by the workbench and execution gateway.

The deadline covers sockets, CONNECT, TLS, headers and bodies, including slow
byte streams. OS getaddrinfo is synchronous and cannot be cancelled portably;
an overdue DNS lookup is rejected before connecting when it returns.
"""
import http.client
import io
import socket
import threading
import time
import urllib.request


class DeadlineReader(io.RawIOBase):
    """Bound request reads by elapsed time, including peers that drip bytes."""
    def __init__(self, connection, seconds):
        super().__init__()
        self.connection = connection
        self.deadline = time.monotonic() + seconds

    def readable(self):
        return True

    def readinto(self, buffer):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("HTTP request read deadline exceeded")
        self.connection.settimeout(remaining)
        return self.connection.recv_into(buffer)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _Deadline:
    def __init__(self, seconds, cancel_event=None):
        self.end = time.monotonic() + seconds
        self.cancel_event = cancel_event
        self.cancelled = False
        self.lock = threading.Lock()
        self.sockets = set()
        self.expired = False
        self._watcher_stop = threading.Event()
        self._watcher = None
        self.timer = threading.Timer(seconds, self._expire)
        self.timer.name = "binshao-http-deadline"
        self.timer.daemon = True

    def remaining(self):
        if self.cancel_event is not None and self.cancel_event.is_set():
            self.cancelled = True
            self._expire()
            raise TimeoutError("API request cancelled")
        value = self.end - time.monotonic()
        if self.expired or value <= 0:
            raise TimeoutError("API request deadline exceeded")
        return value

    def track(self, sock):
        self.remaining()
        with self.lock:
            if self.expired:
                raise TimeoutError("API request deadline exceeded")
            self.sockets.add(sock)
        sock.settimeout(self.remaining())
        return sock

    def _expire(self):
        with self.lock:
            self.expired = True
            sockets = tuple(self.sockets)
        # shutdown interrupts readers even when HTTPResponse retains a makefile
        # after urllib has closed/detached HTTPConnection.sock.
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def connect(self, address, timeout=None, source_address=None):
        last_error = None
        for family, kind, protocol, _, target in socket.getaddrinfo(*address, 0, socket.SOCK_STREAM):
            self.remaining()
            sock = socket.socket(family, kind, protocol)
            try:
                self.track(sock)
                if source_address:
                    sock.bind(source_address)
                sock.connect(target)
                self.remaining()
                return sock
            except OSError as exc:
                last_error = exc
                sock.close()
                self.remaining()
        raise last_error or OSError("DNS lookup returned no addresses")

    def __enter__(self):
        self.timer.start()
        if self.cancel_event is not None:
            self._watcher = threading.Thread(target=self._watch_cancel,
                                             name="binshao-http-cancel", daemon=True)
            self._watcher.start()
        return self

    def __exit__(self, *_):
        self._watcher_stop.set()
        self.timer.cancel()
        self.timer.join()
        if self._watcher is not None:
            self._watcher.join()
        for sock in self.sockets:
            sock.close()

    def _watch_cancel(self):
        while not self._watcher_stop.wait(.05):
            if self.cancel_event.is_set():
                self.cancelled = True
                self._expire()
                return


def _opener(deadline):
    class HTTPConnection(http.client.HTTPConnection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._create_connection = deadline.connect

    class HTTPSConnection(http.client.HTTPSConnection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._create_connection = deadline.connect

        def connect(self):
            # Reuse stdlib CONNECT and certificate verification. Register the TLS
            # socket before the handshake, since wrap_socket detaches the raw fd.
            http.client.HTTPConnection.connect(self)
            hostname = self._tunnel_host or self.host
            self.sock = self._context.wrap_socket(self.sock, server_hostname=hostname,
                                                 do_handshake_on_connect=False)
            deadline.track(self.sock)
            self.sock.do_handshake()
            deadline.remaining()

    class HTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(HTTPConnection, req)

    class HTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(HTTPSConnection, req, context=self._context)

    return urllib.request.build_opener(NoRedirect, HTTPHandler(), HTTPSHandler())


