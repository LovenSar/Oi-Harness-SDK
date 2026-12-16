"""The documented ``python -m adapters.ctf.ctf_router`` entrypoint runs."""
from __future__ import annotations

import json
import os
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
    env = {key: os.environ[key] for key in (
        "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP")
        if key in os.environ}
    env["PYTHONPATH"] = os.pathsep.join(
        [str(ROOT / "harness" / "src")]
        + [str(path) for path in sys.path if str(path)])
    return subprocess.run(
        [sys.executable, "-m", "adapters.ctf.ctf_router", *args],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=120, check=False, env=env)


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


def test_router_managed_worker_environment_contains_names_for_exact_purging(
        monkeypatch) -> None:
    monkeypatch.setenv("CTF_PLATFORM_DOC", "private-doc-path")
    monkeypatch.setenv("BENCHMARK_TOKEN", "dummy-platform-token")
    monkeypatch.setenv("CORTEX_AGENT_TOKEN", "dummy-cortex-token")
    args = SimpleNamespace(
        platform_base="https://current.example",
        competition_id="competition-current")

    environment = router_cli._worker_platform_environment(
        args, "dummy-current-token", style="ctfy", token_env="CTFY_TOKEN")

    assert environment == {
        "CTF_ROUTER_MANAGED_SUBMISSION": "1",
        "CTF_PLATFORM_TOKEN_ENV": "CTFY_TOKEN",
        "CTF_PLATFORM_BASE_ENV": "CTFY_PLATFORM_URL",
    }
    assert "BENCHMARK_TOKEN" not in environment
    assert "CORTEX_AGENT_TOKEN" not in environment
    assert "CTF_PLATFORM_DOC" not in environment


def test_submission_command_rejects_url_userinfo_but_accepts_urls_and_paths():
    with pytest.raises(ValueError, match="URL userinfo"):
        router_cli._parse_submission_command(
            '["python", "adapter.py", "https://user:pass@host/submit"]')
    with pytest.raises(ValueError, match="URL userinfo"):
        router_cli._parse_submission_command(
            '["python", "--endpoint=https://user@host/submit"]')
    with pytest.raises(ValueError, match="malformed URI"):
        router_cli._parse_submission_command(
            '["python", "https://"]')
    with pytest.raises(ValueError, match="malformed URI"):
        router_cli._parse_submission_command(
            '["python", "https:/host/submit"]')
    with pytest.raises(ValueError, match="malformed URI"):
        router_cli._parse_submission_command(
            '["python", "ftp:/host/submit"]')
    with pytest.raises(ValueError, match="credentials"):
        router_cli._parse_submission_command(
            '["python", "--token", "TEST_SECRET"]')

    assert router_cli._parse_submission_command(
        '["python", "adapter.py", "https://host:8443/submit", "config/adapter.json"]') == (
            "python", "adapter.py", "https://host:8443/submit",
            "config/adapter.json")


def test_custom_token_env_secret_reaches_both_event_redactors_without_leaking(
        monkeypatch, tmp_path: Path, capsys) -> None:
    token = "DUMMY_CUSTOM_ENV_VALUE_WITHOUT_SUFFIX"
    token_env = "CUSTOM_PLATFORM_CREDENTIAL_SLOT"
    status_path = tmp_path / "router-status.json"
    monkeypatch.setenv(token_env, token)
    captured = {}
    sink_calls = []
    real_board = router_cli.RouterBoard
    real_supervisor = router_cli.RouterSupervisor

    def board_factory(*args, **kwargs):
        assert kwargs["redaction_secrets"] == (token,)
        board = real_board(*args, **kwargs)
        board.emit_event("direct_secret_probe", {
            "nested": [{"raw": token}]})
        captured["board"] = board
        return board

    class DummyPlatform:
        base_url = "https://dummy.invalid"

        def submit_normalized(self, _request):
            raise AssertionError("the test must not submit")

    class RecordingSupervisor:
        def __init__(self, *args, **kwargs):
            assert kwargs["redaction_secrets"] == (token,)
            kwargs["event_sink"] = lambda kind, data: sink_calls.append(
                (kind, data))
            self.inner = real_supervisor(*args, **kwargs)
            captured["supervisor"] = self.inner

        def run(self, *, duration=None):
            self.inner._emit("supervisor_secret_probe", {
                "nested": [{"raw": token}]})
            return self.inner.run(duration=duration)

        def shutdown(self, *, close_containers=False):
            result = self.inner.shutdown(close_containers=close_containers)
            captured["events"] = self.inner.board.events()
            return result

    monkeypatch.setattr(router_cli, "RouterBoard", board_factory)
    monkeypatch.setattr(router_cli, "RouterSupervisor", RecordingSupervisor)
    monkeypatch.setattr(
        router_cli, "_build_platform",
        lambda _args, _token: DummyPlatform())

    result = router_cli.main([
        "--db", ":memory:", "--status", str(status_path),
        "--platform-base", "https://dummy.invalid",
        "--token-env", token_env, "--command", "python dummy_worker.py",
        "--workers", "1", "--active-slots", "1", "--duration", "0",
        "--keep-containers",
    ])

    output = capsys.readouterr()
    assert result == 0
    assert token not in output.out + output.err
    assert token not in status_path.read_text(encoding="utf-8")
    assert token not in repr(captured["board"])
    assert token not in repr(captured["supervisor"])
    assert all(token not in json.dumps(event, ensure_ascii=False)
               for event in captured["events"])
    assert all(token not in json.dumps(data, ensure_ascii=False)
               for _kind, data in sink_calls)
    assert any(kind == "direct_secret_probe" for kind, _payload
               in ((event["kind"], event["payload"])
                   for event in captured["events"]))
    assert any(kind == "supervisor_secret_probe" for kind, _data in sink_calls)


def test_external_submission_environment_keeps_configured_token_and_base(
        monkeypatch) -> None:
    monkeypatch.delenv("CTF_PLATFORM_DOC", raising=False)
    args = SimpleNamespace(
        platform_base="https://ctfy.example/api", competition_id="comp-1")

    environment = router_cli._submission_command_environment(
        args, "dummy-token", style="ctfy", token_env="CTFY_TOKEN")

    assert environment["CTFY_TOKEN"] == "dummy-token"
    assert environment["CTFY_PLATFORM_URL"] == "https://ctfy.example/api"


def test_dry_run_reports_external_transport_without_echoing_argv(
        tmp_path: Path) -> None:
    args = router_cli.build_parser().parse_args([
        "--dry-run", "--db", str(tmp_path / "board.sqlite3"),
        "--submission-command", '["python", "adapter.py"]'])
    args._submission_argv = router_cli._parse_submission_command(
        args.submission_command)
    board = RouterBoard(str(tmp_path / "board.sqlite3"))
    try:
        summary = router_cli._dry_run_summary(
            board, args, token_present=False, token_env="BENCHMARK_TOKEN",
            api_style="legacy")
    finally:
        board.close()

    assert summary["submission_transport"] == "external_command"
    assert summary["submission_command_configured"] is True
    assert "adapter.py" not in repr(summary)
