"""Shared pytest setup for the verification suite.

On Windows, a just-closed SQLite lease lock file or another temporary file can
briefly stay delete-pending (for example while an antivirus/indexer handle is
still draining).  ``TemporaryDirectory.cleanup()`` then deletes the files but
``os.rmdir`` observes a not-yet-empty directory and raises WinError 145.
Retry the same cleanup a bounded number of times so a transient filesystem lag
does not turn a passing test into a false failure; a real leaked handle still
fails after the retry budget.
"""
from __future__ import annotations

import tempfile
import time

_CLEANUP_ATTEMPTS = 40
_CLEANUP_RETRY_SECONDS = 0.05
_ORIGINAL_CLEANUP = tempfile.TemporaryDirectory.cleanup


def _cleanup_with_retry(self) -> None:
    for attempt in range(_CLEANUP_ATTEMPTS):
        try:
            _ORIGINAL_CLEANUP(self)
            return
        except OSError:
            if attempt + 1 >= _CLEANUP_ATTEMPTS:
                raise
            time.sleep(_CLEANUP_RETRY_SECONDS)


if not getattr(_ORIGINAL_CLEANUP, "_oi_retries_transient_windows_cleanup", False):
    _cleanup_with_retry._oi_retries_transient_windows_cleanup = True
    tempfile.TemporaryDirectory.cleanup = _cleanup_with_retry