"""Tool executor adapter for the local chat surface."""
from __future__ import annotations

import threading
import re

from agent_runtime.contracts import ToolCall, ToolResult
from agent_runtime.tools import TOOL_SPECS, shell_exit_code, split_status_marker


MAX_TOOL_OUTPUT = 4000


_FILE_VERSION_MARKER = re.compile(r"\n(\[file-version sha256=[0-9a-f]{64}\])$")


def _clip_output(value: str, limit: int, *, preserve_file_version: bool = False,
                 preserve_status: bool = False) -> str:
    text = str(value or "")
    if len(text) <= limit:
        return text
    body = text
    tail = ""
    if preserve_file_version:
        match = _FILE_VERSION_MARKER.search(body)
        if match:
            body = body[:match.start()]
            tail += "\n" + match.group(1)
    if preserve_status:
        body, status_marker = split_status_marker(body)
        if status_marker:
            tail += "\n" + status_marker
    if not tail:
        return text[:limit] + f"\n... [{len(text) - limit} chars truncated]"
    suffix = ("\n... [file content truncated]" if preserve_file_version
              else "\n... [output truncated]")
    available = max(0, limit - len(tail) - len(suffix) - 1)
    return body[:available] + suffix + tail


class ChatToolExecutor:
    def __init__(self, chat, calls_by_id: dict | None = None,
                 results_by_id: dict | None = None):
        self.chat = chat
        self.calls_by_id = calls_by_id if calls_by_id is not None else {}
        self.results_by_id = results_by_id if results_by_id is not None else {}

    def _spec(self, name: str):
        """The spec of a tool, including the ones this chat adds."""
        specs = getattr(self.chat, "tool_specs", None)
        if isinstance(specs, dict) and name in specs:
            return specs[name]
        return TOOL_SPECS.get(name)

    def _execute(self, call: ToolCall, cancel_event: threading.Event | None = None):
        try:
            raw = self.chat._execute_tool(
                {"tool": call.name, **dict(call.arguments)}, cancel_event=cancel_event)
        except Exception as exc:
            spec = self._spec(call.name)
            effect = getattr(getattr(spec, "effect", None), "value", "unknown")
            unknown = getattr(exc, "side_effect_unknown", effect in
                              {"write", "irreversible", "unknown"})
            result = ToolResult(
                call.id, call.name, f"Error: {exc}"[:1000],
                "not_started" if not unknown and call.name == "write_file" else "failed",
                f"{type(exc).__name__}: {exc}"[:1000], unknown,
            )
            self.results_by_id[call.id] = result
            return result
        exit_code = shell_exit_code(raw) if call.name == "bash" else None
        shown = _clip_output(raw, MAX_TOOL_OUTPUT,
                              preserve_file_version=call.name in {"read_file", "write_file"},
                              preserve_status=call.name in {"bash", "bash_batch"})
        spec = self._spec(call.name)
        effect = getattr(getattr(spec, "effect", None), "value", "unknown")
        cancelled = call.name == "bash" and "[CANCELLED]" in str(raw)
        failed = str(raw).lstrip().startswith("Error:")
        not_started = failed and "[not started]" in str(raw)[:300]
        result = ToolResult(
            call.id, call.name, shown[:MAX_TOOL_OUTPUT],
            ("cancelled" if cancelled else "not_started" if not_started
             else "failed" if failed else "completed"),
            ("cancelled during execution; external effects may be partial" if cancelled
             else str(raw)[:1000] if failed else ""),
            (cancelled or (failed and not not_started))
            and effect in {"write", "irreversible", "unknown"},
            exit_code=exit_code,
        )
        self.results_by_id[call.id] = result
        return result

    def execute(self, call: ToolCall):
        return self._execute(call)

    def execute_with_cancel(self, call: ToolCall, cancel_event: threading.Event):
        return self._execute(call, cancel_event)
