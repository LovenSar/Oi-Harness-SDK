"""Cross-process, per-session ownership locks for safe runtime recovery."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import threading


class SessionLeaseRegistry:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._owned: dict[str, int] = {}

    def try_acquire(self, session_id: str) -> bool:
        if not isinstance(session_id, str) or not session_id:
            return False
        with self._lock:
            if session_id in self._owned:
                return False
            digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
            path = self.root / f"{digest}.lock"
            descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                if os.fstat(descriptor).st_size == 0:
                    os.write(descriptor, b"\0")
                os.lseek(descriptor, 0, os.SEEK_SET)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError):
                os.close(descriptor)
                return False
            self._owned[session_id] = descriptor
            return True

    def release(self, session_id: str) -> None:
        with self._lock:
            descriptor = self._owned.pop(session_id, None)
            if descriptor is None:
                return
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
            except OSError:
                # Closing the descriptor below releases the OS lock.
                pass
            finally:
                os.close(descriptor)

    def close(self) -> None:
        with self._lock:
            session_ids = list(self._owned)
        for session_id in session_ids:
            try:
                self.release(session_id)
            except OSError:
                # Closing the descriptor still releases the OS lock.
                continue
