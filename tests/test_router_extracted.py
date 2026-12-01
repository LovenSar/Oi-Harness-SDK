"""Unit tests for extracted router VPN and case-archiver adapters."""
from __future__ import annotations

import subprocess
from types import SimpleNamespace
from pathlib import Path
from typing import Any

from adapters.ctf.router_archiver import (
    archive_solved_case,
    redact_case_text,
    render_case_card,
    resolve_kb_root,
)
from adapters.ctf.router_vpn import (
    VpnState,
    contains_hostname,
    ensure_vpn,
    reset_vpn_challenge,
    resolve_vpn_address,
    resolve_vpn_host,
    rewrite_wireguard_endpoint,
    teardown_vpn_tunnels,
    vpn_dns_server,
    vpn_pending,
)
from agent_runtime.domains.ctf_router.board import RouterBoard
from agent_runtime.domains.ctf_router.contracts import Challenge, Fact, WorkerReport
from agent_runtime.domains.ctf_router.scheduler import Scheduler
from agent_runtime.domains.ctf_router.supervisor import (
    RouterSupervisor,
    _redact_case_text,
)
from agent_runtime.domains.ctf_router.verifier import FlagVerifier
from agent_runtime.domains.ctf_router.worker import FakeWorker


class _RecordingBoard:
    def __init__(self, challenge: Challenge | None, facts: list[Fact] | None = None):
        self.challenge = challenge
        self._facts = list(facts or [])
        self.upserted: list[Challenge] = []

    def get_challenge(self, code: str) -> Challenge | None:
        if self.challenge is not None and self.challenge.code == code:
            return self.challenge
        return None

    def facts(self, code: str) -> list[Fact]:
        if self.challenge is not None and self.challenge.code == code:
            return list(self._facts)
        return []

    def upsert_challenges(self, items: list[Challenge]) -> None:
        self.upserted.extend(items)
        for item in items:
            if self.challenge is not None and self.challenge.code == item.code:
                self.challenge = item


# ---------------------------------------------------------------------------
# router_vpn.py
# ---------------------------------------------------------------------------
def test_contains_hostname_and_vpn_dns_server() -> None:
    assert contains_hostname("host.internal:8080") is True
    assert contains_hostname("nc pwn.internal 9000") is True
    assert contains_hostname(["10.0.0.1:80", "api.internal:443"]) is True
    assert contains_hostname("10.0.0.1:80") is False
    assert contains_hostname("nc 127.0.0.1 1337") is False
    assert contains_hostname("") is False

    cfg = "[Interface]\nAddress = 10.8.0.2/32\nDNS = 172.16.1.3, 1.1.1.1\n"
    assert vpn_dns_server(cfg) == "172.16.1.3"
    assert vpn_dns_server("[Interface]\nAddress = 10.8.0.2/32\n") == ""


def test_resolve_vpn_host_uses_cache_and_handles_errors() -> None:
    calls: list[list[str]] = []
    cache: dict[tuple[str, str], str] = {}

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        calls.append(cmd)
        return SimpleNamespace(
            stdout="Server: 172.16.1.3\nAddress: 172.16.1.3\n\n"
            "Name: app.internal\nAddress: 172.16.1.9\n",
            stderr="",
            returncode=0,
        )

    first = resolve_vpn_host(
        "app.internal", "172.16.1.3", dns_cache=cache, run_command=fake_run
    )
    second = resolve_vpn_host(
        "app.internal", "172.16.1.3", dns_cache=cache, run_command=fake_run
    )
    assert first == "172.16.1.9"
    assert second == "172.16.1.9"
    assert len(calls) == 1

    def failing_run(*_args: Any, **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd="nslookup", timeout=10)

    assert resolve_vpn_host("missing.internal", "172.16.1.3", run_command=failing_run) == ""


def test_rewrite_wireguard_endpoint_and_address_resolution() -> None:
    cfg = (
        "[Interface]\nAddress = 172.16.1.254/32\n"
        "[Peer]\nEndpoint = node1.tpctf.ctfy.run:41000\n"
    )

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        host = cmd[-2]
        mapping = {
            "node1.tpctf.ctfy.run": "5.6.7.8",
            "web.internal": "172.16.1.10",
            "pwn.internal": "172.16.1.11",
        }
        ip = mapping.get(host, "")
        out = f"Server: x\nAddress: {cmd[-1]}\nName: {host}\nAddress: {ip}\n" if ip else ""
        return SimpleNamespace(stdout=out, stderr="", returncode=0)

    rewritten = rewrite_wireguard_endpoint(cfg, run_command=fake_run)
    assert "Endpoint = 5.6.7.8:41000" in rewritten
    # Already-IPv4 endpoint is untouched without invoking nslookup.
    assert (
        rewrite_wireguard_endpoint(
            "[Peer]\nEndpoint = 9.9.9.9:41000\n",
            run_command=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unexpected")),
        )
        == "[Peer]\nEndpoint = 9.9.9.9:41000\n"
    )

    resolved_list = resolve_vpn_address(
        ["web.internal:8080", "nc pwn.internal 9000", ""],
        "172.16.1.3",
        run_command=fake_run,
    )
    assert resolved_list == ["172.16.1.10:8080", "nc 172.16.1.11 9000", ""]


