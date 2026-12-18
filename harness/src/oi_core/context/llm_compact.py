"""LLM-backed context compaction.

The deterministic folder decides *which* messages survive; the model writes
the summary text.  If the model call fails, the deterministic summary is kept
so a run never loses its folded context.
"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ._core import (
    MAX_RETAINED_VALUES,
    CompactionError,
    SUMMARY_PREFIX,
    maybe_auto_compact_messages,
)
from ..contracts import ModelRequestContext


class _NeverCancelled:
    """Cancel event stand-in for a request that owns no run-level cancel."""

    def is_set(self) -> bool:
        return False


def _prose_only_context() -> ModelRequestContext:
    """Request context for a summary: no tool calls, no budget, no deadline."""
    return ModelRequestContext(_NeverCancelled(), None, None, None,
                               allow_tool_calls=False)


_PROMPT_HEADER = (
    "You are compacting the history of an autonomous agent run. "
    "Write a dense summary for the agent's future self. Preserve the user's "
    "explicit requests, decisions and their reasons, file paths and code "
    "changes, commands that failed and why, current progress, open questions, "
    "and any constraints or permissions. Do not call tools. Do not add "
    "commentary. First write your working notes inside <analysis>...</analysis>. "
    "Then write the final summary inside <summary>...</summary>. The analysis "
    "block is discarded, so everything needed must appear inside the summary."
)
# Two-stage output: the model reasons inside <analysis>, then writes the
# retained summary inside <summary>.  Only the summary reaches the context
# window; the scratchpad never consumes tokens on later turns.
_SUMMARY_BLOCK = re.compile(r"<summary>(.*?)(?:</summary>|$)", re.DOTALL | re.IGNORECASE)
_ANALYSIS_BLOCK = re.compile(r"<analysis>.*?</analysis>", re.DOTALL | re.IGNORECASE)


class LlmAutoCompactor:
    """Auto-compaction that asks a model for the summary text.

    ``complete`` receives chat messages and returns text or a
    ``ModelResponse``-like object with a ``text`` attribute.  The deterministic
    auto-compaction still supplies the fold boundary and provenance; only the
    summary message content is replaced.

    ``complete_with_context`` is the optional context-aware entry point. When
    the model speaks a native tool protocol, the summary request must not
    advertise the tool schema: a provider that answers a summary request with
    a tool call produces no text, and the run silently falls back to the
    deterministic summary. The kernel passes such an adapter's
    ``complete_with_context`` here so the "prose only" flag reaches it.
    """

    def __init__(self, complete: Callable[[Sequence[Mapping[str, Any]]], Any], *,
                 max_prompt_chars: int = 60_000,
                 message_chars: int = 2_000,
                 max_summary_chars: int = 6_000,
                 complete_with_context: Callable[..., Any] | None = None) -> None:
        if not callable(complete):
            raise TypeError("complete must be callable")
        if type(max_prompt_chars) is not int or max_prompt_chars < 1_000:
            raise ValueError("max_prompt_chars must be an integer >= 1000")
        if type(message_chars) is not int or message_chars < 100:
            raise ValueError("message_chars must be an integer >= 100")
        if type(max_summary_chars) is not int or max_summary_chars < 128:
            raise ValueError("max_summary_chars must be an integer >= 128")
        if complete_with_context is not None and not callable(complete_with_context):
            raise TypeError("complete_with_context must be callable or None")
        self.complete = complete
        self.complete_with_context = complete_with_context
        self.max_prompt_chars = max_prompt_chars
        self.message_chars = message_chars
        self.max_summary_chars = max_summary_chars

    def __call__(self, messages, **kwargs):
        complete_override = kwargs.pop("complete_override", None)
        if complete_override is not None and not callable(complete_override):
            raise TypeError("complete_override must be callable or None")
        compacted, did, provenance = maybe_auto_compact_messages(messages, **kwargs)
        if not did:
            return compacted, did, provenance
        should_cancel = kwargs.get("should_cancel")
        # Summarize the deterministic fold plus the retained recent tail. This
        # keeps the prompt bounded and prevents its character cap from dropping
        # the newest progress while the output replaces the deterministic body.
        if complete_override is not None:
            summary = self._summarise(
                compacted, should_cancel, complete=complete_override)
        elif self.complete_with_context is not None:
            summary = self._summarise_via_context(
                compacted, should_cancel, complete=self.complete_with_context)
        else:
            summary = self._summarise(
                compacted, should_cancel, complete=self.complete)
        if not summary:
            return compacted, did, provenance
        summary_chars = kwargs.get("summary_chars")
        limit = min(self.max_summary_chars,
                    summary_chars if type(summary_chars) is int
                    else self.max_summary_chars)
        retained = kwargs.get("retained")
        retained_line = ""
        reminder = ""
        if retained is not None:
            try:
                values = retained.extract(messages)
                if not isinstance(values, (str, bytes, Mapping)):
                    retained_line = retained.render(list(values)[:MAX_RETAINED_VALUES])
                reminder = retained.reminder()
            except Exception:
                # Retained-value policies are optional; failures fall back to
                # the deterministic summary, which already applied the policy.
                return compacted, did, provenance
        suffix_lines = [line for line in (retained_line, reminder)
                        if line and line not in summary]
        suffix = ("\n" + "\n".join(suffix_lines)) if suffix_lines else ""
        prefix = SUMMARY_PREFIX + "\n"
        available = max(0, max(128, limit) - len(prefix) - len(suffix))
        if available <= 0:
            return compacted, did, provenance
        text = prefix + summary[:available].rstrip() + suffix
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

    @staticmethod
    def _extract_summary(text: str) -> str:
        """Keep the tagged summary and discard analysis; tolerate plain text."""
        stripped = text.strip()
        # Strip closed analysis blocks first so a literal <summary> mentioned
        # in the scratchpad cannot win over the real tagged summary.
        masked = _ANALYSIS_BLOCK.sub("", stripped)
        for match in _SUMMARY_BLOCK.finditer(masked):
            content = match.group(1).strip()
            if content:
                return content
        if _SUMMARY_BLOCK.search(masked):
            # Every summary block is empty; fall back to the deterministic summary.
            return ""
        if stripped.lower().startswith("<analysis>"):
            remainder = masked.strip()
            if remainder.lower().startswith("<analysis>"):
                return ""
            return remainder
        return stripped

    def _summarise(self, messages, should_cancel, *, complete) -> str:
        self._check_cancelled(should_cancel)
        try:
            result = complete(self._prompt(messages))
        except CompactionError:
            raise
        except Exception:
            # Cancellation is terminal even when the provider call itself fails.
            self._check_cancelled(should_cancel)
            # Otherwise degrade to the deterministic summary instead of losing context.
            return ""
        self._check_cancelled(should_cancel)
        if isinstance(result, str):
            text = result
        else:
            text = getattr(result, "text", "")
        return self._extract_summary(str(text or ""))[:self.max_summary_chars]

    def _summarise_via_context(self, messages, should_cancel, *, complete) -> str:
        """Summarize through the adapter's context-aware entry point.

        The request carries ``allow_tool_calls=False`` so a native tool
        protocol answers with prose. A provider that answers a summary request
        with a tool call yields no text, and the run would silently fall back
        to the deterministic summary.
        """
        self._check_cancelled(should_cancel)
        prompt = self._prompt(messages)
        try:
            result = complete(prompt, _prose_only_context())
        except CompactionError:
            raise
        except Exception:
            self._check_cancelled(should_cancel)
            return ""
        self._check_cancelled(should_cancel)
        if isinstance(result, str):
            text = result
        else:
            text = getattr(result, "text", "")
        return self._extract_summary(str(text or ""))[:self.max_summary_chars]

    @staticmethod
    def _check_cancelled(should_cancel) -> None:
        if callable(should_cancel) and should_cancel():
            raise CompactionError("run cancelled during model compaction")

    @staticmethod
    def _clip_text(text: str, limit: int) -> str:
        if len(text) <= limit:
            return text
        if limit <= 3:
            return text[-limit:]
        marker = " … "
        remaining = limit - len(marker)
        head = remaining // 2
        return text[:head] + marker + text[-(remaining - head):]

    def _prompt(self, messages: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
        header = _PROMPT_HEADER
        history_prefix = "Conversation history:\n\n"
        budget = max(0, self.max_prompt_chars - len(header) - len(history_prefix))
        normalized = []
        for message in messages:
            role = str(message.get("role") or "user")
            content = str(message.get("content") or "").strip()
            if content:
                normalized.append((role, content))
        selected: dict[int, str] = {}

        def add(index: int, share: int | None = None) -> None:
            nonlocal budget
            if index in selected or budget <= 0:
                return
            role, content = normalized[index]
            prefix = f"{role}: "
            content_budget = min(self.message_chars, budget - len(prefix))
            if share is not None:
                content_budget = min(content_budget, share - len(prefix))
            if content_budget <= 0:
                return
            clipped = self._clip_text(content, content_budget)
            line = prefix + clipped
            selected[index] = line
            budget -= len(line) + 2

        # Keep the system instructions and current compact summary, then fill
        # remaining space from the newest turns backwards. This avoids the old
        # oldest-first break that could silently omit the latest progress.
        systems = [i for i, (role, _) in enumerate(normalized) if role == "system"]
        summaries = [i for i, (_, content) in enumerate(normalized)
                     if content.startswith(SUMMARY_PREFIX)]
        for index in systems:
            add(index, max(100, self.max_prompt_chars // 5))
        for index in summaries:
            add(index, max(128, self.max_prompt_chars // 2))
        for index in range(len(normalized) - 1, -1, -1):
            add(index)
        lines = [selected[index] for index in range(len(normalized))
                 if index in selected]
        return [
            {"role": "system", "content": header},
            {"role": "user", "content": history_prefix + "\n\n".join(lines)},
        ]
