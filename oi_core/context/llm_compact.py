"""LLM-backed context compaction.

The deterministic folder decides *which* messages survive; the model writes
the summary text.  If the model call fails, the deterministic summary is kept
so a run never loses its folded context.
"""
from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ._core import CompactionError, SUMMARY_PREFIX, maybe_auto_compact_messages

_PROMPT_HEADER = (
    "You are compacting the history of an autonomous agent run. "
    "Write a dense summary for the agent's future self. Preserve the user's "
    "explicit requests, decisions and their reasons, file paths and code "
    "changes, commands that failed and why, current progress, open questions, "
    "and any constraints or permissions. Do not call tools. Do not add "
    "commentary. Return only the summary text."
)


class LlmAutoCompactor:
    """Auto-compaction that asks a model for the summary text.

    ``complete`` receives chat messages and returns text or a
    ``ModelResponse``-like object with a ``text`` attribute.  The deterministic
    auto-compaction still supplies the fold boundary and provenance; only the
    summary message content is replaced.
    """

    def __init__(self, complete: Callable[[Sequence[Mapping[str, Any]]], Any], *,
                 max_prompt_chars: int = 60_000,
                 message_chars: int = 2_000,
                 max_summary_chars: int = 6_000) -> None:
        if not callable(complete):
            raise TypeError("complete must be callable")
        if type(max_prompt_chars) is not int or max_prompt_chars < 1_000:
            raise ValueError("max_prompt_chars must be an integer >= 1000")
        if type(message_chars) is not int or message_chars < 100:
            raise ValueError("message_chars must be an integer >= 100")
        if type(max_summary_chars) is not int or max_summary_chars < 128:
            raise ValueError("max_summary_chars must be an integer >= 128")
        self.complete = complete
        self.max_prompt_chars = max_prompt_chars
        self.message_chars = message_chars
        self.max_summary_chars = max_summary_chars

    def __call__(self, messages, **kwargs):
        compacted, did, provenance = maybe_auto_compact_messages(messages, **kwargs)
        if not did:
            return compacted, did, provenance
        should_cancel = kwargs.get("should_cancel")
        summary = self._summarise(messages, should_cancel)
        if not summary:
            return compacted, did, provenance
        summary_chars = kwargs.get("summary_chars")
        limit = min(self.max_summary_chars,
                    summary_chars if type(summary_chars) is int
                    else self.max_summary_chars)
        text = (SUMMARY_PREFIX + "\n" + summary)[:max(128, limit)]
        replaced = [
            {**message, "content": text}
            if str(message.get("content") or "").startswith(SUMMARY_PREFIX)
            else message
            for message in compacted
        ]
        merged = dict(provenance or {})
        merged["summary_source"] = "llm"
        merged["summary_sha256"] = hashlib.sha256(
            text.encode("utf-8")).hexdigest()
        return replaced, True, merged

    def _summarise(self, messages, should_cancel) -> str:
        self._check_cancelled(should_cancel)
        try:
            result = self.complete(self._prompt(messages))
        except CompactionError:
            raise
        except Exception:
            # Degrade to the deterministic summary instead of losing context.
            return ""
        self._check_cancelled(should_cancel)
        if isinstance(result, str):
            text = result
        else:
            text = getattr(result, "text", "")
        return str(text or "").strip()[:self.max_summary_chars]

    @staticmethod
    def _check_cancelled(should_cancel) -> None:
        if callable(should_cancel) and should_cancel():
            raise CompactionError("run cancelled during model compaction")

    def _prompt(self, messages: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
        lines: list[str] = []
        budget = self.max_prompt_chars
        for message in messages:
            role = str(message.get("role") or "user")
            content = str(message.get("content") or "").strip()
            if not content:
                continue
            content = content[:self.message_chars]
            line = f"{role}: {content}"
            if len(line) > budget:
                break
            lines.append(line)
            budget -= len(line) + 1
        return [
            {"role": "system", "content": _PROMPT_HEADER},
            {"role": "user",
             "content": "Conversation history:\n\n" + "\n\n".join(lines)},
        ]