def test_ensure_vpn_error_paths_and_teardown(tmp_path: Path) -> None:
    state = VpnState()
    events: list[tuple[str, dict[str, Any]]] = []
    challenge = Challenge(
        code="C1",
        description="remote",
        difficulty="easy",
        points=100,
        flag_count=1,
        container_addr="app.internal:80",
    )
    board = _RecordingBoard(challenge)
    platform = SimpleNamespace(vpn_config=lambda _c: "not a wireguard config")

    assert vpn_pending(challenge, state=state, platform=platform, local_first_reason=lambda _c: "") is True

    result = ensure_vpn(
        challenge,
        state=state,
        platform=platform,
        board=board,
        work_root=tmp_path,
        local_first_reason=lambda _c: "",
        emit=lambda kind, payload: events.append((kind, dict(payload))),
    )
    assert result == challenge
    assert state.failed["C1"] == "platform returned no WireGuard config"
    assert events[-1][0] == "vpn_setup_failed"
    assert vpn_pending(challenge, state=state, platform=platform, local_first_reason=lambda _c: "") is False

    # Reset and test permission-denied tunnel error with hostname needing DNS.
    reset_vpn_challenge(state, "C1")
    state.setup_budget = 1
    platform_ok = SimpleNamespace(
        vpn_config=lambda _c: "[Interface]\nDNS = 172.16.1.3\n[Peer]\nPublicKey = k\n"
    )
    ensure_vpn(
        challenge,
        state=state,
        platform=platform_ok,
        board=board,
        work_root=tmp_path,
        local_first_reason=lambda _c: "",
        emit=lambda kind, payload: events.append((kind, dict(payload))),
        run_command=lambda cmd, **_kw: SimpleNamespace(
            returncode=1 if cmd[0] != "nslookup" else 0,
            stdout="",
            stderr="Access is denied." if cmd[0] != "nslookup" else "",
        ),
    )
    assert "C1" in state.failed
    assert "Access is denied" in state.failed["C1"]

    # Teardown runs wg-quick / uninstall and clears tunnels dict.
    conf_path = tmp_path / "vpn" / "vpn-C1-deadbeef.conf"
    state.tunnels["C1"] = conf_path
    teardown_cmds: list[list[str]] = []
    teardown_vpn_tunnels(
        state,
        run_command=lambda cmd, **_kw: teardown_cmds.append(cmd) or SimpleNamespace(returncode=0),
    )
    assert teardown_cmds
    assert state.tunnels == {}


# ---------------------------------------------------------------------------
# router_archiver.py
# ---------------------------------------------------------------------------
def test_redact_case_text_and_render_case_card() -> None:
    raw = "Found flag{s3cr3t_val} and CTF{another_one_here}; keep FLAG{ok12} hidden."
    redacted = redact_case_text(raw)
    assert "s3cr3t_val" not in redacted
    assert "another_one_here" not in redacted
    assert "ok12" not in redacted
    assert redacted.count("[REDACTED]") == 3
    assert _redact_case_text(raw) == redacted

    challenge = Challenge(
        code="C1",
        description="Decrypt payload FLAG{secret_desc}",
        difficulty="medium",
        points=250,
        flag_count=1,
        correct_flags=1,
    )
    facts = [
        Fact(
            fact_id="f1",
            challenge_code="C1",
            kind="finding",
            statement="Recovered key with flag{leak_in_fact}",
            source_worker="w1",
        )
    ]
    reports = [
        WorkerReport(
            worker_id="w1",
            challenge_code="C1",
            intent_id="i1",
            status="solved",
            output_summary="submitted TPCTF{leak_in_report}",
            next_hypothesis="verify flag{leak_in_next}",
        )
    ]
    card = render_case_card(challenge, facts, reports, archived_at="2026-12-01T00:00:00")
    assert "# C1" in card
    assert "- source: router auto-archive (1 reports)" in card
    assert "secret_desc" not in card
    assert "leak_in_fact" not in card
    assert "leak_in_report" not in card
    assert "leak_in_next" not in card
    assert "[REDACTED]" in card


