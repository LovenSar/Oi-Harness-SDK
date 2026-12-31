"""Provider-neutral context handoff metadata for long-running Goals."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
from typing import Any, Mapping


class ContextHandoffError(ValueError):
    """A context handoff is not safe or internally consistent."""


_MODES = frozenset({"provider_cache", "replay_prefix", "sparse_projection"})
_MAX_TEXT_LENGTH = 4096
_PERSISTED_PROVIDER_CACHE_NOTE = (
    "provider_cache句柄已为持久化安全降级，恢复时使用replay_prefix"
)


def _text(name: str, value: Any, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise ContextHandoffError(f"{name} must be non-empty text")
    if len(value) > _MAX_TEXT_LENGTH:
        raise ContextHandoffError(f"{name} is too long")
    return value


def _persisted_provider_cache_reason(reason: str) -> str:
    suffix = f"；{_PERSISTED_PROVIDER_CACHE_NOTE}"
    prefix_length = max(0, _MAX_TEXT_LENGTH - len(suffix))
    return f"{reason[:prefix_length]}{suffix}"


def _digest(name: str, value: Any) -> str:
    value = _text(name, value)
    if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise ContextHandoffError(f"{name} must be a lowercase SHA-256 digest")
    return value


def _counter(name: str, value: Any) -> int:
    if type(value) is not int or value < 0:
        raise ContextHandoffError(f"{name} must be a non-negative integer")
    return value


def _ratio(name: str, value: Any) -> float:
    if type(value) not in (int, float) or isinstance(value, bool):
        raise ContextHandoffError(f"{name} must be a finite ratio")
    value = float(value)
    if not math.isfinite(value) or not 0 < value <= 1:
        raise ContextHandoffError(f"{name} must be within (0, 1]")
    return value


@dataclass(frozen=True)
class ContextHandoff:
    """Serializable handoff facts, without provider-internal KV cache contents."""

    handoff_id: str
    source_provider: str
    source_model_id: str
    target_provider: str
    target_model_id: str
    source_generation: int
    sparse_intent_hash: str
    context_digest_sha256: str
    handoff_mode: str
    cache_handle: str = ""
    cached_input_tokens: int = 0
    uncached_input_tokens: int = 0
    context_window_tokens: int = 1
    observed_ratio: float = 1.0
    threshold_ratio: float = 0.8
    reason: str = ""
    context_digest_text: str = ""
    provider_cache_binding_sha256: str = ""

    def __post_init__(self) -> None:
        for name in (
            "handoff_id", "source_provider", "source_model_id",
            "target_provider", "target_model_id",
        ):
            _text(name, getattr(self, name))
        _counter("source_generation", self.source_generation)
        _digest("sparse_intent_hash", self.sparse_intent_hash)
        _digest("context_digest_sha256", self.context_digest_sha256)
        if self.handoff_mode not in _MODES:
            raise ContextHandoffError(f"unsupported handoff mode: {self.handoff_mode!r}")
        _text("cache_handle", self.cache_handle, allow_empty=True)
        if self.provider_cache_binding_sha256:
            _digest(
                "provider_cache_binding_sha256",
                self.provider_cache_binding_sha256,
            )
        for name in ("cached_input_tokens", "uncached_input_tokens", "context_window_tokens"):
            _counter(name, getattr(self, name))
        if self.context_window_tokens == 0:
            raise ContextHandoffError("context_window_tokens must be positive")
        observed = _ratio("observed_ratio", self.observed_ratio)
        threshold = _ratio("threshold_ratio", self.threshold_ratio)
        if observed < threshold:
            raise ContextHandoffError("observed_ratio must reach threshold_ratio")
        _text("reason", self.reason)
        _text("context_digest_text", self.context_digest_text, allow_empty=True)
        if (self.context_digest_text and
                hashlib.sha256(self.context_digest_text.encode("utf-8")).hexdigest()
                != self.context_digest_sha256):
            raise ContextHandoffError(
                "context_digest_text does not match context_digest_sha256"
            )
        same_model = (
            self.source_provider == self.target_provider
            and self.source_model_id == self.target_model_id
        )
        if self.handoff_mode == "provider_cache":
            if not same_model or not self.cache_handle:
                raise ContextHandoffError(
                    "provider_cache requires the same provider/model and a cache handle"
                )
        else:
            if self.cache_handle:
                raise ContextHandoffError(
                    "cache_handle is only valid for provider_cache")
            if self.provider_cache_binding_sha256:
                raise ContextHandoffError(
                    "provider_cache_binding_sha256 is only valid for provider_cache")

    def can_reuse_provider_cache(self) -> bool:
        return (
            self.handoff_mode == "provider_cache"
            and bool(self.cache_handle)
            and bool(self.provider_cache_binding_sha256)
            and self.source_provider == self.target_provider
            and self.source_model_id == self.target_model_id
        )

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "handoff_id": self.handoff_id,
            "source_provider": self.source_provider,
            "source_model_id": self.source_model_id,
            "target_provider": self.target_provider,
            "target_model_id": self.target_model_id,
            "source_generation": self.source_generation,
            "sparse_intent_hash": self.sparse_intent_hash,
            "context_digest_sha256": self.context_digest_sha256,
            "handoff_mode": self.handoff_mode,
            "cache_handle": self.cache_handle,
            "provider_cache_binding_sha256": self.provider_cache_binding_sha256,
            "cached_input_tokens": self.cached_input_tokens,
            "uncached_input_tokens": self.uncached_input_tokens,
            "context_window_tokens": self.context_window_tokens,
            "observed_ratio": self.observed_ratio,
            "threshold_ratio": self.threshold_ratio,
            "reason": self.reason,
            "context_digest_text": self.context_digest_text,
        }
        if self.handoff_mode == "provider_cache":
            payload.update(
                handoff_mode="replay_prefix",
                cache_handle="",
                provider_cache_binding_sha256="",
                cached_input_tokens=0,
                uncached_input_tokens=(
                    self.cached_input_tokens + self.uncached_input_tokens
                ),
                reason=_persisted_provider_cache_reason(self.reason),
            )
        return payload

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ContextHandoff":
        if not isinstance(value, Mapping):
            raise ContextHandoffError("context handoff must be an object")
        expected = set(cls.__dataclass_fields__)
        required = expected - {
            "context_digest_text",
            "provider_cache_binding_sha256",
        }
        if not required.issubset(value) or not set(value).issubset(expected):
            raise ContextHandoffError("context handoff fields do not match its contract")
        try:
            return cls(**dict(value))
        except KeyError as exc:
            raise ContextHandoffError(f"context handoff is missing {exc.args[0]}") from exc

    @classmethod
    def from_persisted_dict(cls, value: Mapping[str, Any]) -> "ContextHandoff":
        """Restore a persisted handoff without reactivating provider cache."""
        if isinstance(value, Mapping):
            if value.get("handoff_mode") == "provider_cache":
                raise ContextHandoffError(
                    "persisted handoff must not use provider_cache")
            if value.get("cache_handle"):
                raise ContextHandoffError(
                    "persisted handoff must not carry cache_handle")
        return cls.from_dict(value)


def can_reuse_provider_cache(handoff: ContextHandoff) -> bool:
    return isinstance(handoff, ContextHandoff) and handoff.can_reuse_provider_cache()


__all__ = ["ContextHandoff", "ContextHandoffError", "can_reuse_provider_cache"]
