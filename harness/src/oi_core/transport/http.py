"""Unified connection-pooled ``httpx`` transport with wall-clock deadlines.

All HTTP requests inside ``oi_core`` and the outer HTTP compatibility facade
flow through this module instead of raw ``urllib.request.urlopen``.
"""
from __future__ import annotations

import atexit
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import http.cookiejar
import math
import os
import random
import socket
import ssl
import threading
import time
from typing import Any
import urllib.request
from urllib.parse import urlsplit

import httpcore
import httpx

from .json_codec import dumps_bytes

MAX_HTTP_BODY_BYTES = 32 * 1024 * 1024
MAX_ERROR_BODY_BYTES = 64 * 1024
RETRYABLE_STATUS_CODES = frozenset({408, 425, 429, 500, 502, 503, 504, 529})

_DEFAULT_LIMITS = httpx.Limits(max_connections=64, max_keepalive_connections=16)
_DEFAULT_USER_AGENT = "Mozilla/5.0 (compatible; Oi-SDK/1.0)"
_CONTEXT_LIMIT_MARKERS = (
    "context length",
    "context window",
    "context too long",
    "maximum context",
    "too many tokens",
    "token limit",
    "prompt is too long",
    "input is too long",
)

HTTP_TIMING: ContextVar[dict[str, Any] | None] = ContextVar(
    "http_request_timing", default=None
)


class RequestCancelledError(TimeoutError):
    """Raised when an HTTP request is interrupted by ``cancel_event``."""


def current_timing() -> dict[str, Any] | None:
    """Return the optional timing sink installed for the current request."""
    return HTTP_TIMING.get()


def http_request_timeout(
    timeout: float,
    deadline: float | None = None,
) -> float:
    """Validate *timeout* and clamp it against an optional monotonic *deadline*."""
    if type(timeout) not in {int, float} or not 0 < timeout < math.inf:
        raise ValueError("timeout must be a positive finite number")
    effective = float(timeout)
    if deadline is not None:
        remaining = float(deadline) - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("HTTP request deadline exceeded")
        effective = min(effective, remaining)
    return effective


def proxy_for_url(url: str) -> str | None:
    """Resolve the configured HTTP(S) proxy URL for *url* honoring ``NO_PROXY``."""
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    host = parsed.hostname or ""
    if scheme not in {"http", "https"} or not host:
        return None
    bypass_host = f"[{host}]" if ":" in host else host
    if parsed.port is not None:
        bypass_target = f"{bypass_host}:{parsed.port}"
    else:
        bypass_target = bypass_host
    try:
        if urllib.request.proxy_bypass(bypass_target):
            return None
    except Exception:
        pass
    proxies = urllib.request.getproxies()
    raw = proxies.get(scheme) or proxies.get("all")
    if not raw:
        return None
    if "://" not in raw:
        return "http://" + raw
    return raw


def openai_chat_base(base_url: str) -> str:
    """Normalize a configured OpenAI-compatible base URL to its ``/v1`` root."""
    base = (base_url or "https://api.openai.com/v1").strip().rstrip("/")
    if not base:
        base = "https://api.openai.com/v1"
    if "://" not in base:
        base = "https://" + base
    for suffix in ("/chat/completions", "/responses"):
        if base.endswith(suffix):
            base = base[: -len(suffix)].rstrip("/")
            break
    if base.endswith("/anthropic"):
        base = base[: -len("/anthropic")].rstrip("/")
    path = urlsplit(base).path
    if path in {"", "/"} or not (base.endswith("/v1") or "/v1/" in base):
        base += "/v1"
    return base


