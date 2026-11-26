"""Domain-neutral model-backed commander.

A commander is a bounded advisory loop: a caller assembles a small JSON brief,
the model returns a JSON object with one thought and a list of decisions, and
this module validates the decisions against the caller's action table.  It does
not know about challenges, workers, or flags; domains supply the role prompt,
the action vocabulary, and the field that identifies the decision target.

The model never executes tools here.  Callers decide which actions they are
willing to apply and which remain owned by deterministic code.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field, replace
from typing import Any, Mapping

from http_support import request_json_any

from ..gateway_headers import gateway_session_headers

MAX_THOUGHT_CHARS = 1200
MAX_REASON_CHARS = 300
MAX_BRIEF_CHARS = 12000
MAX_REASONING_CHARS = 8000
MAX_CONTENT_CHARS = 8000
MAX_DECISIONS = 8


@dataclass(frozen=True)
class CommanderConfig:
    """Endpoint and limits shared by every domain commander."""

    base_url: str
    api_key: str
    model: str
    timeout: float = 60.0
    max_tokens: int = 1024
    session_id: str = ""

    @classmethod
    def from_env(cls, prefix: str = "COMMANDER",
                 fallbacks: tuple[str, ...] = ("LLM", "OPENAI")
                 ) -> "CommanderConfig | None":
        """Read ``<PREFIX>_*`` first, then the shared LLM/OpenAI settings."""
        def read(name: str) -> str:
            for candidate in (prefix, *fallbacks):
                value = os.environ.get(f"{candidate}_{name}", "").strip()
                if value:
                    return value
            return ""

        base_url = read("BASE_URL")
        api_key = read("API_KEY")
        model = read("MODEL")
        if not base_url or not api_key or not model:
            return None
        try:
            timeout = float(read("TIMEOUT") or 60)
        except ValueError:
            timeout = 60.0
        try:
            max_tokens = int(read("MAX_TOKENS") or 1024)
        except ValueError:
            max_tokens = 1024
        return cls(
            base_url=base_url, api_key=api_key, model=model,
            timeout=max(5.0, min(300.0, timeout)),
            max_tokens=max(128, min(4096, max_tokens)),
            session_id=read("SESSION_ID"),
        )


@dataclass(frozen=True)
class Advice:
    """One parsed commander response plus the evidence behind it."""

    thought: str = ""
    decisions: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    raw: str = ""
    reasoning: str = ""
    content: str = ""
    model: str = ""
    duration_seconds: float | None = None
    usage: Mapping[str, Any] = field(default_factory=dict)


class CommanderError(RuntimeError):
    """The commander endpoint could not produce a usable response."""


def _first_json_object(text: str) -> dict[str, Any]:
    """Return the first JSON object in a possibly fenced response."""
    cleaned = str(text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    if cleaned.startswith("{"):
        try:
            value = json.loads(cleaned)
            return value if isinstance(value, dict) else {}
        except ValueError:
            pass
    match = re.search(r"\{.*\}", cleaned, re.S)
    if match is None:
        return {}
    try:
        value = json.loads(match.group(0))
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def parse_advice(text: str, *, allowed_actions: Mapping[str, str] | frozenset[str],
                 id_field: str = "target",
                 max_decisions: int = MAX_DECISIONS) -> Advice:
    """Parse and bound a response without trusting its shape.

    Decisions keep the action, the target field, and scalar extra fields such
    as ``reason``.  Nested objects are dropped so one model response cannot
    smuggle an unbounded payload into the caller's state.
    """
    allowed = set(allowed_actions)
    payload = _first_json_object(text)
    thought = str(payload.get("thought") or "")[:MAX_THOUGHT_CHARS]
    raw_decisions = payload.get("decisions")
    if not isinstance(raw_decisions, list):
        raw_decisions = []
    decisions: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_decisions[:max_decisions * 2]:
        if not isinstance(item, Mapping):
            continue
        action = str(item.get("action") or "").strip().lower()
        target = str(item.get(id_field) or item.get("id") or "").strip()
        if action not in allowed or not target or target in seen:
            continue
        seen.add(target)
        decision: dict[str, Any] = {"action": action, id_field: target}
        for key, value in item.items():
            if key in {"action", id_field, "id"}:
                continue
            if isinstance(value, str):
                decision[str(key)[:40]] = value[:MAX_REASON_CHARS]
            elif value is None or type(value) in (int, float, bool):
                decision[str(key)[:40]] = value
        decisions.append(decision)
        if len(decisions) >= max_decisions:
            break
    return Advice(thought=thought, decisions=tuple(decisions), raw=text)


def _brief_text(brief: Mapping[str, Any]) -> str:
    text = json.dumps(dict(brief), ensure_ascii=False, sort_keys=True)
    return text if len(text) <= MAX_BRIEF_CHARS else text[:MAX_BRIEF_CHARS]


class Commander:
    """Ask one OpenAI-compatible model for bounded, validated advice."""

    def __init__(self, config: CommanderConfig, *,
                 actions: Mapping[str, str],
                 role: str,
                 id_field: str = "target",
                 max_decisions: int = MAX_DECISIONS,
                 session_id: str = ""):
        if not actions:
            raise ValueError("a commander needs at least one action")
        self.config = config
        self.actions = dict(actions)
        self.role = role
        self.id_field = id_field
        self.max_decisions = max(1, int(max_decisions))
        self.session_id = (session_id or config.session_id
                           or f"commander-{os.getpid()}")

    def system_prompt(self) -> str:
        lines = [self.role.strip(), "", "可选动作："]
        for name in sorted(self.actions):
            lines.append(f"- {name}：{self.actions[name]}")
        lines.extend([
            "",
            f"每个 {self.id_field} 最多给一条决策；没有把握的对象不要输出。",
            "只输出一个 JSON 对象，不要输出其他文字：",
            '{"thought": "一句话判断", "decisions": ['
            '{"action": "动作", "' + self.id_field + '": "对象",'
            ' "reason": "不超过 200 字的依据"}]}',
        ])
        return "\n".join(lines)

    def advise(self, brief: Mapping[str, Any]) -> Advice:
        base = self.config.base_url.rstrip("/")
        endpoint = base if base.endswith("/v1") or "/v1/" in base else base + "/v1"
        body = {
            "model": self.config.model,
            "temperature": 0.1,
            "max_tokens": self.config.max_tokens,
            "messages": [
                {"role": "system", "content": self.system_prompt()},
                {"role": "user", "content": _brief_text(brief)},
            ],
        }
        headers = gateway_session_headers(self.config.base_url, self.session_id)
        started = time.monotonic()
        try:
            data = request_json_any(
                endpoint + "/chat/completions", self.config.api_key, "POST",
                body, timeout=self.config.timeout, headers=headers)
        except Exception as exc:  # network, auth, and protocol errors
            raise CommanderError(f"{type(exc).__name__}: {exc}"[:300]) from exc
        try:
            message = data["choices"][0]["message"]
            content = message["content"]
        except (TypeError, KeyError, IndexError) as exc:
            raise CommanderError("commander response has no message content") from exc
        if isinstance(content, list):
            content = "".join(
                str(part.get("text") or "") if isinstance(part, dict) else str(part)
                for part in content)
        text = str(content or "")
        advice = parse_advice(
            text, allowed_actions=self.actions,
            id_field=self.id_field, max_decisions=self.max_decisions)
        reasoning = ""
        if isinstance(message, Mapping):
            reasoning = str(message.get("reasoning_content")
                            or message.get("reasoning") or "")
        usage = data.get("usage") if isinstance(data, Mapping) else None
        return replace(
            advice,
            reasoning=reasoning[:MAX_REASONING_CHARS],
            content=text[:MAX_CONTENT_CHARS],
            model=self.config.model,
            duration_seconds=round(time.monotonic() - started, 3),
            usage=dict(usage) if isinstance(usage, Mapping) else {},
        )


__all__ = [
    "Advice", "Commander", "CommanderConfig", "CommanderError", "parse_advice",
]
