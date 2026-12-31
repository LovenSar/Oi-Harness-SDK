"""Provider and model configuration for the web console.

API keys live in process memory only.  ``providers.json`` stores ids, names,
endpoints and the selected model so a restart does not lose the layout; the
key must be re-entered (or supplied through the environment) after a restart.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from secrets import token_hex
from typing import Any
from uuid import uuid4

from oi_core.model_capabilities import capabilities_from_catalog
from oi_core.transport import loads, request_bytes

DEFAULT_PROVIDER_ID = "default"
PROVIDER_SCHEMA_VERSION = 1


def _atomic_write_json(path: Path, payload: Any) -> None:
    try:
        from oi_core.storage.atomic import atomic_json
    except ImportError:
        atomic_json = None
    if atomic_json is not None:
        atomic_json(path, payload)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def model_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Normalize one /v1/models entry for the UI."""
    model_id = str(item.get("id") or "")
    capabilities = capabilities_from_catalog(item)
    inputs = capabilities.get("input_modalities", frozenset())
    vision = any(
        tag in inputs or tag.startswith(("image/", "video/"))
        for tag in ("image", "video", "pdf")
    ) or any(
        str(tag).startswith(("image/", "video/")) for tag in inputs
    )
    levels = list(capabilities.get("reasoning_levels", ()))
    return {
        "id": model_id,
        "display_name": str(item.get("display_name") or item.get("name") or model_id),
        "provider": str(item.get("owned_by") or model_id.split("/")[0]),
        "context_window": capabilities.get("context_window_tokens"),
        "max_output_tokens": capabilities.get("max_output_tokens"),
        "reasoning": bool(capabilities.get("supports_reasoning", False)),
        "reasoning_levels": levels,
        "tools": bool(capabilities.get("supports_tools", False)),
        "vision": vision,
    }


def fetch_models(base_url: str, api_key: str = "", *, timeout: float = 30.0
                 ) -> tuple[list[dict[str, Any]], float]:
    """GET /v1/models and return normalized entries plus elapsed seconds."""
    items, elapsed = fetch_catalog(base_url, api_key, timeout=timeout)
    return [model_summary(item) for item in items], elapsed


def fetch_catalog(base_url: str, api_key: str, *, timeout: float = 10.0
                  ) -> tuple[list[dict[str, Any]], float]:
    url = base_url.rstrip("/") + "/models"
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    started = time.monotonic()
    status, _, raw = request_bytes("GET", url, headers=headers, timeout=timeout)
    elapsed = time.monotonic() - started
    if status < 200 or status >= 300:
        detail = raw.decode("utf-8", "replace")[:400]
        raise RuntimeError(f"HTTP {status}: {detail}")
    body = loads(raw or b"{}")
    items = body.get("data") if isinstance(body, dict) else body
    if not isinstance(items, list):
        raise ValueError("model catalog is not a list")
    return [item for item in items if isinstance(item, dict)], elapsed


API_FORMATS = ("openai", "anthropic")


def resolve_svip_config(env: Any | None = None) -> dict[str, str]:
    """Resolve the optional SVIP endpoint from three environment variables.

    The returned key is intentionally kept in the caller's process memory.  It
    is never part of a provider layout or a public provider projection.
    """
    source_env = os.environ if env is None else env
    base_url = str(source_env.get("SVIP_BASE_URL") or "").strip().rstrip("/")
    model = str(source_env.get("SVIP_MODEL_NAME") or "").strip()
    api_key = str(source_env.get("SVIP_API_KEY") or "").strip()
    configured = any((base_url, model, api_key))
    if not all((base_url, model, api_key)):
        return {
            "base_url": "",
            "model": "",
            "api_key": "",
            "source": "partial" if configured else "none",
        }
    return {
        "base_url": base_url,
        "model": model,
        "api_key": api_key,
        "source": "svip",
    }


@dataclass
class ProviderConfig:
    id: str
    name: str
    base_url: str
    model: str = ""
    api_format: str = "openai"
    api_key: str = ""  # memory only; never serialized
    models: list[dict[str, Any]] = field(default_factory=list)
    last_test: dict[str, Any] | None = None

    # Raw catalog data stays in memory for model-specific limits.
    catalog: list[dict[str, Any]] = field(default_factory=list, repr=False)
    revision: int = 0
    _cache_identity_nonce: str = field(
        default_factory=lambda: token_hex(16),
        repr=False,
        compare=False,
    )

    def _rotate_cache_identity(self) -> None:
        """Invalidate in-process cache ownership after identity changes."""
        self.revision += 1
        self._cache_identity_nonce = token_hex(16)

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "base_url": self.base_url,
            "model": self.model,
            "api_format": self.api_format,
            "has_key": bool(self.api_key),
            "api_key_hint": ("****" + self.api_key[-4:]) if self.api_key else "",
            "models": list(self.models),
            "last_test": dict(self.last_test) if self.last_test else None,
        }