def test_archive_solved_case_preserves_manual_card_and_writes_atomically(
    tmp_path: Path, monkeypatch
) -> None:
    kb_dir = tmp_path / "kb"
    monkeypatch.setenv("CTFY_KB_DIR", str(kb_dir))
    challenge = Challenge(
        code="C1/../evil",
        description="buffer overflow flag{do_not_copy}",
        difficulty="hard",
        points=500,
        flag_count=1,
        correct_flags=1,
    )
    board = _RecordingBoard(challenge)
    events: list[tuple[str, dict[str, Any]]] = []

    target = archive_solved_case(
        "C1/../evil",
        board=board,
        reports=[
            WorkerReport(
                worker_id="w1",
                challenge_code="C1/../evil",
                intent_id="i1",
                status="solved",
                output_summary="pwned cleanly",
            )
        ],
        repo_root=tmp_path,
        emit=lambda kind, payload: events.append((kind, dict(payload))),
    )
    assert target is not None
    assert target.parent == kb_dir / "ctf_cases"
    assert target.name == "C1_.._evil.md"
    assert target.is_file()
    assert "do_not_copy" not in target.read_text(encoding="utf-8")
    assert events[-1][0] == "case_archived"

    # Manual card without the auto-archive marker is never overwritten.
    manual = kb_dir / "ctf_cases" / "C_manual.md"
    manual.parent.mkdir(parents=True, exist_ok=True)
    manual.write_text("# C_manual\n\nhandwritten card\n", encoding="utf-8")
    manual_board = _RecordingBoard(
        Challenge(code="C_manual", description="d", difficulty="easy", points=10)
    )
    assert (
        archive_solved_case(
            "C_manual",
            board=manual_board,
            reports=[
                WorkerReport(
                    worker_id="w1",
                    challenge_code="C_manual",
                    intent_id="i1",
                    status="solved",
                    output_summary="auto",
                )
            ],
            repo_root=tmp_path,
        )
        is None
    )
    assert "handwritten card" in manual.read_text(encoding="utf-8")

    # Relative path is skipped while PYTEST_CURRENT_TEST is set.
    assert resolve_kb_root("knowledge", repo_root=tmp_path, skip_relative_in_pytest=True) is None
    assert resolve_kb_root("knowledge", repo_root=tmp_path, skip_relative_in_pytest=False) == (
        tmp_path / "knowledge"
    ).resolve()


# ---------------------------------------------------------------------------
# RouterSupervisor delegation sanity
# ---------------------------------------------------------------------------
def test_supervisor_delegates_vpn_and_archiver(tmp_path: Path, monkeypatch) -> None:
    board = RouterBoard(tmp_path / "board.sqlite3")
    challenge = Challenge(
        code="C1",
        description="Flag is flag{hidden_flag}",
        difficulty="easy",
        points=100,
        flag_count=1,
        container_status="available",
        container_addr="app.internal:8080",
    )
    board.upsert_challenges([challenge])
    platform = SimpleNamespace(
        list_challenges=lambda: [challenge],
        challenge_metadata=lambda _code: {"category": "web"},
        vpn_config=lambda _code: (
            "[Interface]\nAddress = 172.16.1.254/32\nDNS = 172.16.1.3\n"
            "[Peer]\nEndpoint = node1.tpctf.ctfy.run:41000\n"
        ),
    )

    def fake_run(argv: list[str], **_kw: Any) -> Any:
        if argv[0] == "nslookup":
            host = argv[-2]
            ip = "5.6.7.8" if "tpctf" in host else "172.16.1.2"
            return SimpleNamespace(
                returncode=0,
                stdout=f"Server: x\nAddress: {argv[-1]}\nName: {host}\nAddress: {ip}\n",
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("agent_runtime.domains.ctf_router.supervisor.subprocess.run", fake_run)
    kb_dir = tmp_path / "kb"
    monkeypatch.setenv("CTFY_KB_DIR", str(kb_dir))

    supervisor = RouterSupervisor(
        board,
        Scheduler(board),
        platform,
        FlagVerifier(board, platform),
        FakeWorker(lambda _t: {"status": "idle"}),
        work_root=tmp_path / "work",
    )
    try:
        assert supervisor._contains_hostname("app.internal:8080") is True
        assert supervisor._vpn_dns_server("DNS = 172.16.1.3\n") == "172.16.1.3"
        updated = supervisor._ensure_vpn(board.get_challenge("C1"))
        assert updated.container_addr == "172.16.1.2:8080"

        supervisor._archive_solved_case("C1")
        card = (kb_dir / "ctf_cases" / "C1.md").read_text(encoding="utf-8")
        assert "hidden_flag" not in card
        assert "[REDACTED]" in card
    finally:
        board.close()
