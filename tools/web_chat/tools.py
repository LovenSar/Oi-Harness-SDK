"""Small, dependency-free tool executor for the web console.

Only tools declared in ``oi_core.tools.TOOL_SPECS`` are accepted. Writes are
confined to the workspace; bash runs with the workspace as its cwd.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from oi_core.contracts import ToolCall, ToolResult

DEFAULT_TIMEOUT = 60
OUTPUT_LIMIT = 12_000


@lru_cache(maxsize=1)
def _bash_executable() -> str | None:
    """Locate a real bash, so Windows does not silently fall back to cmd.exe.

    ``shell=True`` runs ``COMSPEC`` (cmd.exe) on Windows, where single quotes
    and ``$VAR`` are literal text.  Models write POSIX commands for a tool
    named bash, so every quoted URL or variable expanded the wrong way.
    """
    found = shutil.which("bash")
    if found:
        return found
    if os.name != "nt":
        return None
    for root in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if not root:
            continue
        for relative in ("Git/bin/bash.exe", "Git/usr/bin/bash.exe"):
            candidate = Path(root) / relative
            if candidate.is_file():
                return str(candidate)
    return None


def _decode(data: bytes) -> str:
    """Windows tools mix UTF-8 and GBK; try both before replacing."""
    if not data:
        return ""
    for encoding in ("utf-8", "gbk"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _fail(call: ToolCall, error: str, status: str = "failed") -> ToolResult:
    return ToolResult(call_id=call.id, name=call.name, output="",
                      status=status, error=error)


def _clip(text: str, limit: int = OUTPUT_LIMIT) -> str:
    return text if len(text) <= limit else text[:limit] + f"\n…[truncated {len(text) - limit} chars]"


class WebToolExecutor:
    """Dispatch bash/read_file/write_file/list_dir inside one workspace."""

    def __init__(self, workspace: Path, *, allow_write: bool = True) -> None:
        self.workspace = Path(workspace).resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.allow_write = allow_write
        # Set by ChatSession once its bridge exists; None disables the tool.
        self.subagent_bridge = None

    def _resolve(self, value: Any) -> Path:
        candidate = Path(str(value))
        if not candidate.is_absolute():
            candidate = self.workspace / candidate
        resolved = candidate.resolve()
        if resolved != self.workspace and self.workspace not in resolved.parents:
            raise ValueError(f"path escapes workspace: {value}")
        return resolved

    def execute(self, call: ToolCall) -> ToolResult:
        handler = {
            "bash": self._bash,
            "read_file": self._read_file,
            "write_file": self._write_file,
            "list_dir": self._list_dir,
            "subagent": self._subagent,
        }.get(call.name)
        if handler is None:
            return _fail(call, f"unknown tool: {call.name}", "rejected")
        try:
            return handler(call, call.arguments)
        except Exception as exc:  # the kernel records the message as the result
            return _fail(call, f"{type(exc).__name__}: {exc}")

    def _bash(self, call: ToolCall, args: Mapping[str, Any]) -> ToolResult:
        command = str(args.get("command") or "").strip()
        if not command:
            return _fail(call, "command is required")
        timeout = int(args.get("timeout") or DEFAULT_TIMEOUT)
        timeout = max(1, min(timeout, 600))
        bash = _bash_executable()
        if bash:
            finished = subprocess.run(
                [bash, "-lc", command], cwd=str(self.workspace),
                timeout=timeout, capture_output=True)
        else:
            finished = subprocess.run(
                command, shell=True, cwd=str(self.workspace), timeout=timeout,
                capture_output=True)
        body = _decode(finished.stdout or b"")
        stderr = _decode(finished.stderr or b"")
        if stderr:
            body += ("\n[stderr]\n" if body else "[stderr]\n") + stderr
        return ToolResult(call_id=call.id, name=call.name, output=_clip(body),
                          status="completed" if finished.returncode == 0 else "failed",
                          error="" if finished.returncode == 0 else f"exit {finished.returncode}",
                          exit_code=finished.returncode)

    def _read_file(self, call: ToolCall, args: Mapping[str, Any]) -> ToolResult:
        path = self._resolve(args.get("path"))
        if not path.is_file():
            return _fail(call, f"not a file: {args.get('path')}")
        max_chars = int(args.get("max_chars") or 20_000)
        text = path.read_text(encoding="utf-8", errors="replace")
        return ToolResult(call_id=call.id, name=call.name,
                          output=_clip(text, max(1, min(max_chars, 100_000))))

    def _write_file(self, call: ToolCall, args: Mapping[str, Any]) -> ToolResult:
        if not self.allow_write:
            return _fail(call, "writes are disabled", "rejected")
        path = self._resolve(args.get("path"))
        content = args.get("content")
        if not isinstance(content, str):
            return _fail(call, "content must be a string")
        expected = args.get("expected_sha256")
        if expected:
            import hashlib
            current = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""
            if current != str(expected):
                return _fail(call, "expected_sha256 does not match", "rejected")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return ToolResult(call_id=call.id, name=call.name,
                          output=f"wrote {len(content)} chars to {path}")

    def _subagent(self, call: ToolCall, args: Mapping[str, Any]) -> ToolResult:
        bridge = self.subagent_bridge
        if bridge is None:
            return _fail(call, "subagent dispatch is not available in this session",
                         "rejected")
        from oi_core.tasks.subagent import SubagentRequest
        from .subagents import subagent_receipt_text
        request = SubagentRequest(
            task=str(args.get("task") or ""),
            label=str(args.get("label") or ""),
            max_turns=int(args.get("max_turns") or 0),
            max_request_attempts=(int(args["max_request_attempts"])
                                  if args.get("max_request_attempts") else None),
            max_model_tokens=(int(args["max_model_tokens"])
                              if args.get("max_model_tokens") else None))
        receipt = bridge.dispatch(request)
        return ToolResult(call_id=call.id, name=call.name,
                          output=_clip(subagent_receipt_text(receipt)))

    def _list_dir(self, call: ToolCall, args: Mapping[str, Any]) -> ToolResult:
        path = self._resolve(args.get("path") or ".")
        if not path.is_dir():
            return _fail(call, f"not a directory: {args.get('path')}")
        entries = sorted(path.iterdir(), key=lambda item: (item.is_file(), item.name))
        lines = [("d " if item.is_dir() else "f ") + item.name for item in entries[:500]]
        return ToolResult(call_id=call.id, name=call.name, output="\n".join(lines))
