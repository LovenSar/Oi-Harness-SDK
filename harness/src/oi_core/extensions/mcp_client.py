"""Minimal stdio MCP client for local tool servers.

The client deliberately supports only the lifecycle the runtime needs:
initialize, tools/list and tools/call.  It never accepts a remote URL, so a
local experiment cannot silently turn into a network service by configuration.
"""
from __future__ import annotations

from collections import deque
import json
import os
import signal
import subprocess
import threading
import time
from collections.abc import Mapping

from .mcp_errors import MCPError, MCPSessionError
from .mcp_http import MCPHttpClient
from .mcp_lifecycle import (
    ConnectionLifecycle,
    ConnectionUnavailable,
    MCPProtocolMethodsMixin,
)
from .mcp_sdk import MCPInProcessClient
from .mcp_sse import MCPSseClient
from .mcp_ws import MCPWebSocketClient


SAFE_ENV_KEYS = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TERM",
    "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "COMSPEC", "PATHEXT",
    "VIRTUAL_ENV", "PYTHONPATH", "PYTHONIOENCODING", "PYTHONUTF8", "NODE_PATH",
})
_STDERR_MAX_LINES = 40
_STDERR_MAX_BYTES = 4096


class MCPClient(MCPProtocolMethodsMixin):
    def __init__(self, command: list[str], timeout: float = 10.0, env: dict | None = None,
                 *, max_pending_requests: int = 32,
                 maximum_message_chars: int = 1_000_000,
                 lifecycle: ConnectionLifecycle | None = None,
                 client_capabilities: dict | None = None,
                 client_info: dict | None = None,
                 protocol_version: str | None = None,
                 notification_handler=None,
                 request_handler=None):
        if not command:
            raise ValueError("MCP command is required")
        if type(max_pending_requests) is not int or not 1 <= max_pending_requests <= 256:
            raise ValueError("max_pending_requests must be an integer from 1 to 256")
        if (type(maximum_message_chars) is not int
                or not 1024 <= maximum_message_chars <= 16_000_000):
            raise ValueError("maximum_message_chars must be an integer from 1024 to 16000000")
        self.command = list(command)
        self.timeout = float(timeout)
        self.env = env
        self.max_pending_requests = max_pending_requests
        self.maximum_message_chars = maximum_message_chars
        self.process: subprocess.Popen | None = None
        self._pending: dict[int, dict | None] = {}
        self._condition = threading.Condition()
        self._write_lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._reader_error = ""
        self._reader: threading.Thread | None = None
        self._stderr_lock = threading.Lock()
        self._stderr_buffer: deque[str] = deque(maxlen=_STDERR_MAX_LINES)
        self._stderr_reader: threading.Thread | None = None
        self._next_id = 0
        self._started = False
        self.session_invalid = False
        self.lifecycle = lifecycle or ConnectionLifecycle()
        self._configure_protocol(
            client_capabilities=client_capabilities,
            client_info=client_info,
            protocol_version=protocol_version,
            notification_handler=notification_handler,
            request_handler=request_handler,
        )

    @property
    def connection_state(self):
        return self.lifecycle.state

    def _unavailable(self, exc: ConnectionUnavailable) -> MCPError:
        return MCPError(str(exc))

    def disable(self) -> None:
        """Close the process and refuse further calls until ``enable``."""
        self.lifecycle.disable()
        self.close()

    def enable(self) -> dict:
        """Allow calls again and re-run ``initialize``."""
        self.lifecycle.enable()
        self.session_invalid = False
        return self.initialize()

    def start(self) -> None:
        with self._start_lock:
            if self._started:
                return
            with self._condition:
                if self._pending:
                    raise MCPError("cannot restart MCP client while requests are pending")
                self._reader_error = ""
            with self._stderr_lock:
                self._stderr_buffer.clear()
            environment = {
                key: value for key, value in os.environ.items() if key in SAFE_ENV_KEYS
            }
            if self.env:
                environment.update({str(key): str(value) for key, value in self.env.items()})
            try:
                self.process = subprocess.Popen(
                    self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True, bufsize=1, env=environment,
                    start_new_session=(os.name != "nt"))
            except OSError as exc:
                raise MCPError(f"MCP process could not start: {type(exc).__name__}") from exc
            process = self.process
            self._started = True
            self._stderr_reader = threading.Thread(
                target=self._read_stderr, args=(process,), daemon=True)
            self._stderr_reader.start()
            self._reader = threading.Thread(
                target=self._read_stdout, args=(process,), daemon=True)
            self._reader.start()

    def _read_stderr(self, process: subprocess.Popen) -> None:
        assert process.stderr
        try:
            while True:
                line = process.stderr.readline(1024)
                if not line:
                    break
                text = line.rstrip("\r\n")
                if not text:
                    continue
                with self._stderr_lock:
                    self._stderr_buffer.append(text)
        except (OSError, ValueError):
            pass

    def _stderr_tail(self, *, wait: bool = False) -> str:
        if wait:
            stderr_reader = self._stderr_reader
            if (stderr_reader is not None
                    and stderr_reader is not threading.current_thread()
                    and stderr_reader.is_alive()):
                stderr_reader.join(timeout=0.2)
        with self._stderr_lock:
            lines = list(self._stderr_buffer)
        if not lines:
            return ""
        tail = "\n".join(lines)
        if len(tail) > _STDERR_MAX_BYTES:
            tail = tail[-_STDERR_MAX_BYTES:]
        return tail

    def _with_stderr(self, message: str, *, wait: bool = False) -> str:
        tail = self._stderr_tail(wait=wait)
        if not tail:
            return message
        return f"{message}; stderr: {tail}"

    def _read_stdout(self, process: subprocess.Popen) -> None:
        assert process.stdout
        error = "MCP server closed its output"
        try:
            while True:
                line = process.stdout.readline(self.maximum_message_chars + 1)
                if not line:
                    break
                if len(line.rstrip("\r\n")) > self.maximum_message_chars:
                    error = "MCP message exceeds size limit"
                    try:
                        process.terminate()
                    except OSError:
                        pass
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                request_id = message.get("id")
                if (type(request_id) is not int or "method" in message
                        or not ({"result", "error"} & message.keys())):
                    # This client does not subscribe to notifications or
                    # support server-initiated requests, so it stores neither.
                    continue
                with self._condition:
                    if request_id in self._pending:
                        self._pending[request_id] = message
                        self._condition.notify_all()
        except (OSError, ValueError) as exc:
            error = f"MCP response reader failed: {type(exc).__name__}"
        finally:
            with self._condition:
                if not self._reader_error:
                    self._reader_error = error
                self._condition.notify_all()

    def _send(self, payload: dict) -> None:
        process = self.process
        if not process or not process.stdin:
            raise MCPError("MCP process is not running")
        try:
            with self._write_lock:
                if self.process is not process:
                    raise MCPError("MCP client is closed")
                process.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                process.stdin.flush()
        except MCPError:
            raise
        except OSError as exc:
            self.session_invalid = True
            raise MCPSessionError(
                self._with_stderr(f"MCP session invalidated: write failed: {exc}", wait=True)
            ) from exc

    def notify(self, method: str, params: dict | None = None) -> None:
        self.start()
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def request(self, method: str, params: dict | None = None) -> dict:
        if self.session_invalid and method != "initialize":
            raise MCPSessionError("MCP session is invalid; refusing to replay the call")
        self.start()
        reader_error = ""
        with self._condition:
            if self._reader_error:
                self.session_invalid = True
                reader_error = self._reader_error
            else:
                if len(self._pending) >= self.max_pending_requests:
                    raise MCPError("MCP in-flight request limit reached")
                self._next_id += 1
                request_id = self._next_id
                self._pending[request_id] = None
        if reader_error:
            raise MCPSessionError(
                self._with_stderr(
                    f"MCP session invalidated: {reader_error}",
                    wait=(reader_error != "MCP client is closed"),
                )
            )
        try:
            self._send({"jsonrpc": "2.0", "id": request_id, "method": method,
                        "params": params or {}})
        except MCPError:
            with self._condition:
                self._pending.pop(request_id, None)
                self._condition.notify_all()
            raise
        deadline = time.monotonic() + self.timeout
        timed_out = False
        with self._condition:
            while True:
                message = self._pending.get(request_id)
                if message is not None:
                    self._pending.pop(request_id, None)
                    break
                if self._reader_error:
                    self._pending.pop(request_id, None)
                    self.session_invalid = True
                    reader_error = self._reader_error
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._pending.pop(request_id, None)
                    self.session_invalid = True
                    timed_out = True
                    break
                self._condition.wait(remaining)
        if reader_error:
            raise MCPSessionError(
                self._with_stderr(
                    f"MCP session invalidated: {reader_error}",
                    wait=(reader_error != "MCP client is closed"),
                )
            )
        if timed_out:
            raise MCPSessionError(
                self._with_stderr(f"MCP session invalidated: request timed out: {method}")
            )
        if "error" in message:
            raise MCPError(str(message.get("error")))
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    def _initialize_raw(self) -> dict:
        if self.session_invalid:
            self.close()
            self.session_invalid = False
        result = self._record_initialize_result(
            self.request("initialize", self._initialize_params())
        )
        self.notify("notifications/initialized")
        return result

    def initialize(self) -> dict:
        try:
            return self.lifecycle.run_idempotent(self._initialize_raw)
        except ConnectionUnavailable as exc:
            raise self._unavailable(exc) from exc

    def _list_tools_raw(self) -> list[dict]:
        if self.session_invalid:
            self._initialize_raw()
        result = self.request("tools/list")
        tools = result.get("tools")
        return [tool for tool in tools if isinstance(tool, dict)] if isinstance(tools, list) else []

    def list_tools(self) -> list[dict]:
        try:
            return self.lifecycle.run_idempotent(self._list_tools_raw)
        except ConnectionUnavailable as exc:
            raise self._unavailable(exc) from exc

    def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        try:
            return self.lifecycle.invoke_once(
                lambda: self.request("tools/call", {"name": name, "arguments": arguments or {}}))
        except ConnectionUnavailable as exc:
            raise self._unavailable(exc) from exc

    @staticmethod
    def _terminate_process(process: subprocess.Popen) -> None:
        if os.name != "nt":
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except OSError:
                pass
        try:
            process.terminate()
        except OSError:
            pass

    @staticmethod
    def _kill_process(process: subprocess.Popen) -> None:
        if os.name != "nt":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                pass
        try:
            process.kill()
        except OSError:
            pass

    def close(self) -> None:
        with self._start_lock:
            process, self.process = self.process, None
            self._started = False
            reader = self._reader
            self._reader = None
            stderr_reader = self._stderr_reader
            self._stderr_reader = None
            with self._condition:
                self._reader_error = "MCP client is closed"
                self._condition.notify_all()
        if process is None:
            return
        try:
            if process.stdin:
                try:
                    with self._write_lock:
                        process.stdin.close()
                except OSError:
                    pass
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self._terminate_process(process)
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self._kill_process(process)
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            for stream in (process.stdout, process.stderr):
                if stream:
                    try:
                        stream.close()
                    except OSError:
                        pass
            for thread in (reader, stderr_reader):
                if thread is not None and thread is not threading.current_thread():
                    thread.join(timeout=1)

    def __enter__(self) -> "MCPClient":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


