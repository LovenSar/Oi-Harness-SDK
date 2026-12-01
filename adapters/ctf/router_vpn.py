"""WireGuard VPN setup, DNS resolution, and teardown helpers for the CTF router."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Callable, Mapping, MutableMapping

from .router_archiver import safe_challenge_dir_name

_IPV4_RE = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")
_DNS_LINE_RE = re.compile(r"^\s*DNS\s*=\s*([^,\n]+)", re.MULTILINE)
_ENDPOINT_LINE_RE = re.compile(r"^Endpoint\s*=\s*([^:\s]+):(\d+)\s*$", re.MULTILINE)
_NSLOOKUP_ADDR_RE = re.compile(r"Address(?:es)?:\s*([0-9a-fA-F:.]+)")
_HOST_PORT_HINT_RE = re.compile(r"^(?:nc\s+)?([^:\s]+)(?::\d+|\s+\d+)$")
_NC_HOST_PORT_RE = re.compile(r"^(nc\s+)(\S+)(\s+\d+)$")
_COLON_HOST_PORT_RE = re.compile(r"^([^:\s]+):(\d+)$")
_ACCESS_DENIED_MARKERS = ("access is denied", "permission", "拒绝访问")


@dataclass
class VpnState:
    """Mutable per-router VPN tunnel state, DNS cache, and setup budget."""

    ready: set[str] = field(default_factory=set)
    tunnels: dict[str, Path] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    dns: dict[str, str] = field(default_factory=dict)
    config_hash: dict[str, str] = field(default_factory=dict)
    setup_budget: int = 1
    attempts: dict[str, int] = field(default_factory=dict)
    dns_cache: dict[tuple[str, str], str] = field(default_factory=dict)


def vpn_dns_server(config: str) -> str:
    """Extract the DNS server IP from a WireGuard configuration."""
    match = _DNS_LINE_RE.search(config)
    return match.group(1).strip() if match else ""


def contains_hostname(value: Any) -> bool:
    """Return True when any target address contains a non-IPv4 hostname."""
    values = value if isinstance(value, (list, tuple)) else [value]
    for item in values:
        text = str(item or "")
        match = _HOST_PORT_HINT_RE.match(text)
        host = match.group(1) if match else text.split()[0] if text else ""
        if host and not _IPV4_RE.fullmatch(host):
            return True
    return False


def resolve_vpn_host(
    host: str,
    server: str,
    *,
    dns_cache: MutableMapping[tuple[str, str], str] | None = None,
    run_command: Callable[..., Any] | None = None,
) -> str:
    """Resolve one challenge host through its tunnel's private DNS.

    Windows keeps using the physical interface's DNS for ``.internal``
    names even after a WireGuard tunnel is installed, so the host name
    must be resolved explicitly and replaced with the tunnel IP before
    it is handed to a worker.
    """
    key = (host, server)
    if dns_cache is not None and key in dns_cache:
        return dns_cache[key]
    command = ["nslookup"]
    if os.name == "nt":
        command += ["-timeout=2", "-retry=1"]
    command += [host, server]
    runner = run_command if run_command is not None else subprocess.run
    try:
        result = runner(
            command,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    text = result.stdout or ""
    for address in reversed(_NSLOOKUP_ADDR_RE.findall(text)):
        if address != server and _IPV4_RE.fullmatch(address):
            if dns_cache is not None:
                dns_cache[key] = address
            return address
    return ""


def rewrite_wireguard_endpoint(
    config: str,
    *,
    dns_cache: MutableMapping[tuple[str, str], str] | None = None,
    run_command: Callable[..., Any] | None = None,
) -> str:
    """Resolve the peer endpoint before handing the config to WireGuard.

    The local resolver occasionally cannot resolve ``node*.tpctf.ctfy.run``
    while a public resolver can. WireGuard refuses to start the tunnel
    service when its endpoint name does not resolve, so replace the host
    with an IP when possible.
    """
    match = _ENDPOINT_LINE_RE.search(config)
    if match is None:
        return config
    host, port = match.group(1), match.group(2)
    if _IPV4_RE.fullmatch(host):
        return config
    address = resolve_vpn_host(
        host,
        "1.1.1.1",
        dns_cache=dns_cache,
        run_command=run_command,
    )
    if not address:
        return config
    return (
        config[: match.start()]
        + f"Endpoint = {address}:{port}"
        + config[match.end() :]
    )


def resolve_vpn_address(
    value: Any,
    server: str,
    *,
    dns_cache: MutableMapping[tuple[str, str], str] | None = None,
    run_command: Callable[..., Any] | None = None,
) -> Any:
    """Replace hostname targets in ``value`` using ``server`` when resolvable."""
    if isinstance(value, (list, tuple)):
        return [
            resolve_vpn_address(
                item,
                server,
                dns_cache=dns_cache,
                run_command=run_command,
            )
            for item in value
        ]
    text = str(value or "")
    if not text:
        return value
    match = _NC_HOST_PORT_RE.match(text)
    if match:
        host = resolve_vpn_host(
            match.group(2),
            server,
            dns_cache=dns_cache,
            run_command=run_command,
        )
        return f"{match.group(1)}{host or match.group(2)}{match.group(3)}"
    match = _COLON_HOST_PORT_RE.match(text)
    if match:
        host = resolve_vpn_host(
            match.group(1),
            server,
            dns_cache=dns_cache,
            run_command=run_command,
        )
        return f"{host or match.group(1)}:{match.group(2)}"
    return value


def vpn_pending(
    challenge: Any,
    *,
    state: VpnState,
    platform: Any,
    local_first_reason: Callable[[Any], str],
) -> bool:
    """True when a worker must wait for this challenge's tunnel setup."""
    code = str(getattr(challenge, "code", "") or "")
    if (
        not code
        or code in state.ready
        or code in state.failed
        or local_first_reason(challenge)
    ):
        return False
    return callable(getattr(platform, "vpn_config", None))


