"""Shared helpers for standalone deployment commanders."""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def load_env(path: Path) -> None:
    """Load the runtime env; systemd only gives the startup snapshot."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, value = line.split("=", 1)
        if key.strip():
            os.environ[key.strip()] = value.strip().strip('"').strip("'")


def env(name: str, default: str = "") -> str:
    """Read and strip an environment variable with a string fallback."""
    return (os.environ.get(name) or default).strip()


def truthy(name: str, default: bool = False) -> bool:
    """Interpret an environment variable as a boolean flag."""
    raw = env(name)
    if not raw:
        return default
    return raw.lower() not in {"0", "false", "no", "off"}


def safe_name(value: str) -> str:
    """Sanitize an identifier into a bounded filesystem-safe directory name."""
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", value)[:80] or "task"


def write_json(path: Path, value: Any) -> None:
    """Atomically write ``value`` as formatted JSON to ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}.{time.monotonic_ns()}")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    os.replace(tmp, path)


def difficulty_rank(challenge: Any) -> int:
    """Order challenges by difficulty across both dict payloads and SDK objects."""
    raw_value = (
        challenge.get("difficulty")
        if isinstance(challenge, Mapping)
        else getattr(challenge, "difficulty", "")
    )
    raw = str(raw_value or "").lower()
    if raw in {"easy", "1", "beginner", "intro"}:
        return 0
    if raw in {"medium", "2"}:
        return 2
    if raw in {"hard", "3"}:
        return 4
    return 3


def _run(args: list[str], timeout: int = 8) -> bool:
    """Run a short system command and return True on exit code 0."""
    try:
        return subprocess.run(args, capture_output=True, text=True,
                              timeout=timeout).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _openai_provider() -> tuple[str, str, str]:
    """Pick an OpenAI-compatible endpoint; the OI env defaults to Anthropic paths."""
    key = env("OI_SELF_LLM_API_KEY") or env("LLM_FALLBACK_API_KEY") or env("LLM_API_KEY")
    base = env("OI_SELF_LLM_BASE_URL") or env("LLM_FALLBACK_BASE_URL") or env("LLM_BASE_URL")
    model = env("OI_SELF_LLM_MODEL") or env("LLM_FALLBACK_MODEL") or env("LLM_MODEL")
    if "/anthropic" in base:
        base = base.split("/anthropic", 1)[0]
    if not key or not base or not model:
        raise RuntimeError("no OpenAI-compatible LLM_API_KEY/LLM_BASE_URL/LLM_MODEL")
    return key, base.rstrip("/"), model


__all__ = [
    "_openai_provider",
    "_run",
    "difficulty_rank",
    "env",
    "load_env",
    "safe_name",
    "truthy",
    "write_json",
]
