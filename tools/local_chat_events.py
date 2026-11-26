"""Render local chat events for terminal clients."""
from __future__ import annotations

import sys


def configure_standard_streams() -> None:
    """Keep model text from aborting a run on a legacy Windows code page.

    Redirected consoles often advertise GBK.  Model responses can contain
    characters outside that code page, and a print failure inside a response
    hook is treated as a runtime error that kills an otherwise healthy run.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _write(*args, **kwargs) -> None:
    """Print event text without letting the host encoding end the run."""
    try:
        print(*args, **kwargs)
    except UnicodeEncodeError:
        target = kwargs.get("file") or sys.stdout
        encoding = getattr(target, "encoding", None) or "utf-8"
        text = " ".join(str(arg) for arg in args)
        retry = {key: value for key, value in kwargs.items() if key != "file"}
        print(text.encode(encoding, "replace").decode(encoding, "replace"), **retry)


def print_events(events: list[dict]) -> None:
    for event in events:
        kind = event.get("kind")
        if kind == "model":
            _write("\n[model]", flush=True)
        elif kind == "think":
            text = str(event.get("text") or "").strip()
            if text:
                _write("\n[think]", flush=True)
                _write(text, flush=True)
        elif kind == "error":
            _write(f"[llm error] {event.get('text', '')}")
        elif kind == "empty":
            _write("[empty reply]")
        elif kind == "answer":
            _write("\n[answer]", flush=True)
            _write(str(event.get("text", "")).strip(), flush=True)
        elif kind == "tool":
            _write(f"\n[tool] {event.get('name', '?')}", flush=True)
            detail = str(event.get("detail") or "")
            if detail:
                _write(detail, flush=True)
            _write(str(event.get("output") or ""), flush=True)
        elif kind == "note":
            _write(str(event.get("text") or ""), flush=True)
        elif kind == "you":
            _write("\n[you]", flush=True)
            _write(str(event.get("text") or ""), flush=True)
        elif kind == "queued":
            _write("\n[queued]", flush=True)
            _write(str(event.get("text") or ""), flush=True)
        elif kind == "steer":
            _write(f"\n[steer {event.get('status', '')}]", flush=True)
            _write(str(event.get("text") or ""), flush=True)
        elif kind == "steered":
            _write("\n[steered]", flush=True)
            _write(str(event.get("text") or ""), flush=True)
        elif kind == "cancel_requested":
            _write("\n[cancel requested]", flush=True)