def reset_vpn_challenge(state: VpnState, challenge_code: str) -> None:
    """Clear per-challenge VPN tracking after a stale lease is released."""
    state.ready.discard(challenge_code)
    state.failed.pop(challenge_code, None)
    state.dns.pop(challenge_code, None)
    state.config_hash.pop(challenge_code, None)
    state.attempts.pop(challenge_code, None)


def teardown_vpn_tunnels(
    state: VpnState,
    *,
    run_command: Callable[..., Any] | None = None,
) -> None:
    """Best-effort teardown of all installed WireGuard tunnels."""
    runner = run_command if run_command is not None else subprocess.run
    for path in list(state.tunnels.values()):
        try:
            if os.name == "nt":
                executable = (
                    shutil.which("wireguard.exe")
                    or r"C:\Program Files\WireGuard\wireguard.exe"
                )
                runner(
                    [executable, "/uninstalltunnelservice", path.stem],
                    capture_output=True,
                    timeout=20,
                    check=False,
                )
            else:
                runner(
                    ["wg-quick", "down", str(path)],
                    capture_output=True,
                    timeout=20,
                    check=False,
                )
        except (OSError, subprocess.SubprocessError):
            pass
    state.tunnels.clear()


def _reapply_ready_vpn(
    challenge: Any,
    code: str,
    *,
    state: VpnState,
    getter: Callable[[str], Any],
    board: Any,
    emit: Callable[[str, Mapping[str, Any]], Any],
    run_command: Callable[..., Any] | None,
) -> tuple[Any, str | None, bool]:
    """Handle an already-ready tunnel: reapply cached DNS or detect config drift."""
    # A later platform listing restores the original .internal host.
    # Reapply the cached resolver result so every worker gets the IP.
    server = state.dns.get(code, "")
    resolved = (
        resolve_vpn_address(
            challenge.container_addr,
            server,
            dns_cache=state.dns_cache,
            run_command=run_command,
        )
        if server
        else challenge.container_addr
    )
    if resolved != challenge.container_addr:
        updated = replace(challenge, container_addr=resolved)
        board.upsert_challenges([updated])
        emit(
            "vpn_address_resolved",
            {"challenge_code": code, "container_addr": resolved},
        )
        return updated, None, True
    # The instance may have been recreated with a new VPN network
    # while the challenge kept the same code. Compare the live
    # config before trusting the old tunnel.
    if state.setup_budget <= 0:
        return challenge, None, True
    try:
        config = str(getter(code) or "")
    except Exception:
        return challenge, None, True
    config = rewrite_wireguard_endpoint(
        config, dns_cache=state.dns_cache, run_command=run_command
    )
    config_hash = hashlib.sha256(config.encode("utf-8")).hexdigest()[:8]
    if config_hash == state.config_hash.get(code):
        return challenge, None, True
    state.ready.discard(code)
    state.dns.pop(code, None)
    state.attempts.pop(code, None)
    return challenge, config, False


