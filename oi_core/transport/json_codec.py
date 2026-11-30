"""Fast JSON serialization and deserialization powered by ``orjson``."""
from __future__ import annotations

import json
from typing import Any

import orjson


def dumps_bytes(
    obj: Any,
    *,
    indent: bool = False,
    sort_keys: bool = False,
) -> bytes:
    """Serialize *obj* to UTF-8 JSON bytes using ``orjson`` with stdlib fallback.

    Falls back to stdlib :func:`json.dumps` on ``TypeError`` (for example,
    integers exceeding 64-bit range or dictionaries with non-``str`` keys).
    """
    option = 0
    if indent:
        option |= orjson.OPT_INDENT_2
    if sort_keys:
        option |= orjson.OPT_SORT_KEYS
    try:
        return orjson.dumps(obj, option=option)
    except TypeError:
        return json.dumps(
            obj,
            ensure_ascii=False,
            indent=2 if indent else None,
            sort_keys=sort_keys,
            separators=None if indent else (",", ":"),
        ).encode("utf-8")


def dumps(
    obj: Any,
    *,
    indent: bool = False,
    sort_keys: bool = False,
) -> str:
    """Serialize *obj* to a JSON string using ``orjson`` with stdlib fallback."""
    return dumps_bytes(obj, indent=indent, sort_keys=sort_keys).decode("utf-8")


def loads(data: bytes | bytearray | memoryview | str) -> Any:
    """Deserialize JSON from ``bytes``-like input or ``str`` using ``orjson``."""
    return orjson.loads(data)


__all__ = ["dumps", "dumps_bytes", "loads"]
