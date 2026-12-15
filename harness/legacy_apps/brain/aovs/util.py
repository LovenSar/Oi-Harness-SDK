from __future__ import annotations
import hashlib
import json
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

try:
    from oi_core.storage.atomic import atomic_json as _atomic_json
except ImportError:
    _atomic_json = None

class AppError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "invalid_request"):
        super().__init__(message)
        self.status, self.code = status, code


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def uid(prefix: str) -> str:
    return prefix + uuid.uuid4().hex[:12]


def dumps(x: Any) -> str:
    return json.dumps(x, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(x: str | bytes) -> str:
    return hashlib.sha256(x.encode("utf-8") if isinstance(x, str) else x).hexdigest()


def read_bytes_limited(path: Path, maximum: int, message: str = "文件超出读取限制") -> bytes:
    """Enforce the byte limit while reading, including files that grow after stat."""
    with path.open("rb") as stream:
        raw = stream.read(maximum + 1)
    if len(raw) > maximum:
        raise AppError(message, 413)
    return raw


def atomic_json(path: Path, value: Any) -> None:
    if _atomic_json is not None:
        _atomic_json(path, value, mode=0o600, indent=2, default=None, _os=os)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".save-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(name, 0o600)
        except OSError:
            pass
        os.replace(name, path)
        if os.name == "posix":
            parent_fd = os.open(
                path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            )
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def require_text(value: Any, name: str, maximum: int = 10000, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise AppError(f"{name} 必须是{'可为空的' if allow_empty else '非空'}文本")
    if len(value) > maximum or "\x00" in value:
        raise AppError(f"{name} 超过 {maximum} 字符或包含空字符")
    return value


def integer(value: Any, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise AppError(f"{name} 必须是 {low} 到 {high} 的整数")
    return value


def safe_workspace_path(root: Path, relative: str) -> Path:
    require_text(relative, "path", 500)
    # Apply Windows restrictions on every platform; do not follow symbolic links.
    normalized = relative.replace("\\", "/")
    parts = normalized.split("/")
    if normalized.startswith("/") or any(p in ("", ".", "..") for p in parts):
        raise AppError("只允许工作区内的相对路径")
    for part in parts:
        stem = part.split(".")[0].upper()
        if (re.search(r'[<>:"|?*\x00-\x1f]', part) or part.endswith((" ", "."))
                or stem in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1,10)), *(f"LPT{i}" for i in range(1,10))}
                or part.lower() in {".git", ".env", "secrets.json"}):
            raise AppError("路径包含保留名称、敏感文件或非法字符")
    root = root.resolve()
    current = root
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise AppError("工作区不允许符号链接")
    try:
        current.resolve().relative_to(root)
    except ValueError:
        raise AppError("路径超出工作区")
    return current


def text_tokens(text: str) -> int:
    """Deliberately conservative byte-based budget proxy, NOT an exact tokenizer."""
    return len(text.encode("utf-8")) + 16


def short_error(error: Exception) -> str:
    return f"{type(error).__name__}: {str(error)[:1200]}"