def parse_retry_after(
    value: str | None,
    *,
    max_seconds: float = 60.0,
) -> float | None:
    """Parse a ``Retry-After`` header (seconds or HTTP-date), capped at *max_seconds*."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    cap = max(0.0, float(max_seconds))
    try:
        seconds = float(text)
    except ValueError:
        try:
            stamp = parsedate_to_datetime(text)
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            delta = (stamp - datetime.now(timezone.utc)).total_seconds()
            return min(cap, max(0.0, delta))
        except (TypeError, ValueError, OverflowError):
            return None
    if not math.isfinite(seconds):
        return None
    return min(cap, max(0.0, seconds))


def classify_http_status(status: int, body: str = "") -> tuple[str, bool]:
    """Classify an HTTP status + diagnostic body into ``(category, retryable)``."""
    lower = (body or "").lower()
    if status == 413 or any(marker in lower for marker in _CONTEXT_LIMIT_MARKERS):
        return ("context_limit", False)
    if status in (401, 403):
        return ("auth", False)
    if status == 429:
        return ("rate_limit", True)
    if status in (408, 425):
        return ("timeout", True)
    if status == 529 or 500 <= status <= 599:
        return ("server", True)
    if status in (400, 404, 422):
        return ("invalid_request", False)
    if status in RETRYABLE_STATUS_CODES:
        return ("server", True)
    if 400 <= status < 500:
        return ("invalid_request", False)
    return ("unknown", False)


def jittered_backoff(
    attempt: int,
    *,
    base: float = 0.5,
    cap: float = 20.0,
    retry_after: float | None = None,
    deadline: float | None = None,
) -> float:
    """Compute bounded exponential backoff with jitter, respecting *retry_after* and *deadline*."""
    max_cap = max(0.0, float(cap))
    exponent = max(0, int(attempt))
    ceiling = min(max_cap, max(0.0, float(base)) * (2 ** exponent))
    delay = random.uniform(0.5 * ceiling, ceiling) if ceiling > 0 else 0.0
    if retry_after is not None and math.isfinite(retry_after):
        delay = max(delay, min(max_cap, max(0.0, float(retry_after))))
    if deadline is not None:
        remaining = max(0.0, float(deadline) - time.monotonic())
        delay = min(delay, remaining)
    return max(0.0, delay)


def sleep_with_cancel(
    seconds: float,
    cancel_event: threading.Event | None = None,
    *,
    deadline: float | None = None,
) -> bool:
    """Sleep up to *seconds* unless interrupted by *cancel_event* or *deadline*.

    Returns ``True`` if the sleep completed without cancellation or deadline
    expiration, or ``False`` if cancelled or the deadline was reached.
    """
    if cancel_event is not None and cancel_event.is_set():
        return False
    wait_seconds = max(0.0, float(seconds))
    if deadline is not None:
        remaining = float(deadline) - time.monotonic()
        if remaining <= 0:
            return False
        wait_seconds = min(wait_seconds, remaining)
    if cancel_event is not None:
        if cancel_event.wait(wait_seconds):
            return False
    elif wait_seconds > 0:
        time.sleep(wait_seconds)
    if cancel_event is not None and cancel_event.is_set():
        return False
    if deadline is not None and time.monotonic() >= float(deadline):
        return False
    return True


class _RequestDeadline:
    """Per-request wall-clock deadline and cancellation tracker."""

    def __init__(
        self,
        deadline: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self.deadline = deadline
        self.cancel_event = cancel_event
        self.cancelled = False
        self.expired = False
        self._lock = threading.Lock()
        self._sockets: set[socket.socket] = set()
        self._streams: set[Any] = set()
        self._stop = threading.Event()
        self._timer: threading.Timer | None = None
        self._watcher: threading.Thread | None = None

    def remaining(self) -> float | None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            self.cancelled = True
            self._abort()
            raise RequestCancelledError("HTTP request cancelled")
        if self.deadline is None:
            return None
        value = self.deadline - time.monotonic()
        if self.expired or value <= 0:
            self.expired = True
            self._abort()
            raise TimeoutError("HTTP request deadline exceeded")
        return value

    def raise_if_aborted(self) -> None:
        if self.cancelled or (
            self.cancel_event is not None and self.cancel_event.is_set()
        ):
            self.cancelled = True
            raise RequestCancelledError("HTTP request cancelled")
        if self.expired or (
            self.deadline is not None and time.monotonic() >= self.deadline
        ):
            self.expired = True
            raise TimeoutError("HTTP request deadline exceeded")

    def track_socket(self, sock: socket.socket) -> None:
        self.remaining()
        with self._lock:
            if self.expired or self.cancelled:
                self.raise_if_aborted()
            self._sockets.add(sock)

    def untrack_socket(self, sock: socket.socket) -> None:
        with self._lock:
            self._sockets.discard(sock)

    def track_stream(self, stream: Any) -> None:
        if stream is None:
            return
        self.remaining()
        with self._lock:
            self._streams.add(stream)

    def untrack_stream(self, stream: Any) -> None:
        if stream is None:
            return
        with self._lock:
            self._streams.discard(stream)

    def _abort(self) -> None:
        with self._lock:
            sockets = tuple(self._sockets)
            streams = tuple(self._streams)
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            if os.name == "nt":
                try:
                    sock.close()
                except OSError:
                    pass
        for stream in streams:
            try:
                stream.close()
            except Exception:
                pass

    def _on_timer(self) -> None:
        self.expired = True
        self._abort()

    def _watch_cancel(self) -> None:
        assert self.cancel_event is not None
        while not self._stop.wait(0.02):
            if self.cancel_event.is_set():
                self.cancelled = True
                self._abort()
                return

    def __enter__(self) -> _RequestDeadline:
        self.remaining()
        if self.deadline is not None:
            wait_s = max(0.0, self.deadline - time.monotonic())
            self._timer = threading.Timer(wait_s, self._on_timer)
            self._timer.name = "oi-http-deadline"
            self._timer.daemon = True
            self._timer.start()
        if self.cancel_event is not None:
            self._watcher = threading.Thread(
                target=self._watch_cancel,
                name="oi-http-cancel",
                daemon=True,
            )
            self._watcher.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        if self._timer is not None:
            self._timer.cancel()
            self._timer.join()
        if self._watcher is not None:
            self._watcher.join()
        with self._lock:
            self._sockets.clear()
            self._streams.clear()


_DEADLINE_STATE: ContextVar[_RequestDeadline | None] = ContextVar(
    "_oi_http_deadline", default=None
)


class _DeadlineNetworkStream(httpcore.NetworkStream):
    """Wraps a ``httpcore.NetworkStream`` to honor the active ContextVar deadline."""

    def __init__(self, inner: httpcore.NetworkStream) -> None:
        self._inner = inner

    def _sock(self) -> socket.socket | None:
        sock = self._inner.get_extra_info("socket")
        return sock if isinstance(sock, socket.socket) else None

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        tracker = _DEADLINE_STATE.get()
        if tracker is None:
            return self._inner.read(max_bytes, timeout=timeout)
        remaining = tracker.remaining()
        if remaining is not None:
            timeout = remaining if timeout is None else min(float(timeout), remaining)
        read_end = None if timeout is None else time.monotonic() + float(timeout)
        sock = self._sock()
        if sock is not None:
            tracker.track_socket(sock)
        try:
            if tracker.cancel_event is not None:
                while True:
                    tracker.raise_if_aborted()
                    step = 0.05
                    if read_end is not None:
                        left = read_end - time.monotonic()
                        if left <= 0:
                            data = self._inner.read(max_bytes, timeout=0.0)
                            break
                        step = min(step, left)
                    rem = tracker.remaining()
                    if rem is not None:
                        step = min(step, rem)
                    try:
                        data = self._inner.read(max_bytes, timeout=step)
                        break
                    except httpcore.ReadTimeout:
                        tracker.raise_if_aborted()
                        if read_end is not None and time.monotonic() >= read_end:
                            raise
                        continue
            else:
                data = self._inner.read(max_bytes, timeout=timeout)
        except BaseException:
            tracker.raise_if_aborted()
            raise
        finally:
            if sock is not None:
                tracker.untrack_socket(sock)
        tracker.remaining()
        return data

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        tracker = _DEADLINE_STATE.get()
        if tracker is None:
            self._inner.write(buffer, timeout=timeout)
            return
        remaining = tracker.remaining()
        if remaining is not None:
            timeout = remaining if timeout is None else min(float(timeout), remaining)
        sock = self._sock()
        if sock is not None:
            tracker.track_socket(sock)
        try:
            self._inner.write(buffer, timeout=timeout)
        except BaseException:
            tracker.raise_if_aborted()
            raise
        finally:
            if sock is not None:
                tracker.untrack_socket(sock)
        tracker.remaining()

    def close(self) -> None:
        self._inner.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        tracker = _DEADLINE_STATE.get()
        if tracker is None:
            return _DeadlineNetworkStream(
                self._inner.start_tls(
                    ssl_context, server_hostname=server_hostname, timeout=timeout
                )
            )
        remaining = tracker.remaining()
        if remaining is not None:
            timeout = remaining if timeout is None else min(float(timeout), remaining)
        sock = self._sock()
        if sock is not None:
            tracker.track_socket(sock)
        try:
            upgraded = self._inner.start_tls(
                ssl_context, server_hostname=server_hostname, timeout=timeout
            )
        except BaseException:
            tracker.raise_if_aborted()
            raise
        finally:
            if sock is not None:
                tracker.untrack_socket(sock)
        tracker.remaining()
        return _DeadlineNetworkStream(upgraded)

    def get_extra_info(self, info: str) -> Any:
        return self._inner.get_extra_info(info)


class _DeadlineNetworkBackend(httpcore.SyncBackend):
    """Sync backend enforcing wall-clock deadlines across DNS, connect, TLS, and I/O."""

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        tracker = _DEADLINE_STATE.get()
        if tracker is None:
            return _DeadlineNetworkStream(
                super().connect_tcp(
                    host,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            )

        tracker.remaining()
        source_address = None if local_address is None else (local_address, 0)
        try:
            infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        except OSError as exc:
            tracker.raise_if_aborted()
            raise httpcore.ConnectError(exc) from exc

        last_error: OSError | None = None
        for family, kind, protocol, _, target in infos:
            remaining = tracker.remaining()
            sock = socket.socket(family, kind, protocol)
            try:
                if socket_options is not None:
                    for option in socket_options:
                        sock.setsockopt(*option)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                if source_address is not None:
                    sock.bind(source_address)
                connect_timeout = (
                    remaining
                    if timeout is None
                    else min(float(timeout), remaining)
                )
                sock.settimeout(connect_timeout)
                tracker.track_socket(sock)
                try:
                    sock.connect(target)
                finally:
                    tracker.untrack_socket(sock)
                tracker.remaining()
                return _DeadlineNetworkStream(httpcore._backends.sync.SyncStream(sock))
            except socket.timeout as exc:
                last_error = exc
                try:
                    sock.close()
                except OSError:
                    pass
                tracker.raise_if_aborted()
                tracker.remaining()
            except OSError as exc:
                last_error = exc
                try:
                    sock.close()
                except OSError:
                    pass
                tracker.raise_if_aborted()
                tracker.remaining()
        if isinstance(last_error, TimeoutError):
            raise httpcore.ConnectTimeout(last_error) from last_error
        raise httpcore.ConnectError(
            last_error or OSError("DNS lookup returned no addresses")
        ) from last_error


_CLIENT_POOL_LOCK = threading.Lock()
_CLIENT_POOL: dict[tuple[Any, ...], httpx.Client] = {}
_SSL_CONTEXT_LOCK = threading.Lock()
_SSL_CONTEXT_CACHE: dict[tuple[str, str], ssl.SSLContext] = {}
_ORIG_CREATE_DEFAULT_CONTEXT = ssl.create_default_context
_NETWORK_BACKEND = _DeadlineNetworkBackend()


def _resolve_verify_context(
    verify: ssl.SSLContext | str | bool,
) -> ssl.SSLContext | str | bool:
    if verify is not True:
        return verify
    cert_file = os.environ.get("SSL_CERT_FILE") or ""
    cert_dir = os.environ.get("SSL_CERT_DIR") or ""
    if ssl.create_default_context is not _ORIG_CREATE_DEFAULT_CONTEXT:
        if cert_file or cert_dir:
            return ssl.create_default_context(
                cafile=cert_file or None,
                capath=cert_dir or None,
            )
        return ssl.create_default_context()
    cache_key = (cert_file, cert_dir)
    with _SSL_CONTEXT_LOCK:
        cached = _SSL_CONTEXT_CACHE.get(cache_key)
        if cached is not None:
            return cached
        if cert_file or cert_dir:
            ctx = ssl.create_default_context(
                cafile=cert_file or None,
                capath=cert_dir or None,
            )
        else:
            try:
                import certifi

                ctx = ssl.create_default_context(cafile=certifi.where())
            except ImportError:
                ctx = ssl.create_default_context()
        _SSL_CONTEXT_CACHE[cache_key] = ctx
        return ctx


def _install_deadline_backend(client: httpx.Client) -> None:
    transports: list[Any] = [getattr(client, "_transport", None)]
    mounts = getattr(client, "_mounts", None)
    if isinstance(mounts, Mapping):
        transports.extend(mounts.values())
    for transport in transports:
        pool = getattr(transport, "_pool", None)
        if pool is not None and hasattr(pool, "_network_backend"):
            pool._network_backend = _NETWORK_BACKEND


class _StatelessCookieJar(http.cookiejar.CookieJar):
    """Cookie jar that never stores ``Set-Cookie`` headers across callers."""

    def extract_cookies(self, response: Any, request: Any) -> None:
        return None

    def set_cookie(self, cookie: Any) -> None:
        return None


def _build_client(
    *,
    timeout: float,
    proxy: str | None,
    follow_redirects: bool,
    http2: bool,
    trust_env: bool,
    verify: ssl.SSLContext | str | bool,
) -> httpx.Client:
    effective_verify = _resolve_verify_context(verify)
    cookies = _StatelessCookieJar()
    try:
        client = httpx.Client(
            timeout=httpx.Timeout(timeout),
            proxy=proxy,
            follow_redirects=follow_redirects,
            http2=http2,
            limits=_DEFAULT_LIMITS,
            cookies=cookies,
            trust_env=trust_env,
            verify=effective_verify,
        )
    except ImportError as exc:
        if "socksio" not in str(exc) or not trust_env or proxy is not None:
            raise
        mounts: dict[str, httpx.BaseTransport | None] = {}
        for pattern, target in httpx._utils.get_environment_proxies().items():
            if target is None:
                mounts[pattern] = None
            elif not target.startswith(("socks5://", "socks5h://")):
                mounts[pattern] = httpx.HTTPTransport(
                    verify=effective_verify,
                    trust_env=False,
                    http2=http2,
                    limits=_DEFAULT_LIMITS,
                    proxy=target,
                )
        client = httpx.Client(
            timeout=httpx.Timeout(timeout),
            follow_redirects=follow_redirects,
            http2=http2,
            limits=_DEFAULT_LIMITS,
            cookies=cookies,
            trust_env=False,
            mounts=mounts,
            verify=effective_verify,
        )
    _install_deadline_backend(client)
    return client


def get_client(
    *,
    timeout: float = 30.0,
    proxy: str | None = None,
    follow_redirects: bool = False,
    http2: bool = False,
    trust_env: bool | None = None,
    verify: ssl.SSLContext | str | bool = True,
) -> httpx.Client:
    """Return a thread-safe pooled ``httpx.Client`` configured with shared limits."""
    validated_timeout = http_request_timeout(timeout)
    use_trust_env = (proxy is None) if trust_env is None else bool(trust_env)
    if not isinstance(verify, (bool, str)):
        return _build_client(
            timeout=validated_timeout,
            proxy=proxy,
            follow_redirects=follow_redirects,
            http2=http2,
            trust_env=use_trust_env,
            verify=verify,
        )
    cert_key = (
        (os.environ.get("SSL_CERT_FILE") or "", os.environ.get("SSL_CERT_DIR") or "")
        if verify is True
        else ("", "")
    )
    key = (
        proxy,
        bool(follow_redirects),
        bool(http2),
        use_trust_env,
        verify,
        cert_key,
    )
    with _CLIENT_POOL_LOCK:
        client = _CLIENT_POOL.get(key)
        if client is not None and not client.is_closed:
            return client
        client = _build_client(
            timeout=validated_timeout,
            proxy=proxy,
            follow_redirects=follow_redirects,
            http2=http2,
            trust_env=use_trust_env,
            verify=verify,
        )
        _CLIENT_POOL[key] = client
        return client


def close_pooled_clients() -> None:
    """Close and clear all clients held in the shared transport pool."""
    with _CLIENT_POOL_LOCK:
        clients = list(_CLIENT_POOL.values())
        _CLIENT_POOL.clear()
    with _SSL_CONTEXT_LOCK:
        _SSL_CONTEXT_CACHE.clear()
    for client in clients:
        try:
            client.close()
        except Exception:
            pass


atexit.register(close_pooled_clients)


def _find_in_chain(exc: BaseException, target_type: type[BaseException]) -> BaseException | None:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, target_type):
            return cur
        cur = cur.__cause__ or cur.__context__
    return None


def _send_timing(timing: dict[str, Any]) -> Callable[[str, Any], None]:
    """Observe only HTTPX phase boundaries. Never retain a request or trace payload."""
    timing.pop("send_started_at", None)
    timing.pop("body_sent_at", None)
    pending = ""

    def observe(event: str, _info: Any) -> None:
        nonlocal pending
        protocol, _, phase = event.partition(".")
        if protocol not in ("http11", "http2"):
            return
        if phase == "send_request_headers.started":
            # A proxy handshake can precede the actual exchange.
            pending = protocol
            timing["send_started_at"] = time.monotonic()
            timing.pop("body_sent_at", None)
        elif phase == "send_request_body.complete":
            if pending == protocol:
                timing["body_sent_at"] = time.monotonic()
            else:
                timing.pop("send_started_at", None)
                timing.pop("body_sent_at", None)
            pending = ""

    return observe


@contextmanager
def stream_request(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    content: bytes | str | None = None,
    json_body: Any = None,
    timeout: float = 60.0,
    deadline: float | None = None,
    cancel_event: threading.Event | None = None,
    proxy: str | None = None,
    follow_redirects: bool = False,
    client: httpx.Client | None = None,
) -> Iterator[httpx.Response]:
    """Open a streaming ``httpx.Response`` bounded by wall-clock deadline and cancel."""
    effective_timeout = http_request_timeout(timeout, deadline=deadline)

    req_headers: dict[str, str] = {"User-Agent": _DEFAULT_USER_AGENT}
    if headers:
        req_headers.update(headers)
    req_content = content
    if json_body is not None:
        req_content = dumps_bytes(json_body)
        if not any(k.lower() == "content-type" for k in req_headers):
            req_headers["Content-Type"] = "application/json"

    owns_client = False
    if client is not None:
        active_client = client
    else:
        resolved_proxy = proxy if proxy is not None else proxy_for_url(url)
        if ssl._create_default_https_context is not ssl.create_default_context:
            active_client = _build_client(
                timeout=effective_timeout,
                proxy=resolved_proxy,
                follow_redirects=follow_redirects,
                http2=False,
                trust_env=False,
                verify=ssl._create_default_https_context(),
            )
            owns_client = True
        else:
            active_client = get_client(
                proxy=resolved_proxy,
                follow_redirects=follow_redirects,
                trust_env=False,
            )

    # 网络阶段的截止时间从「真正收发网络数据」起算，不含客户端与 TLS 上下文构建。
    # 准备连接是一次性开销（Windows 上首次加载 CA 证书包约 300ms），把它算进请求
    # 超时会让 timeout=.18 在还没发出 CONNECT 时就已到期，代理握手根本发不出去。
    # 与 httpx 语义一致：timeout 约束网络读写，不约束客户端准备。
    # 调用方给的 deadline 是「整个请求」的绝对上限（含准备阶段），始终照常生效。
    network_start = time.monotonic()
    effective_deadline = network_start + effective_timeout
    if deadline is not None:
        effective_deadline = min(effective_deadline, float(deadline))

    tracker = _RequestDeadline(deadline=effective_deadline, cancel_event=cancel_event)
    token = _DEADLINE_STATE.set(tracker)
    try:
        with tracker:
            try:
                timing = current_timing()
                options = {}
                if timing is not None and client is None and not follow_redirects:
                    options["extensions"] = {"trace": _send_timing(timing)}
                with active_client.stream(
                    method,
                    url,
                    headers=req_headers,
                    content=req_content,
                    timeout=httpx.Timeout(effective_timeout),
                    follow_redirects=follow_redirects,
                    **options,
                ) as response:
                    net_stream = response.extensions.get("network_stream")
                    tracker.track_stream(net_stream)
                    tracker.remaining()
                    try:
                        yield response
                    finally:
                        tracker.untrack_stream(net_stream)
            except httpx.TimeoutException as exc:
                tracker.raise_if_aborted()
                raise TimeoutError(str(exc)) from exc
            except httpx.TransportError as exc:
                tracker.raise_if_aborted()
                if _find_in_chain(exc, TimeoutError) is not None:
                    raise TimeoutError(str(exc)) from exc
                raise
    finally:
        _DEADLINE_STATE.reset(token)
        if owns_client:
            try:
                active_client.close()
            except Exception:
                pass


def read_bounded_bytes(
    response: httpx.Response,
    *,
    max_bytes: int = MAX_HTTP_BODY_BYTES,
    deadline: float | None = None,
    cancel_event: threading.Event | None = None,
    _timing: dict[str, Any] | None = None,
) -> bytes:
    """Read response body bytes while enforcing size limit, deadline, and cancel."""
    if type(max_bytes) is not int or max_bytes < 1:
        raise ValueError("max_bytes must be a positive integer")
    tracker = _DEADLINE_STATE.get()
    if tracker is not None and tracker.deadline is not None:
        # 请求内的 tracker 持有网络阶段的截止时间，是这里最紧的上界。
        # 调用方传的绝对时间戳可能是在准备阶段之前算出来的，两者取更紧的一个。
        deadline = (tracker.deadline if deadline is None
                    else min(float(deadline), tracker.deadline))

    def _check() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise RequestCancelledError("HTTP request cancelled")
        if deadline is not None and time.monotonic() >= float(deadline):
            raise TimeoutError("HTTP request deadline exceeded")
        if tracker is not None:
            tracker.remaining()

    _check()
    net_stream = response.extensions.get("network_stream")
    chunks: list[bytes] = []
    total = 0
    saw_first_byte = False
    try:
        try:
            for chunk in response.iter_bytes():
                _check()
                if not chunk:
                    continue
                if not saw_first_byte:
                    saw_first_byte = True
                    if _timing is not None:
                        _timing["first_byte_at"] = time.monotonic()
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError("API response exceeds size limit")
                chunks.append(chunk)
        finally:
            if tracker is not None:
                tracker.untrack_stream(net_stream)
    except httpx.TimeoutException as exc:
        if tracker is not None:
            tracker.raise_if_aborted()
        raise TimeoutError(str(exc)) from exc
    except httpx.TransportError as exc:
        if tracker is not None:
            tracker.raise_if_aborted()
        if _find_in_chain(exc, TimeoutError) is not None:
            raise TimeoutError(str(exc)) from exc
        raise
    _check()
    if _timing is not None and not saw_first_byte:
        _timing["first_byte_at"] = time.monotonic()
    return b"".join(chunks)


def request_bytes(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    content: bytes | str | None = None,
    json_body: Any = None,
    timeout: float = 30.0,
    deadline: float | None = None,
    cancel_event: threading.Event | None = None,
    proxy: str | None = None,
    follow_redirects: bool = False,
    max_bytes: int = MAX_HTTP_BODY_BYTES,
    client: httpx.Client | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Execute a bounded HTTP request and return ``(status, headers, body)``."""
    if type(max_bytes) is not int or max_bytes < 1:
        raise ValueError("max_bytes must be a positive integer")
    # timeout 是网络读写预算，不含连接准备。调用方的 deadline 是整个请求的绝对
    # 上限，原样传下去；网络阶段的截止时间由 stream_request 在准备完成后计算，
    # 避免准备开销吃掉请求预算。
    effective_timeout = http_request_timeout(timeout, deadline=deadline)

    req_headers = dict(headers) if headers else {}
    if json_body is not None:
        req_body: bytes | str | None = dumps_bytes(json_body)
        if not any(k.lower() == "content-type" for k in req_headers):
            req_headers["Content-Type"] = "application/json"
    else:
        req_body = content
    req_len = len(req_body) if isinstance(req_body, (bytes, bytearray)) else (
        len(req_body.encode("utf-8")) if isinstance(req_body, str) else 0
    )
    timing = HTTP_TIMING.get()
    if timing is not None:
        timing["request_started_at"] = time.monotonic()
        timing["request_bytes"] = req_len

    try:
        with stream_request(
            method,
            url,
            headers=req_headers,
            content=req_body,
            timeout=effective_timeout,
            deadline=deadline,
            cancel_event=cancel_event,
            proxy=proxy,
            follow_redirects=follow_redirects,
            client=client,
        ) as response:
            status = response.status_code
            resp_headers = {str(k): str(v) for k, v in response.headers.items()}
            is_error = status >= 400 or (300 <= status < 400 and not follow_redirects)
            if timing is not None:
                timing["status_code"] = status
                if is_error:
                    timing["error_at"] = time.monotonic()
                    timing["error"] = "http_status"
                else:
                    timing["headers_at"] = time.monotonic()
            body = read_bounded_bytes(
                response,
                max_bytes=max_bytes,
                deadline=deadline,
                cancel_event=cancel_event,
                _timing=None if is_error else timing,
            )
            if timing is not None and not is_error:
                timing["ended_at"] = time.monotonic()
                timing["response_bytes"] = len(body)
            return status, resp_headers, body
    except Exception as exc:
        if timing is not None and "error" not in timing:
            timing["error_at"] = time.monotonic()
            timing["error"] = type(exc).__name__
        raise


__all__ = [
    "HTTP_TIMING",
    "MAX_ERROR_BODY_BYTES",
    "MAX_HTTP_BODY_BYTES",
    "RETRYABLE_STATUS_CODES",
    "RequestCancelledError",
    "classify_http_status",
    "close_pooled_clients",
    "current_timing",
    "get_client",
    "http_request_timeout",
    "jittered_backoff",
    "openai_chat_base",
    "parse_retry_after",
    "proxy_for_url",
    "read_bounded_bytes",
    "request_bytes",
    "sleep_with_cancel",
    "stream_request",
]
