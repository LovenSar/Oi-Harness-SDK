"""文件工具：read_file / read_files / write_file 与路径解析、版本校验。

实现从 ``champion_agent.py`` 迁入；工作目录、脱敏、版本管理器与路径解析器
全部由入参或 ``CTFToolContext`` 显式提供。本模块不 import ``champion_agent``。

工具入口统一签名::

    def run(ctx, call: Mapping[str, Any], *, cancel_event=None, deadline=None) -> str
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from adapters.ctf.ctf_tools import _support

try:
    from oi_core.file_versions import FileVersionManager, resolve_workspace_path
except ImportError:  # pragma: no cover - 精简安装环境
    FileVersionManager = None
    resolve_workspace_path = None


def _identity(value: Any) -> Any:
    return value


def decode_file_text(data: bytes) -> str:
    """Decode a text attachment without assuming the host is UTF-8.

    Chinese competition files are often GBK, while scripts and JSON are UTF-8.
    Try the BOM-aware form first so a UTF-8 BOM does not leak into the prompt.
    """
    import locale

    encodings = ["utf-8-sig", "utf-8"]
    preferred = locale.getpreferredencoding(False)
    norm = preferred.lower().replace("-", "_") if preferred else ""
    western = {"cp1252", "windows_1252", "latin_1", "latin1", "iso8859_1", "iso_8859_1", "ascii"}
    if norm and norm not in {"utf_8", "utf8"} and norm not in western:
        encodings.append(preferred)
    encodings.append("gb18030")
    if norm in western:
        encodings.append(preferred)
    for encoding in encodings:
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "replace")


def normalize_file_content(path: Path, content: str) -> str:
    """Normalize line endings for the target file type.

    Linux targets reject CRLF scripts; Windows batch/PowerShell files still
    need CRLF. Text is always UTF-8 at the byte layer.
    """
    text = str(content)
    suffix = Path(path).suffix.lower()
    if suffix in {".bat", ".cmd", ".ps1", ".vbs", ".reg"}:
        return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def resolve_workspace_file(path: Any, work_dir: Any, *,
                           resolver: Callable[[Any, Any], Any] | None = None) -> Path:
    """Resolve file-tool paths inside the active work directory, including symlinks."""
    work_root = Path(work_dir).expanduser().resolve()
    resolver_fn = resolver if resolver is not None else resolve_workspace_path
    if resolver_fn is not None:
        return resolver_fn(work_root, path)
    try:
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = work_root / candidate
        target = candidate.resolve(strict=False)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise ValueError("path could not be resolved safely") from exc
    try:
        target.relative_to(work_root)
    except ValueError as exc:
        raise ValueError("path resolves outside the workspace") from exc
    return target


def read_file(path: Any, *, work_dir: Any = None, include_version: bool = False,
              default_work_dir: Any = None,
              redact_fn: Callable[[Any], Any] | None = None,
              version_manager: Any = None,
              resolver: Callable[[Any, Any], Any] | None = None) -> str:
    redact = redact_fn or _identity
    manager = version_manager if version_manager is not None else FileVersionManager
    try:
        work_root = _support.resolve_work_dir(work_dir, default_work_dir)
        p = resolve_workspace_file(path, work_root, resolver=resolver)
        fd = os.open(p, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise ValueError("read_file requires a regular file; use bash for devices or pipes")
            data = stream.read(96000)
            version = ""
            if include_version:
                max_version_bytes = 64 * 1024 * 1024
                if before.st_size > max_version_bytes:
                    version = "[file-version unavailable: file exceeds 64 MiB]"
                else:
                    digest = hashlib.sha256(data)
                    total = len(data)
                    too_large = False
                    while True:
                        chunk = stream.read(1024 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_version_bytes:
                            too_large = True
                            break
                        digest.update(chunk)
                    after = os.fstat(stream.fileno())
                    if too_large:
                        version = "[file-version unavailable: file exceeds 64 MiB]"
                    else:
                        signature = lambda info: (info.st_dev, info.st_ino, info.st_size,
                                                  info.st_mtime_ns, info.st_ctime_ns)
                        if signature(before) != signature(after):
                            raise ValueError("file changed while it was being read; retry")
                        version_hash = digest.hexdigest()
                        version = (manager.marker(version_hash)
                                   if manager is not None else
                                   f"[file-version sha256={version_hash}]")
        sample = data[:4096]
        bad = sum(1 for b in sample if b == 0 or (b < 9 and b not in (7, 8))
                  or (9 < b < 13) or (13 < b < 32 and b != 27))
        if sample and bad / len(sample) > 0.05:
            result = f"Binary ({len(data)}B). Use: file/xxd/strings/binwalk on {path}"
        else:
            result = redact(decode_file_text(data))[:24000]
        return f"{version}\n{result}" if version else result
    except Exception as exc:
        return f"Error: {exc}"


def read_files(paths: Any, *, work_dir: Any = None, max_chars: int = 12000,
               default_work_dir: Any = None,
               redact_fn: Callable[[Any], Any] | None = None,
               version_manager: Any = None,
               resolver: Callable[[Any, Any], Any] | None = None) -> str:
    """Read several workspace files in one call and aggregate a bounded preview."""
    if isinstance(paths, str):
        try:
            paths = json.loads(paths)
        except ValueError:
            paths = [paths]
    if not isinstance(paths, list) or not paths:
        return "Error: [not started] read_files requires a non-empty paths list"
    if len(paths) > 20:
        return "Error: [not started] read_files accepts at most 20 paths"
    work_root = _support.resolve_work_dir(work_dir, default_work_dir)
    blocks = []
    for index, item in enumerate(paths):
        path = item.get("path") if isinstance(item, dict) else item
        if not isinstance(path, str) or not path.strip():
            blocks.append(f"=== [file {index + 1}] ===\nError: path must be text")
            continue
        content = read_file(
            path, work_dir=work_root, include_version=False,
            default_work_dir=default_work_dir, redact_fn=redact_fn,
            version_manager=version_manager, resolver=resolver)
        blocks.append(f"=== [file {index + 1}] {path} ===\n{content}")
    combined = "\n\n".join(blocks)
    artifact = _support.write_tool_artifact(
        work_root, f"read_files_{time.time_ns()}.log", combined)
    preview = combined[:max_chars]
    if len(combined) > len(preview):
        preview += f"\n[full output: {artifact}]"
    return preview


def write_file(path: Any, content: Any, *, work_dir: Any = None,
               expected_sha256: Any = None, default_work_dir: Any = None,
               version_manager: Any = None) -> str:
    manager = version_manager if version_manager is not None else FileVersionManager
    try:
        if not isinstance(content, str):
            raise ValueError("content must be text")
        work_root = _support.resolve_work_dir(work_dir, default_work_dir)
        p = resolve_workspace_file(path, work_root)
        content = normalize_file_content(p, content)
        if expected_sha256 is not None:
            if manager is None:
                raise RuntimeError("version-checked writes are unavailable in this runtime")
            return manager(work_root).write(
                p, content, expected_sha256=expected_sha256)
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | getattr(os, "O_NONBLOCK", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("write_file requires a regular file; use bash for devices or pipes")
            stream.truncate(0)
            stream.write(content)
        return f"Written {len(content)} bytes to {p}"
    except Exception as exc:
        return f"Error: {exc}"


# ── 注册表工具入口（ctx 驱动）──────────────────────────────────────────────

def read_file_tool(ctx: Any, call: Mapping[str, Any], *,
                   cancel_event: Any = None, deadline: Any = None) -> str:
    svc = ctx.services
    return read_file(call.get("path", ""), work_dir=ctx.work_dir,
                     include_version=True, default_work_dir=ctx.work_dir,
                     redact_fn=svc.redact)


def read_files_tool(ctx: Any, call: Mapping[str, Any], *,
                    cancel_event: Any = None, deadline: Any = None) -> str:
    svc = ctx.services
    return read_files(call.get("paths") or [], work_dir=ctx.work_dir,
                      max_chars=call.get("max_chars", 12000),
                      default_work_dir=ctx.work_dir, redact_fn=svc.redact)


def write_file_tool(ctx: Any, call: Mapping[str, Any], *,
                    cancel_event: Any = None, deadline: Any = None) -> str:
    return write_file(call.get("path", ""), call.get("content", ""),
                      work_dir=ctx.work_dir,
                      expected_sha256=call.get("expected_sha256"),
                      default_work_dir=ctx.work_dir)
