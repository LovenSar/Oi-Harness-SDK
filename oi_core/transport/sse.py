"""Server-Sent Events (SSE) line and JSON frame parsers."""
from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any

from .json_codec import loads


def _decode_line(raw: str | bytes) -> str:
    if isinstance(raw, (bytes, bytearray, memoryview)):
        return bytes(raw).decode("utf-8", "replace")
    return raw


def iter_sse_events(lines: Iterable[str | bytes]) -> Iterator[tuple[str | None, str]]:
    """Parse SSE lines into ``(event, data)`` pairs.

    Follows the WHATWG EventSource framing rules:
    - Comment lines starting with ``:`` are ignored.
    - At most one leading space after ``:`` is stripped from field values.
    - Multiple ``data:`` lines within one frame are joined with ``\\n``.
    - A blank line dispatches the buffered frame (if any ``data:`` was seen).
    - Any buffered frame at EOF is flushed cleanly.
    """
    event_type: str | None = None
    data_lines: list[str] = []

    for raw_line in lines:
        line = _decode_line(raw_line).rstrip("\r\n")
        if line == "":
            if data_lines:
                yield event_type, "\n".join(data_lines)
            event_type = None
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        if ":" in line:
            field, rest = line.split(":", 1)
            value = rest[1:] if rest.startswith(" ") else rest
        else:
            field, value = line, ""
        if field == "event":
            event_type = value or None
        elif field == "data":
            data_lines.append(value)

    if data_lines:
        yield event_type, "\n".join(data_lines)


def iter_sse_json(
    lines: Iterable[str | bytes],
    *,
    skip_invalid: bool = False,
) -> Iterator[tuple[str | None, Any]]:
    """Yield ``(event, parsed_json)`` frames from an SSE line stream.

    Empty data payloads and OpenAI-style ``[DONE]`` sentinel frames are
    skipped cleanly without raising JSON decode errors.  When
    ``skip_invalid=True``, malformed JSON frames are also skipped instead of
    raising ``ValueError``.
    """
    for event_type, data in iter_sse_events(lines):
        stripped = data.strip()
        if not stripped or stripped == "[DONE]":
            continue
        try:
            payload = loads(data)
        except ValueError:
            if skip_invalid:
                continue
            raise
        yield event_type, payload


__all__ = ["iter_sse_events", "iter_sse_json"]
