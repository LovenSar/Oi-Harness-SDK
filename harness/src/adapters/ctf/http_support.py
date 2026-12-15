"""Bounded credential-bearing HTTP requests. Redirects never forward credentials.

This module is a CTF-facing compatibility facade over :mod:`oi_core.transport.http`
and :mod:`oi_core.transport.json_codec`, preserving all legacy ``http_support``
symbols, exceptions, and timing semantics while running on pooled ``httpx``.
"""
from __future__ import annotations

import http.client
import io
import math
import ssl
import time
import urllib.error
from urllib.parse import urlsplit

import httpx

from oi_core.transport.http import (
    HTTP_TIMING,
    MAX_ERROR_BODY_BYTES,
    MAX_HTTP_BODY_BYTES,
    _find_in_chain,
    current_timing,
    http_request_timeout,
    openai_chat_base,
    proxy_for_url,
    read_bounded_bytes,
    stream_request,
)
from oi_core.transport.json_codec import dumps_bytes, loads


def _read_error_snippet(response: httpx.Response, limit: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    try:
        for chunk in response.iter_bytes():
            if not chunk:
                continue
            piece = chunk[: limit - total]
            if piece:
                chunks.append(piece)
                total += len(piece)
            if total >= limit:
                break
        return b"".join(chunks)
    except Exception:
        return b""


def _request(url, token, method, body, timeout, maximum, accept, extra_headers=None):
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        raise ValueError("invalid API URL")
    if type(timeout) not in {int, float} or not 0 < timeout < math.inf:
        raise ValueError("timeout must be a positive finite number")
    if type(maximum) is not int or maximum < 1:
        raise ValueError("maximum must be a positive integer")
    headers = {
        "Content-Type": "application/json",
        "Accept": accept,
        "User-Agent": "Mozilla/5.0 (compatible; TPCTF-Agent/1.0)",
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    for name, value in (extra_headers or {}).items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise ValueError("extra headers must be text")
        if any(char in name or char in value for char in "\r\n"):
            raise ValueError("extra headers must not contain line breaks")
        if name.lower() in {"authorization", "content-type", "accept"}:
            raise ValueError("extra headers must not override request headers")
        headers[name] = value

    data = dumps_bytes(body, allow_nan=False) if body is not None else None
    timing = HTTP_TIMING.get()
    if timing is not None:
        timing["request_started_at"] = time.monotonic()
        timing["request_bytes"] = len(data or b"")

    # timeout 是「网络读写预算」：约束连接、TLS、响应头与响应体，不约束连接
    # 准备（构建连接池客户端与 TLS 上下文）。准备是一次性开销，Windows 上首次
    # 加载 CA 证书包约 300ms，把它算进预算会让 180ms 的请求在 CONNECT 还没
    # 发出时就已经到期。stream_request 拥有网络阶段的截止时间，并通过请求
    # tracker 暴露给响应体读取，所以这里不再自己造一个绝对时间戳。
    try:
        with stream_request(
            method,
            url,
            headers=headers,
            content=data,
            timeout=float(timeout),
            follow_redirects=False,
        ) as response:
            status = response.status_code
            if status >= 300:
                if timing is not None:
                    timing["status_code"] = status
                    timing["error_at"] = time.monotonic()
                    timing["error"] = "http_status"
                error_body = _read_error_snippet(
                    response, min(maximum, MAX_ERROR_BODY_BYTES)
                )
                msg = http.client.HTTPMessage()
                for key, val in response.headers.items():
                    msg[key] = val
                fp = io.BytesIO(b"")
                fp.close()
                err = urllib.error.HTTPError(
                    url,
                    status,
                    response.reason_phrase or "",
                    msg,
                    fp,
                )
                err.response_body = error_body
                raise err

            if timing is not None:
                timing["headers_at"] = time.monotonic()
                timing["status_code"] = status
            raw = read_bounded_bytes(
                response,
                max_bytes=maximum,
                _timing=timing,
            )
            if timing is not None:
                timing["ended_at"] = time.monotonic()
                timing["response_bytes"] = len(raw)
            return raw
    except urllib.error.HTTPError:
        raise
    except TimeoutError as exc:
        if timing is not None and "error" not in timing:
            timing["error_at"] = time.monotonic()
            timing["error"] = type(exc).__name__
        raise
    except httpx.TransportError as exc:
        if timing is not None and "error" not in timing:
            timing["error_at"] = time.monotonic()
            timing["error"] = type(exc).__name__
        if _find_in_chain(exc, TimeoutError) is not None:
            raise TimeoutError(str(exc)) from exc
        ssl_exc = _find_in_chain(exc, ssl.SSLCertVerificationError)
        if ssl_exc is not None:
            raise urllib.error.URLError(ssl_exc) from exc
        raise urllib.error.URLError(exc.__cause__ or exc) from exc
    except Exception as exc:
        if timing is not None and "error" not in timing:
            timing["error_at"] = time.monotonic()
            timing["error"] = type(exc).__name__
        raise


def request_bytes(url, token, method="GET", body=None, timeout=30, maximum=32 * 1024 * 1024):
    """Send an optional JSON body and return a bounded raw response (e.g. an attachment)."""
    return _request(url, token, method, body, timeout, maximum, "*/*")


def request_json(url, token, method="GET", body=None, timeout=30, maximum=8 * 1024 * 1024,
                 headers=None):
    raw = _request(url, token, method, body, timeout, maximum, "application/json",
                   extra_headers=headers)
    value = loads(raw or b"{}")
    if not isinstance(value, dict):
        raise ValueError("API response must be a JSON object")
    return value


def request_raw(url, token, method="GET", body=None, timeout=30, maximum=8 * 1024 * 1024,
                headers=None, accept="application/json"):
    """Send an optional JSON body and return bounded raw response bytes.

    Unlike :func:`request_bytes`, caller headers are allowed while the
    credential, content-type, and accept headers stay reserved. Unlike
    :func:`request_json`, the response shape is left to the caller.
    """
    return _request(url, token, method, body, timeout, maximum, accept,
                    extra_headers=headers)


def request_json_any(url, token, method="GET", body=None, timeout=30,
                     maximum=8 * 1024 * 1024, headers=None):
    """Send a request and return any JSON value, including a bare array."""
    raw = request_raw(url, token, method, body, timeout, maximum,
                      headers=headers)
    return loads(raw or b"{}")


__all__ = [
    "HTTP_TIMING",
    "MAX_HTTP_BODY_BYTES",
    "current_timing",
    "http_request_timeout",
    "openai_chat_base",
    "proxy_for_url",
    "request_bytes",
    "request_json",
    "request_json_any",
    "request_raw",
]
