"""Fast JSON serialization and deserialization powered by ``orjson``."""
from __future__ import annotations

import json
import math
import re
from typing import Any, Mapping

import orjson

_BIG_INT_BYTES_RE = re.compile(rb"-?\d{16,}")
_BIG_INT_STR_RE = re.compile(r"-?\d{16,}")


def _reject_nonfinite(obj: Any) -> None:
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            raise ValueError("Out of range float values are not JSON compliant")
        return
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            _reject_nonfinite(key)
            _reject_nonfinite(value)
        return
    if isinstance(obj, (list, tuple)):
        for item in obj:
            _reject_nonfinite(item)


def dumps_bytes(
    obj: Any,
    *,
    indent: bool = False,
    sort_keys: bool = False,
    allow_nan: bool = True,
) -> bytes:
    """Serialize *obj* to UTF-8 JSON bytes using ``orjson`` with stdlib fallback.

    Falls back to stdlib :func:`json.dumps` on ``TypeError`` (for example,
    integers exceeding 64-bit range or dictionaries with non-``str`` keys).
    """
    if not allow_nan:
        _reject_nonfinite(obj)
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
            allow_nan=allow_nan,
            separators=None if indent else (",", ":"),
        ).encode("utf-8")


def dumps(
    obj: Any,
    *,
    indent: bool = False,
    sort_keys: bool = False,
    allow_nan: bool = True,
) -> str:
    """Serialize *obj* to a JSON string using ``orjson`` with stdlib fallback."""
    return dumps_bytes(
        obj, indent=indent, sort_keys=sort_keys, allow_nan=allow_nan
    ).decode("utf-8")


def loads(data: bytes | bytearray | memoryview | str) -> Any:
    """Deserialize JSON from ``bytes``-like input or ``str`` cleanly preserving large ints."""
    if isinstance(data, str):
        if _BIG_INT_STR_RE.search(data):
            return json.loads(data)
        return orjson.loads(data)
    if _BIG_INT_BYTES_RE.search(data):
        return json.loads(bytes(data).decode("utf-8"))
    return orjson.loads(data)


__all__ = ["dumps", "dumps_bytes", "loads"]
