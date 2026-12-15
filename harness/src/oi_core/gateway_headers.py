"""Gateway-specific extra request headers for OpenAI-compatible providers.

Most providers only need the standard bearer header. A few gateways require an
extra routing header (for example OpenCode Go needs ``x-opencode-session``).
Rules are data-driven so adding a gateway is one entry, not a new branch.
"""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlparse


@dataclass(frozen=True)
class GatewayHeaderRule:
    host_suffix: str
    header_name: str


# Maps a provider host to the extra routing header it requires. Standard
# OpenAI-compatible gateways (DeepSeek, OpenAI, ...) need no entry.
_GATEWAY_RULES: tuple[GatewayHeaderRule, ...] = (
    GatewayHeaderRule("opencode.ai", "x-opencode-session"),
)


def _hostname(base_url: str) -> str:
    try:
        return (urlparse(base_url).hostname or "").lower()
    except (ValueError, AttributeError):
        return ""


def _matches(host: str, suffix: str) -> bool:
    # Exact match or a real subdomain, so "notopencode.ai" cannot impersonate
    # "opencode.ai" the way a plain endswith would allow.
    return host == suffix or host.endswith("." + suffix)


def gateway_session_headers(base_url: str, session_id: str) -> dict[str, str]:
    """Return the extra headers a gateway needs for routing.

    An empty dict means the gateway uses the standard bearer header only.
    """
    host = _hostname(base_url)
    if not host or not session_id:
        return {}
    headers: dict[str, str] = {}
    for rule in _GATEWAY_RULES:
        if _matches(host, rule.host_suffix):
            headers[rule.header_name] = session_id
    return headers
