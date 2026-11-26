"""Version-checked, cross-process file writes for local agent sessions."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import stat
import tempfile
import threading
import time
from typing import Iterator


FILE_VERSION_PREFIX = "[file-version sha256="
_LOCK_TIMEOUT_SECONDS = 10.0


class FileVersionError(RuntimeError):
    """A file write could not safely satisfy its expected version."""

    def __init__(self, message: str, *, side_effect_unknown: bool = False):
        super().__init__(message)
        self.side_effect_unknown = side_effect_unknown


def resolve_workspace_path(workspace: str | Path, path: str | Path) -> Path:
    """Resolve a file-tool path and reject targets outside its workspace."""
    root = Path(workspace).expanduser().resolve()
    try:
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        target = candidate.resolve(strict=False)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise FileVersionError("path could not be resolved safely") from exc
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise FileVersionError("path resolves outside the workspace") from exc
    return target


class FileVersionManager:
    """Serialize writes and compare their precondition against the current bytes."""

    _thread_locks: dict[str, threading.Lock] = {}
    _thread_locks_guard = threading.Lock()

    def __init__(self, workspace: str | Path, lock_root: str | Path | None = None):
        self.workspace = Path(workspace).resolve()
        if lock_root is None:
            home_key = hashlib.sha256(os.path.normcase(str(Path.home().resolve())).encode(
                "utf-8", "surrogatepass")).hexdigest()[:20]
            lock_root = Path(tempfile.gettempdir()) / "tpctf-agent-file-locks" / home_key
        self.lock_root = Path(lock_root).resolve()

    @staticmethod
    def marker(version: str) -> str:
        return f"{FILE_VERSION_PREFIX}{version}]"

    def _target(self, path: str | Path) -> Path:
        return resolve_workspace_path(self.workspace, path)

    @staticmethod
    def _read_version(path: Path) -> tuple[str | None, int | None]:
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        except FileNotFoundError:
            return None, None
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise FileVersionError("write_file requires a regular file")
            digest = hashlib.sha256()
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
            after = os.fstat(stream.fileno())
        signature = lambda info: (info.st_dev, info.st_ino, info.st_size,
                                  info.st_mtime_ns, info.st_ctime_ns)
        if signature(before) != signature(after):
            raise FileVersionError("file changed while its version was being checked")
        return digest.hexdigest(), stat.S_IMODE(after.st_mode)

    @classmethod
    def _thread_lock(cls, key: str) -> threading.Lock:
        with cls._thread_locks_guard:
            return cls._thread_locks.setdefault(key, threading.Lock())

    @contextmanager
    def _exclusive_lock(self, target: Path) -> Iterator[None]:
        normalized = os.path.normcase(str(target))
        lock_id = hashlib.sha256(normalized.encode("utf-8", "surrogatepass")).hexdigest()
        self.lock_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name != "nt":
            self.lock_root.chmod(0o700)
        lock_path = self.lock_root / f"{lock_id}.lock"
        thread_lock = self._thread_lock(str(lock_path))
        if not thread_lock.acquire(timeout=_LOCK_TIMEOUT_SECONDS):
            raise FileVersionError("timed out waiting for the file write lock")
        fd = -1
        locked = False
        deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
        try:
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            if os.name == "nt":
                import msvcrt

                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                while True:
                    os.lseek(fd, 0, os.SEEK_SET)
                    try:
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise FileVersionError("timed out waiting for the file write lock")
                        time.sleep(0.05)
            else:
                import fcntl

                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise FileVersionError("timed out waiting for the file write lock")
                        time.sleep(0.05)
            yield
        finally:
            if fd >= 0:
                if locked:
                    if os.name == "nt":
                        import msvcrt
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
            thread_lock.release()

    @staticmethod
    def _validate_expected(expected_sha256: str | None) -> None:
        if expected_sha256 is None or expected_sha256 == "missing":
            return
        if (not isinstance(expected_sha256, str) or len(expected_sha256) != 64 or
                any(char not in "0123456789abcdef" for char in expected_sha256)):
            raise FileVersionError("expected_sha256 must be 'missing' or a lowercase SHA-256")

    @staticmethod
    def _atomic_replace(target: Path, content: bytes, mode: int, *, existed: bool) -> None:
        fd, temporary = tempfile.mkstemp(prefix=".agent-write-", dir=target.parent)
        try:
            if os.name != "nt":
                os.fchmod(fd, mode)
            with os.fdopen(fd, "wb") as stream:
                fd = -1
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            if os.name == "nt" and existed:
                import ctypes

                replace_file = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
                replace_file.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p,
                                         ctypes.c_wchar_p, ctypes.c_uint32,
                                         ctypes.c_void_p, ctypes.c_void_p)
                replace_file.restype = ctypes.c_int
                if not replace_file(str(target), temporary, None, 0, None, None):
                    raise ctypes.WinError(ctypes.get_last_error())
            else:
                os.replace(temporary, target)
            if os.name != "nt":
                directory_fd = os.open(target.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        except Exception:
            if fd >= 0:
                os.close(fd)
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            raise

    def write(self, path: str | Path, content: str, *,
              expected_sha256: str | None) -> str:
        """Compare a read version then atomically replace the regular file."""
        if not isinstance(content, str):
            raise FileVersionError("content must be text")
        if expected_sha256 is None:
            raise FileVersionError(
                "expected_sha256 is required; use 'missing' for a new file or the "
                "file-version digest returned by read_file"
            )
        self._validate_expected(expected_sha256)
        target = self._target(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        encoded = content.encode("utf-8")
        with self._exclusive_lock(target):
            current, mode = self._read_version(target)
            if expected_sha256 == "missing":
                if current is not None:
                    raise FileVersionError(
                        "file exists but the precondition expected it to be missing; "
                        "read it again before writing"
                    )
            elif current != expected_sha256:
                actual = current or "missing"
                raise FileVersionError(
                    f"file changed since it was read (expected {expected_sha256[:12]}, "
                    f"current {actual[:12]}); read it again before writing"
                )
            try:
                self._atomic_replace(target, encoded, mode if mode is not None else 0o600,
                                     existed=current is not None)
            except Exception as exc:
                raise FileVersionError(
                    f"atomic file replacement failed: {type(exc).__name__}: {exc}",
                    side_effect_unknown=True,
                ) from exc
        version = hashlib.sha256(encoded).hexdigest()
        return f"Written {len(encoded)} bytes to {target}\n{self.marker(version)}"