def _install_tunnel(
    path: Path,
    *,
    run_command: Callable[..., Any] | None,
) -> str:
    """Invoke WireGuard / wg-quick and return an error detail string on failure."""
    if os.name == "nt":
        executable = (
            shutil.which("wireguard.exe")
            or r"C:\Program Files\WireGuard\wireguard.exe"
        )
        command = [executable, "/installtunnelservice", str(path)]
    else:
        command = ["wg-quick", "up", str(path)]
    runner = run_command if run_command is not None else subprocess.run
    try:
        result = runner(
            command,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if result.returncode != 0:
            return (result.stderr or result.stdout or "").strip()[:200]
        return ""
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)[:200]


def ensure_vpn(
    challenge: Any,
    *,
    state: VpnState,
    platform: Any,
    board: Any,
    work_root: Path,
    local_first_reason: Callable[[Any], str],
    emit: Callable[[str, Mapping[str, Any]], Any],
    safe_dir_name: Callable[[str], str] = safe_challenge_dir_name,
    run_command: Callable[..., Any] | None = None,
) -> Any:
    """Install the tunnel and return a challenge with tunnel-resolved hosts."""
    code = str(getattr(challenge, "code", ""))
    if not code or code in state.failed or local_first_reason(challenge):
        return challenge
    getter = getattr(platform, "vpn_config", None)
    if not callable(getter):
        return challenge
    config: str | None = None
    if code in state.ready:
        challenge, config, done = _reapply_ready_vpn(
            challenge,
            code,
            state=state,
            getter=getter,
            board=board,
            emit=emit,
            run_command=run_command,
        )
        if done:
            return challenge
    if config is None:
        if state.setup_budget <= 0:
            return challenge
        try:
            config = str(getter(code) or "")
        except Exception as exc:
            reason = str(exc)[:200]
            state.failed[code] = reason
            emit("vpn_setup_failed", {"challenge_code": code, "reason": reason})
            return challenge
    state.setup_budget -= 1
    if "[Interface]" not in config or "[Peer]" not in config:
        reason = "platform returned no WireGuard config"
        state.failed[code] = reason
        emit("vpn_setup_failed", {"challenge_code": code, "reason": reason})
        return challenge
    config = rewrite_wireguard_endpoint(
        config, dns_cache=state.dns_cache, run_command=run_command
    )
    digest = hashlib.sha256(config.encode("utf-8")).hexdigest()[:8]
    name = "vpn-" + safe_dir_name(code)[:32] + "-" + digest
    path = Path(work_root) / "vpn" / f"{name}.conf"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(config, encoding="utf-8")
    except OSError as exc:
        reason = str(exc)[:200]
        state.failed[code] = reason
        emit("vpn_setup_failed", {"challenge_code": code, "reason": reason})
        return challenge
    detail = _install_tunnel(path, run_command=run_command)
    server = vpn_dns_server(config)
    original = challenge.container_addr
    resolved = (
        resolve_vpn_address(
            original,
            server,
            dns_cache=state.dns_cache,
            run_command=run_command,
        )
        if server
        else original
    )
    needs_dns = bool(server) and contains_hostname(original)
    if needs_dns and resolved == original:
        # The tunnel service may still be coming up when the install
        # command returns. Keep the worker parked and retry with the next
        # tick's setup budget instead of handing it an unresolvable host.
        attempts = state.attempts.get(code, 0) + 1
        state.attempts[code] = attempts
        denied = bool(
            detail
            and any(marker in detail.lower() for marker in _ACCESS_DENIED_MARKERS)
        )
        if attempts >= 3 or denied:
            reason = detail or "vpn dns resolution failed"
            state.failed[code] = reason
            emit("vpn_setup_failed", {"challenge_code": code, "reason": reason})
        return challenge
    if detail and resolved == original:
        reason = detail or "vpn setup failed"
        state.failed[code] = reason
        emit("vpn_setup_failed", {"challenge_code": code, "reason": reason})
        return challenge
    updated = challenge
    if resolved != original:
        updated = replace(challenge, container_addr=resolved)
        board.upsert_challenges([updated])
        emit(
            "vpn_address_resolved",
            {"challenge_code": code, "container_addr": resolved},
        )
    state.ready.add(code)
    state.dns[code] = server
    state.config_hash[code] = digest
    state.tunnels[code] = path
    emit("vpn_ready", {"challenge_code": code, "tunnel": name})
    return updated


__all__ = [
    "VpnState",
    "contains_hostname",
    "ensure_vpn",
    "reset_vpn_challenge",
    "resolve_vpn_address",
    "resolve_vpn_host",
    "rewrite_wireguard_endpoint",
    "teardown_vpn_tunnels",
    "vpn_dns_server",
    "vpn_pending",
]
