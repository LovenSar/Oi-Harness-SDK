"""平台 HTTP 客户端：凭据与传输在装配期注入，工具层不直接持有 URL/token。

``PlatformClient`` 只保存装配层给定的端点、令牌与可注入传输 callable；
工具实现（``tools.py`` / ``mailbox.py``）拿到的是客户端实例或其方法，
不再自行读取环境变量里的平台地址与密钥。传输 callable 签名对齐
``http_support.request_json``::

    transport(url, token, method, body, timeout=...) -> dict

无平台配置时 :func:`read_platform_config` 返回 ``None``，装配层据此决定
是否注册平台工具（D40/D49）。本模块不 import ``champion_agent``。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Mapping
from urllib.error import HTTPError
from urllib.parse import urlencode


Transport = Callable[..., Mapping[str, Any]]
Redact = Callable[[Any], Any]


def _identity(value: Any) -> Any:
    return value


def retry_after_seconds(value: Any) -> float | None:
    """Parse a ``Retry-After`` header into seconds; unknown shapes return None."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        pass
    try:
        stamp = parsedate_to_datetime(value)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return max(0.0, (stamp - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


@dataclass(frozen=True)
class PlatformConfig:
    """装配期解析出的平台端点与凭据；不含任何模块级环境读取。"""

    base_url: str
    token: str
    competition: str = ""
    cortex_url: str = ""
    cortex_token: str = ""

    @property
    def is_cortex(self) -> bool:
        return bool(self.cortex_url)


def read_platform_config(environ: Mapping[str, str]) -> PlatformConfig | None:
    """Read endpoint/credentials from an explicit environ mapping.

    A Cortex job gateway takes precedence; otherwise the CTFY platform URL and
    token are required together. Returns None when no platform is configured.
    """
    cortex = (environ.get("CORTEX_AGENT_URL") or "").strip()
    if cortex:
        return PlatformConfig(
            base_url=cortex.rstrip("/"),
            token=environ.get("CORTEX_AGENT_TOKEN", ""),
            competition=(environ.get("CTFY_COMPETITION_ID") or "").strip(),
            cortex_url=cortex.rstrip("/"),
            cortex_token=environ.get("CORTEX_AGENT_TOKEN", ""),
        )
    url = (environ.get("CTFY_PLATFORM_URL") or "").rstrip("/")
    token = environ.get("CTFY_TOKEN", "")
    if url and token:
        return PlatformConfig(
            base_url=url,
            token=token,
            competition=(environ.get("CTFY_COMPETITION_ID") or "").strip(),
        )
    return None


class PlatformClient:
    """Authenticated platform transport; credentials travel in the config."""

    def __init__(self, config: PlatformConfig, *, transport: Transport,
                 redact: Redact = _identity) -> None:
        self._config = config
        self._transport = transport
        self._redact = redact or _identity

    @property
    def configured(self) -> bool:
        return self._config is not None

    def api(self, method: str, path: str, body: Mapping[str, Any] | None = None,
            timeout: float = 30) -> dict[str, Any]:
        """Perform one authenticated JSON request, normalizing transport errors."""
        cfg = self._config
        if cfg is None:
            return {"error": "no_platform", "not_started": True}
        try:
            if cfg.is_cortex:
                if method != "POST" or path != "/api/v1/submissions":
                    return {"error": "operation outside job scope",
                            "not_started": True}
                return self._transport(
                    cfg.cortex_url + "/agent/submit", cfg.cortex_token, "POST",
                    {k: (body or {}).get(k) for k in ("question_id", "answer")},
                    timeout=timeout)
            if not cfg.base_url or not cfg.token:
                return {"error": "no_platform", "not_started": True}
            return self._transport(
                cfg.base_url + path, cfg.token, method, body, timeout=timeout)
        except HTTPError as exc:
            headers = getattr(exc, "headers", None)
            retry_after = (retry_after_seconds(headers.get("Retry-After"))
                           if headers else None)
            result: dict[str, Any] = {
                "error": self._redact(str(exc))[:200], "status_code": exc.code}
            if retry_after is not None:
                result["retry_after"] = retry_after
            return result
        except Exception as exc:  # transport failure -> ambiguous receipt
            return {"error": self._redact(str(exc))[:200]}

    def list_submissions(self, challenge_id: str, *, limit: int = 100,
                         offset: int = 0) -> dict[str, Any]:
        """Read the authenticated team submission history for reconciliation."""
        if not isinstance(challenge_id, str) or not challenge_id.strip():
            return {"error": "challenge_id is required", "not_started": True}
        if type(limit) is not int or not 1 <= limit <= 500:
            return {"error": "limit must be from 1 to 500", "not_started": True}
        if type(offset) is not int or offset < 0:
            return {"error": "offset must be non-negative", "not_started": True}
        query = urlencode({"challenge_id": challenge_id.strip(),
                           "limit": limit, "offset": offset})
        return self.api("GET", "/api/v1/submissions?" + query, timeout=30)
