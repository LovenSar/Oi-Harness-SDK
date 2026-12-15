"""Small shared primitives for durable artifacts and secret-safe diagnostics."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any, Callable, Iterable


def parse_env_file(path: str | Path) -> dict[str, str]:
    """Parse a minimal KEY=VALUE env file; return a dict without touching os.environ.

    Rules match the legacy local .env readers: comments/blank lines skipped,
    ``export `` prefix stripped, bare values stripped of matching quotes, and
    invalid key names ignored. Existing process/caller values are never
    overridden by the caller.
    """
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    result: dict[str, str] = {}
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        result[key] = value
    return result


def resolve_env_path(name: str, default: str | Path, base_dir: str | Path) -> Path:
    """Resolve a configured path; relative values belong to ``base_dir`` (repo root)."""
    value = Path(os.environ.get(name, default)).expanduser()
    if value.is_absolute():
        return value
    return Path(base_dir) / value


def valid_id(value: Any) -> bool:
    """Return True when ``value`` is a safe bounded identifier."""
    return (
        isinstance(value, str)
        and value not in {".", ".."}
        and re.fullmatch(r"[A-Za-z0-9._-]{1,120}", value) is not None
        and not value.endswith(".")
    )


def redact(value: Any, secrets: Iterable[str] = ()) -> Any:
    """Remove operational secrets, preserving ordinary challenge credentials."""
    values = set(secrets)
    values.update(
        v
        for k, v in os.environ.items()
        if v and (k.endswith(("_TOKEN", "_API_KEY")) or k == "LLM_KEY")
    )
    sorted_secrets = sorted(
        (v for v in values if isinstance(v, str) and v),
        key=len,
        reverse=True,
    )

    def clean(item: Any) -> Any:
        if isinstance(item, str):
            for secret in sorted_secrets:
                item = item.replace(secret, "[REDACTED]")
            item = re.sub(r"\bsk-[A-Za-z0-9_-]{12,}", "[REDACTED]", item)
            return re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [REDACTED]", item)
        if isinstance(item, dict):
            return {clean(k): clean(v) for k, v in item.items()}
        if isinstance(item, (list, tuple)):
            return [clean(v) for v in item]
        return item

    return clean(value)


def atomic_json(
    path: str | Path,
    value: Any,
    *,
    mode: int | None = None,
    indent: int = 1,
    default: Callable[[Any], Any] | None = None,
    _os: Any = None,
) -> None:
    """Atomically write ``value`` as JSON to ``path`` with file and POSIX directory fsync."""
    os_mod = os if _os is None else _os
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".save-", dir=target.parent)
    try:
        with os_mod.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(
                value,
                stream,
                ensure_ascii=False,
                indent=indent,
                allow_nan=False,
                default=default,
            )
            stream.flush()
            os_mod.fsync(stream.fileno())
        if mode is not None:
            try:
                os_mod.chmod(name, mode)
            except OSError:
                pass
        os_mod.replace(name, target)
        if os_mod.name != "nt":
            # A durable file is not enough: persist the directory entry created
            # by replace before acknowledging a job, quota reservation or receipt.
            directory = os_mod.open(
                target.parent,
                os_mod.O_RDONLY | getattr(os_mod, "O_DIRECTORY", 0),
            )
            try:
                os_mod.fsync(directory)
            finally:
                os_mod.close(directory)
    finally:
        if os_mod.path.exists(name):
            os_mod.unlink(name)


def trial_records(value: Any) -> list[dict[str, Any]]:
    """Read both the agent's mapping and the legacy list representation."""
    if isinstance(value, dict):
        return [{**v, "technique": k} for k, v in value.items() if isinstance(v, dict)]
    if isinstance(value, list):
        return [v for v in value if isinstance(v, dict)]
    return []


class StateLock:
    """Hold one OS lock for the entire dispatcher lifetime, including recovery."""

    def __init__(self, path: str | Path) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        self.file = target.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                if os.fstat(self.file.fileno()).st_size == 0:
                    self.file.write(b"0")
                    self.file.flush()
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.file.close()
            raise RuntimeError("another gateway owns this state directory") from exc

    def close(self) -> None:
        if not self.file.closed:
            self.file.close()


def read_artifact(path: str | Path, maximum: int = 2 * 1024 * 1024) -> dict[str, Any]:
    """Read and validate a bounded regular-file JSON object without following symlinks."""
    target = Path(path)
    if target.is_symlink():
        raise ValueError("artifact must not be a symlink")
    fd = os.open(
        target,
        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
    )
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("artifact must be a regular file")
        raw = stream.read(maximum + 1)
    if len(raw) > maximum:
        raise ValueError("artifact exceeds size limit")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("artifact must be a JSON object")
    return data


__all__ = [
    "StateLock",
    "atomic_json",
    "parse_env_file",
    "read_artifact",
    "redact",
    "resolve_env_path",
    "trial_records",
    "valid_id",
]
