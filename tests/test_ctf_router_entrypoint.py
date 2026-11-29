"""The documented ``python -m agent_runtime.domains.ctf_router`` entrypoint runs."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "agent_runtime.domains.ctf_router", *args],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=120, check=False)


def test_module_entrypoint_help() -> None:
    result = _run("--help")
    assert result.returncode == 0, result.stderr
    assert "usage" in result.stdout.lower()


def test_module_entrypoint_dry_run(tmp_path: Path) -> None:
    result = _run("--dry-run", "--db", str(tmp_path / "board.sqlite3"))
    assert result.returncode == 0, result.stderr
    assert '"mode": "dry-run"' in result.stdout
