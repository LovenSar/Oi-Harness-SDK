"""Bounded credential-bearing HTTP requests. Redirects never forward credentials.

The deadline covers socket connect, TLS, response headers and body, including
servers that drip bytes. OS DNS resolution is synchronous and cannot be cancelled
portably; an overdue lookup is rejected before connecting when it returns.
"""
import json
import math
import time
import urllib.error
import urllib.request
from contextvars import ContextVar
from urllib.parse import urlsplit
from brain.aovs.http_transport import NoRedirect, _Deadline, _opener

HTTP_TIMING = ContextVar("http_request_timing", default=None)


def current_timing():
    """Return the optional timing sink installed for the current request."""
    return HTTP_TIMING.get()


def _request(url, token, method, body, timeout, maximum, accept, extra_headers=None):
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        raise ValueError("invalid API URL")
    if type(timeout) not in {int, float} or not 0 < timeout < math.inf:
        raise ValueError("timeout must be a positive finite number")
    if type(maximum) is not int or maximum < 1:
        raise ValueError("maximum must be a positive integer")
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
               "Accept": accept, "User-Agent": "Mozilla/5.0 (compatible; TPCTF-Agent/1.0)"}
    for name, value in (extra_headers or {}).items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise ValueError("extra headers must be text")
        if any(char in name or char in value for char in "\r\n"):
            raise ValueError("extra headers must not contain line breaks")
        if name.lower() in {"authorization", "content-type", "accept"}:
            raise ValueError("extra headers must not override request headers")
        headers[name] = value
    data = json.dumps(body, allow_nan=False).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    timing = HTTP_TIMING.get()
    if timing is not None:
        timing["request_started_at"] = time.monotonic()
        timing["request_bytes"] = len(data or b"")
    with _Deadline(timeout) as deadline:
        try:
            with _opener(deadline).open(request, timeout=deadline.remaining()) as response:
                if timing is not None:
                    timing["headers_at"] = time.monotonic()
                    timing["status_code"] = getattr(response, "status", None)
                first = response.read(1)
                if timing is not None:
                    timing["first_byte_at"] = time.monotonic()
                raw = first + response.read(maximum)
            if timing is not None:
                timing["ended_at"] = time.monotonic()
                timing["response_bytes"] = len(raw)
            deadline.remaining()
        except urllib.error.HTTPError as exc:
            if timing is not None:
                timing["status_code"] = exc.code
                timing["error_at"] = time.monotonic()
                timing["error"] = "http_status"
            try:
                exc.response_body = exc.read(min(maximum, 64 * 1024) + 1)[:64 * 1024]
            except Exception:
                exc.response_body = b""
            exc.close()
            deadline.remaining()
            raise
        except Exception as exc:
            if timing is not None:
                timing["error_at"] = time.monotonic()
                timing["error"] = type(exc).__name__
            deadline.remaining()
            raise
    if len(raw) > maximum:
        raise ValueError("API response exceeds size limit")
    return raw


def request_bytes(url, token, method="GET", body=None, timeout=30, maximum=32 * 1024 * 1024):
    """Send an optional JSON body and return a bounded raw response (e.g. an attachment)."""
    return _request(url, token, method, body, timeout, maximum, "*/*")


def request_json(url, token, method="GET", body=None, timeout=30, maximum=8 * 1024 * 1024,
                 headers=None):
    raw = _request(url, token, method, body, timeout, maximum, "application/json",
                   extra_headers=headers)
    value = json.loads(raw or b"{}")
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
    return json.loads(raw or b"{}")


def openai_chat_base(base: str) -> str:
    """把配置里的 base 归一成 OpenAI 线协议的 /v1 根。

    多家网关（MiniMax 等）把 Anthropic 兼容前缀写进 base；直接拼 /v1 会得到
    /anthropic/v1/chat/completions 这类 404 路径。worker 与 commander 共用
    这一份归一，避免两条传输路径各修各的。
    """
    base = (base or "https://api.openai.com/v1").rstrip("/")
    if "://" not in base:
        base = "https://" + base
    if base.endswith("/anthropic"):
        base = base[: -len("/anthropic")]
    if urlsplit(base).path in {"", "/"} or not (
            base.endswith("/v1") or "/v1/" in base):
        base += "/v1"
    return base
