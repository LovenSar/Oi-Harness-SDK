"""Resolve an upstream model's context window from its model catalog.

The deployment used to hardcode 262144. OpenAI-compatible model catalogs often
publish the real limit under ``limit.context`` or a vendor-specific field; use
that value when ``OI_CONTEXT_WINDOW_TOKENS=auto``. An explicit numeric
value remains an override for tests and unusual providers.
"""
from __future__ import annotations

from collections.abc import Sequence
import os
from typing import Any

from .gateway_headers import gateway_session_headers
from .model_capabilities import positive_int as _positive_int
from .transport import loads, request_bytes

_CACHE: dict[tuple[str, str], int | None] = {}
# Used only when the catalog is unavailable; an explicit numeric override still
# wins. Keeping a bounded fallback is safer than silently disabling compaction.
FALLBACK_CONTEXT_WINDOW_TOKENS = 262_144


def _catalog_value(item: dict[str, Any]) -> int | None:
    for key in ("limit.context", "context_window", "context_length",
                "max_context_length", "max_model_len", "max_input_tokens",
                "input_token_limit", "context"):
        value: Any = item
        for part in key.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        parsed = _positive_int(value)
        if parsed:
            return parsed
    return None


def _catalog_credentials(base_url: str | None, model: str | None,
                         api_key: str | None) -> tuple[str, str, str]:
    base = (base_url or os.environ.get("LLM_BASE_URL", "")
            or os.environ.get("OPENAI_BASE_URL", "")).strip().rstrip("/")
    model = (model or os.environ.get("LLM_MODEL", "")
             or os.environ.get("OPENAI_MODEL", "")).strip()
    key = (api_key or os.environ.get("LLM_API_KEY", "")
           or os.environ.get("OPENAI_API_KEY", "")).strip()
    return base, model, key


def _normalized_base(base: str) -> str:
    if "://" not in base:
        base = "https://" + base
    if base.rsplit("/", 1)[-1] != "v1":
        base += "/v1"
    return base


def _fetch_catalog_payload(base: str, key: str, timeout: float) -> Any:
    headers = {"Authorization": "Bearer " + key}
    headers.update(gateway_session_headers(
        base, os.environ.get("LLM_SESSION_ID", "") or "model-catalog"))
    try:
        status, _resp_headers, body = request_bytes(
            "GET",
            base + "/models",
            headers=headers,
            timeout=max(0.5, timeout),
            max_bytes=2_000_000,
        )
        if not 200 <= status < 300:
            return None
        return loads(body)
    except Exception:
        return None


def _catalog_items(payload: Any) -> list[Any] | None:
    items = payload.get("data") if isinstance(payload, dict) else payload
    return items if isinstance(items, list) else None


def _catalog_window(items: list[Any], model: str) -> int | None:
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("id") or "") != model:
            continue
        return _catalog_value(item)
    return None


def detect_context_window(*, base_url: str | None = None,
                          model: str | None = None,
                          api_key: str | None = None,
                          timeout: float = 3.0) -> int | None:
    base, model, key = _catalog_credentials(base_url, model, api_key)
    if not base or not model or not key:
        return None
    base = _normalized_base(base)
    cache_key = (base, model)
    if cache_key in _CACHE:
        return _CACHE[cache_key]
    payload = _fetch_catalog_payload(base, key, timeout)
    if payload is None:
        return None
    items = _catalog_items(payload)
    if items is None:
        return None
    value = _catalog_window(items, model)
    _CACHE[cache_key] = value
    return value


def resolve_context_window(*, explicit: int | None = None,
                           default: int | None = None,
                           detect: bool = True,
                           env_names: Sequence[str] = ("OI_CONTEXT_WINDOW_TOKENS",)) -> int | None:
    if explicit is not None:
        return _positive_int(explicit)
    configured: str | None = None
    for env_name in env_names:
        value = os.environ.get(env_name)
        if value is None:
            continue
        configured = value
        if str(value).strip():
            break
    if configured is not None and str(configured).strip().lower() not in {"", "auto"}:
        parsed = _positive_int(configured)
        if parsed:
            return parsed
    if detect and (configured is None or
                   str(configured).strip().lower() == "auto"):
        detected = detect_context_window()
        if detected:
            return detected
    return default


__all__ = ["detect_context_window", "resolve_context_window"]
