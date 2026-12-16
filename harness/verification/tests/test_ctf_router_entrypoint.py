"""The documented ``python -m adapters.ctf.ctf_router`` entrypoint runs."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "harness" / "src"))

from adapters.ctf.ctf_router import __main__ as router_cli
from adapters.ctf.ctf_router.board import RouterBoard
from adapters.ctf.ctf_router.capacity import calculate_worker_capacity


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "adapters.ctf.ctf_router", *args],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=120, check=False)


def test_module_entrypoint_help() -> None:
    result = _run("--help")
    assert result.returncode == 0, result.stderr
    assert "usage" in result.stdout.lower()
    assert "auto" in result.stdout.lower()
    assert "64" in result.stdout


def test_module_entrypoint_dry_run(tmp_path: Path) -> None:
    result = _run("--dry-run", "--db", str(tmp_path / "board.sqlite3"))
    assert result.returncode == 0, result.stderr
    assert '"mode": "dry-run"' in result.stdout
    summary = json.loads(result.stdout)
    assert summary["worker_auto_sizing"] is True
    assert summary["worker_slots"] == summary["capacity_decision"]["effective"]


def test_cli_auto_capacity_is_shared_by_scheduler_and_dry_run(monkeypatch) -> None:
    calls = []
    decision = calculate_worker_capacity(
        0, cpu=12, memory_available_mb=8 * 1024)

    def resolve(requested):
        calls.append(requested)
        return decision

    monkeypatch.setattr(router_cli, "resolve_worker_capacity", resolve)
    real_scheduler = router_cli.Scheduler
    scheduler_counts = []

    def capture_scheduler(*args, **kwargs):
        scheduler_counts.append(kwargs["worker_slots"])
        return real_scheduler(*args, **kwargs)

    monkeypatch.setattr(router_cli, "Scheduler", capture_scheduler)
    args = router_cli.build_parser().parse_args(["--dry-run", "--db", ":memory:"])
    board = RouterBoard(":memory:", lease_limit=args.active_slots)
    try:
        summary = router_cli._dry_run_summary(
            board, args, token_present=False, token_env="BENCHMARK_TOKEN",
            api_style="legacy")
    finally:
        board.close()

    assert calls == [0]
    assert scheduler_counts == [12]
    assert summary["worker_slots"] == 12
    assert summary["worker_auto_sizing"] is True
    assert summary["capacity_decision"]["effective"] == 12


def test_cli_workers_accept_auto_and_safe_explicit_range() -> None:
    assert router_cli.build_parser().parse_args(["--workers", "0"]).workers == 0
    assert router_cli.build_parser().parse_args(["--workers", "64"]).workers == 64
    with pytest.raises(SystemExit):
        router_cli.build_parser().parse_args(["--workers", "65"])


def test_worker_platform_environment_contains_only_current_ctfy_config(
        tmp_path: Path, monkeypatch) -> None:
    document = tmp_path / "docs" / "current-platform.md"
    document.parent.mkdir()
    document.write_text("platform API documentation\n", encoding="utf-8")
    monkeypatch.setenv("CTF_PLATFORM_DOC", str(document))
    monkeypatch.setenv("BENCHMARK_TOKEN", "stale-legacy-dummy")
    monkeypatch.setenv("CORTEX_AGENT_TOKEN", "stale-cortex-dummy")
    args = SimpleNamespace(
        platform_base="https://current.example",
        competition_id="competition-current")

    environment = router_cli._worker_platform_environment(
        args, "dummy-current-token", style="ctfy", token_env="CTFY_TOKEN")

    assert environment == {
        "CTF_PLATFORM_AUTHORIZED": "1",
        "CTF_PLATFORM_API_STYLE": "ctfy",
        "CTF_PLATFORM_BASE_ENV": "CTFY_PLATFORM_URL",
        "CTF_PLATFORM_TOKEN_ENV": "CTFY_TOKEN",
        "CTFY_PLATFORM_URL": "https://current.example",
        "CTFY_TOKEN": "dummy-current-token",
        "CTF_PLATFORM_COMPETITION_ID": "competition-current",
        "CTF_PLATFORM_DOC": str(document.resolve()),
    }
    assert "BENCHMARK_TOKEN" not in environment
    assert "CORTEX_AGENT_TOKEN" not in environment


def test_worker_platform_environment_normalizes_relative_document(
        tmp_path: Path, monkeypatch) -> None:
    document = tmp_path / "docs" / "platform.md"
    document.parent.mkdir()
    document.write_text("platform API documentation\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CTF_PLATFORM_DOC", "docs/platform.md")
    args = SimpleNamespace(platform_base="https://current.example",
                           competition_id="")

    environment = router_cli._worker_platform_environment(
        args, "dummy-current-token", style="legacy",
        token_env="BENCHMARK_TOKEN")

    assert environment["CTF_PLATFORM_DOC"] == str(document.resolve())


@pytest.mark.parametrize("document_kind", ["missing", "nonexistent", "directory"])
def test_worker_platform_environment_rejects_invalid_document(
        tmp_path: Path, monkeypatch, document_kind: str) -> None:
    if document_kind == "missing":
        monkeypatch.delenv("CTF_PLATFORM_DOC", raising=False)
    elif document_kind == "nonexistent":
        monkeypatch.setenv("CTF_PLATFORM_DOC", str(tmp_path / "missing.md"))
    else:
        document = tmp_path / "directory"
        document.mkdir()
        monkeypatch.setenv("CTF_PLATFORM_DOC", str(document))
    args = SimpleNamespace(platform_base="https://current.example",
                           competition_id="")

    with pytest.raises(ValueError, match="CTF_PLATFORM_DOC") as error:
        router_cli._worker_platform_environment(
            args, "DUMMY_PLATFORM_TOKEN", style="legacy",
            token_env="BENCHMARK_TOKEN")

    assert "DUMMY_PLATFORM_TOKEN" not in str(error.value)


def test_worker_platform_environment_without_credentials_returns_empty(
        monkeypatch) -> None:
    monkeypatch.delenv("CTF_PLATFORM_DOC", raising=False)
    args = SimpleNamespace(platform_base="https://legacy.example",
                           competition_id="")

    environment = router_cli._worker_platform_environment(
        args, "", style="legacy",
        token_env="BENCHMARK_TOKEN")

    assert environment == {}