class ProviderStore:
    """In-memory providers with a key-free JSON layout file."""

    def __init__(self, workspace: Path, *, default_base_url: str,
                 default_model: str) -> None:
        self.lock = threading.RLock()
        self.path = Path(workspace) / "providers.json"
        self._providers: dict[str, ProviderConfig] = {}
        self.active_id = DEFAULT_PROVIDER_ID
        self._load(default_base_url, default_model)

    def _load(self, default_base_url: str, default_model: str) -> None:
        should_save = self.path.is_file()
        if self.path.is_file():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                raw = None
            if (isinstance(raw, dict)
                    and type(raw.get("schema_version", 0)) is int
                    and raw.get("schema_version", 0) in (0, PROVIDER_SCHEMA_VERSION)):
                for item in raw.get("providers") or []:
                    if not isinstance(item, dict):
                        continue
                    provider_id = str(item.get("id") or "").strip()
                    base_url = str(item.get("base_url") or "").strip().rstrip("/")
                    model = str(item.get("model") or "").strip()
                    api_format = str(item.get("api_format") or "openai").strip()
                    if (not provider_id or not base_url or not model
                            or api_format not in API_FORMATS):
                        continue
                    provider = ProviderConfig(
                        id=provider_id,
                        name=str(item.get("name") or provider_id),
                        base_url=base_url,
                        model=model,
                        api_format=api_format)
                    self._providers[provider.id] = provider
                self.active_id = str(raw.get("active") or DEFAULT_PROVIDER_ID)
            else:
                self._providers.clear()
                self.active_id = DEFAULT_PROVIDER_ID
        if DEFAULT_PROVIDER_ID not in self._providers:
            self._providers[DEFAULT_PROVIDER_ID] = ProviderConfig(
                id=DEFAULT_PROVIDER_ID, name="OpenCode Go",
                base_url=default_base_url, model=default_model)
        if self.active_id not in self._providers:
            self.active_id = DEFAULT_PROVIDER_ID
        if should_save:
            self.save()

    def save(self) -> None:
        """Persist the layout only; keys are intentionally left out."""
        payload = {
            "schema_version": PROVIDER_SCHEMA_VERSION,
            "active": self.active_id,
            "providers": [
                {"id": provider.id, "name": provider.name,
                 "base_url": provider.base_url, "model": provider.model,
                 "api_format": provider.api_format}
                for provider in self._providers.values()
            ],
        }
        _atomic_write_json(self.path, payload)

    @property
    def active(self) -> ProviderConfig:
        return self._providers[self.active_id]

    def get(self, provider_id: str) -> ProviderConfig | None:
        return self._providers.get(provider_id)

    def add(self, name: str, base_url: str, api_key: str = "",
            model: str = "", api_format: str = "openai") -> ProviderConfig:
        provider_id = f"p-{uuid4().hex[:8]}"
        provider = ProviderConfig(
            id=provider_id, name=name.strip() or provider_id,
            base_url=base_url.strip().rstrip("/"),
            model=model.strip(), api_key=api_key,
            api_format=api_format if api_format in API_FORMATS else "openai")
        with self.lock:
            for existing in self._providers.values():
                if (existing.name == provider.name and existing.base_url == provider.base_url
                        and existing.api_format == provider.api_format and existing.model == provider.model
                        and existing.api_key == api_key):
                    return self.select(existing.id)
            self._providers[provider_id] = provider
            self.active_id = provider_id
            self.save()
            return provider

    def update(self, provider_id: str, **fields: Any) -> ProviderConfig | None:
        provider = self._providers.get(provider_id)
        if provider is None:
            return None
        for key in ("name", "base_url", "api_key", "model", "api_format"):
            if key in fields and fields[key] is not None:
                value = str(fields[key])
                if key == "base_url":
                    value = value.strip().rstrip("/")
                    # Never send the previous endpoint's credential to a new URL.
                    if value != provider.base_url and fields.get("api_key") is None:
                        provider.api_key = ""
                if key == "api_format" and value not in API_FORMATS:
                    continue
                if key in {'base_url', 'api_key', 'api_format'} and getattr(provider, key) != value:
                    provider._rotate_cache_identity()
                    provider.models = []
                    provider.catalog = []
                    provider.last_test = None
                setattr(provider, key, value)
        self.save()
        return provider

    def remove(self, provider_id: str) -> bool:
        if provider_id == DEFAULT_PROVIDER_ID or provider_id not in self._providers:
            return False
        del self._providers[provider_id]
        if self.active_id == provider_id:
            self.active_id = next(iter(self._providers))
        self.save()
        return True

    def select(self, provider_id: str) -> ProviderConfig | None:
        provider = self._providers.get(provider_id)
        if provider is None:
            return None
        self.active_id = provider_id
        self.save()
        return provider

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {"active": self.active_id,
                    "providers": [provider.public() for provider in self._providers.values()]}


__all__ = [
    "DEFAULT_PROVIDER_ID",
    "PROVIDER_SCHEMA_VERSION",
    "ProviderConfig",
    "ProviderStore",
    "fetch_models",
    "model_summary",
    "resolve_svip_config",
]
