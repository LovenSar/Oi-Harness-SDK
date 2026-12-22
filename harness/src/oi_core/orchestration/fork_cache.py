"""D2：Fork 前缀缓存命中率与有界缓存。"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import hashlib

from ..tasks.kernel import ForkPrefix

DEFAULT_MAX_ENTRIES = 512


def fork_prefix_digest(prefix: ForkPrefix) -> str:
    """Stable digest over the exact five byte components."""
    if not isinstance(prefix, ForkPrefix):
        raise TypeError("prefix must be a ForkPrefix")
    body = b"\0".join((prefix.system_prompt, prefix.user_context,
                       prefix.system_context, prefix.tool_use_context,
                       prefix.fork_context_messages))
    return hashlib.sha256(body).hexdigest()


@dataclass(frozen=True)
class ForkCacheStats:
    attempts: int
    hits: int
    misses: int
    tokens_requested: int
    tokens_reused: int
    entries: int

    @property
    def hit_rate(self) -> float:
        return self.hits / self.attempts if self.attempts else 0.0

    @property
    def reuse_rate(self) -> float:
        return (self.tokens_reused / self.tokens_requested
                if self.tokens_requested else 0.0)


class ForkPrefixCache:
    """Bounded LRU keyed by exact fork prefix; records hit/token reuse metrics."""

    def __init__(self, max_entries: int = DEFAULT_MAX_ENTRIES) -> None:
        if type(max_entries) is not int or max_entries < 1:
            raise ValueError("max_entries must be a positive integer")
        self.max_entries = max_entries
        self._entries: OrderedDict[str, str] = OrderedDict()
        self._attempts = 0
        self._hits = 0
        self._misses = 0
        self._tokens_requested = 0
        self._tokens_reused = 0

    def lookup(self, prefix: ForkPrefix, *, source_session_id: str = "",
               tokens: int = 0) -> tuple[bool, str]:
        if type(tokens) is not int or tokens < 0:
            raise ValueError("tokens must be a non-negative integer")
        key = fork_prefix_digest(prefix)
        self._attempts += 1
        self._tokens_requested += tokens
        hit = key in self._entries
        if hit:
            self._hits += 1
            self._tokens_reused += tokens
            self._entries.move_to_end(key)
            source = self._entries[key]
        else:
            self._misses += 1
            source = str(source_session_id or "")
            self._entries[key] = source
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
        return hit, key

    def stats(self) -> ForkCacheStats:
        return ForkCacheStats(
            attempts=self._attempts, hits=self._hits, misses=self._misses,
            tokens_requested=self._tokens_requested,
            tokens_reused=self._tokens_reused, entries=len(self._entries))

    def reset(self) -> None:
        self._entries.clear()
        self._attempts = self._hits = self._misses = 0
        self._tokens_requested = self._tokens_reused = 0


__all__ = [
    "DEFAULT_MAX_ENTRIES", "ForkCacheStats", "ForkPrefixCache",
    "fork_prefix_digest",
]