_KNOWN_TRANSPORTS = frozenset({"stdio", "http", "streamable", "ws", "sse", "sdk"})


def open_mcp_client(config: Mapping, *, lifecycle: ConnectionLifecycle | None = None):
    """Build the matching MCP client from one config mapping.

    Selection rules (first match wins):

    - ``{"command": [...]}``: local stdio subprocess.
    - ``{"url": "ws://..."}`` / ``"wss://..."``: WebSocket transport.
    - ``{"transport": "sse"}`` or ``{"sse_url": "..."}``: legacy HTTP+SSE.
    - ``{"transport": "sdk"}`` or ``{"handler": ...}``: in-process handler.
    - ``{"url": "http://..."}`` / ``"https://..."``: Streamable HTTP.

    ``token``, ``headers``, ``timeout`` and ``maximum`` are forwarded to the
    selected client.  The transports are mutually exclusive: ``url`` with
    ``command``, ``sse_url`` with ``handler``, ``handler`` with ``url`` /
    ``command``, several transport fields, or an unknown ``transport`` value are
    configuration errors, never silently resolved in favor of one transport.
    """
    if not isinstance(config, Mapping):
        raise TypeError("MCP config must be a mapping")

    url = str(config.get("url") or "").strip()
    command = config.get("command")
    sse_url = str(config.get("sse_url") or "").strip()
    handler = config.get("handler")
    transport = str(config.get("transport") or "").strip().lower()

    if transport and transport not in _KNOWN_TRANSPORTS:
        raise ValueError(f"unknown MCP transport {transport!r}")
    if url and command:
        raise ValueError("MCP config must set exactly one of url or command")
    if sse_url and handler:
        raise ValueError("MCP config must not set both sse_url and handler")
    if sse_url and url:
        raise ValueError("MCP config must set exactly one of url or sse_url")
    if handler and (url or command):
        raise ValueError("MCP config must not set handler alongside url or command")
    if handler and transport and transport != "sdk":
        raise ValueError(f"MCP config handler is incompatible with transport {transport!r}")
    if command and sse_url:
        raise ValueError("MCP config must not set command alongside sse_url")
    if command and transport and transport != "stdio":
        raise ValueError(f"MCP command is incompatible with transport {transport!r}")
    if sse_url and transport and transport != "sse":
        raise ValueError(f"MCP sse_url is incompatible with transport {transport!r}")
    if transport == "stdio" and (url or sse_url or handler):
        raise ValueError("MCP transport 'stdio' requires only command")
    if transport == "sdk" and (url or command or sse_url):
        raise ValueError("MCP transport 'sdk' requires only handler")

    timeout = float(config.get("timeout", 60))
    token = str(config.get("token") or "")
    headers = config.get("headers")
    maximum = config.get("maximum")
    protocol_kwargs = {
        "client_capabilities": config.get("client_capabilities"),
        "client_info": config.get("client_info"),
        "protocol_version": config.get("protocol_version"),
        "notification_handler": config.get("notification_handler"),
        "request_handler": config.get("request_handler"),
    }

    def _http_kwargs() -> dict:
        kwargs: dict = {
            "token": token, "timeout": timeout, "headers": headers,
            **protocol_kwargs,
        }
        if maximum is not None:
            kwargs["maximum"] = maximum
        return kwargs

    if transport == "stdio":
        if not command:
            raise ValueError("MCP transport 'stdio' requires command")
        return MCPClient(list(command), timeout=float(config.get("timeout", 10)),
                         env=config.get("env"), lifecycle=lifecycle,
                         **protocol_kwargs)

    if transport == "sdk" or handler is not None:
        if handler is None:
            raise ValueError("MCP transport 'sdk' requires handler")
        return MCPInProcessClient(handler, lifecycle=lifecycle, **protocol_kwargs)

    if transport in ("http", "streamable"):
        if not url:
            raise ValueError("MCP transport 'http' requires url")
        if not url.startswith(("http://", "https://")):
            raise ValueError("MCP url must be an http(s) URL")
        return MCPHttpClient(url, lifecycle=lifecycle, **_http_kwargs())

    if transport == "ws":
        if not url:
            raise ValueError("MCP transport 'ws' requires url")
        if not url.startswith(("ws://", "wss://")):
            raise ValueError("MCP url must be a ws(s) URL")
        return MCPWebSocketClient(url, lifecycle=lifecycle, **_http_kwargs())

    if transport == "sse" or sse_url:
        target = url or sse_url
        if not target:
            raise ValueError("MCP SSE config requires url or sse_url")
        if not target.startswith(("http://", "https://")):
            raise ValueError("MCP SSE url must be an http(s) URL")
        return MCPSseClient(target, lifecycle=lifecycle, **_http_kwargs())

    # No explicit transport: derive from the URL scheme, then fall back to
    # the legacy command-only configuration.
    if url.startswith(("ws://", "wss://")):
        return MCPWebSocketClient(url, lifecycle=lifecycle, **_http_kwargs())
    if url:
        if not url.startswith(("http://", "https://")):
            raise ValueError("MCP url must be an http(s) or ws(s) URL")
        return MCPHttpClient(url, lifecycle=lifecycle, **_http_kwargs())
    if command:
        return MCPClient(list(command),
                         timeout=float(config.get("timeout", 10)),
                         env=config.get("env"), lifecycle=lifecycle,
                         **protocol_kwargs)
    raise ValueError("MCP config needs url or command")
