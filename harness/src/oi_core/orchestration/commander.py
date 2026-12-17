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

import os
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Mapping

import httpx

from ..gateway_headers import gateway_session_headers
from ..transport.http import (
    RequestCancelledError,
    classify_http_status,
    jittered_backoff,
    openai_chat_base,
    parse_retry_after,
    request_bytes,
    sleep_with_cancel,
)
from ..transport.json_codec import dumps, loads

MAX_THOUGHT_CHARS = 1200
MAX_REASON_CHARS = 300
MAX_BRIEF_CHARS = 12000
MAX_REASONING_CHARS = 8000
MAX_CONTENT_CHARS = 8000
MAX_DECISIONS = 8
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_MAX_TOKENS = 16384
MAX_MAX_TOKENS = 131072


def _default_request_json_any(
    url: str,
    token: str,
    method: str = "GET",
    body: Any = None,
    timeout: float = 30.0,
    headers: Mapping[str, str] | None = None,
) -> Any:
    """Default JSON request helper backed by :func:`oi_core.transport.http.request_bytes`."""
    req_headers = dict(headers) if headers else {}
    if token:
        req_headers["Authorization"] = f"Bearer {token}"
    status, _resp_headers, raw = request_bytes(
        method,
        url,
        headers=req_headers,
        json_body=body,
        timeout=timeout,
    )
    if status >= 300:
        raise CommanderError(f"HTTP {status}")
    return loads(raw or b"{}")


# Kept as a module-level hook so existing tests can monkeypatch it cleanly.
request_json_any = _default_request_json_any


@dataclass(frozen=True)
class CommanderConfig:
    """Endpoint and limits shared by every domain commander."""

    base_url: str
    api_key: str
    model: str
    timeout: float = 60.0
    max_tokens: int = DEFAULT_MAX_TOKENS
    reasoning_effort: str = ""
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
            max_tokens = int(read("MAX_TOKENS") or DEFAULT_MAX_TOKENS)
        except ValueError:
            max_tokens = DEFAULT_MAX_TOKENS
        return cls(
            base_url=base_url, api_key=api_key, model=model,
            timeout=max(5.0, min(300.0, timeout)),
            max_tokens=max(128, min(MAX_MAX_TOKENS, max_tokens)),
            reasoning_effort=read("REASONING_EFFORT").strip().lower(),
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
    """Return the first balanced JSON object in a possibly fenced or noisy response."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return {}
    if cleaned.startswith("{"):
        try:
            value = loads(cleaned)
            if isinstance(value, dict):
                return value
        except ValueError:
            pass
    length = len(cleaned)
    idx = 0
    while idx < length:
        if cleaned[idx] != "{":
            idx += 1
            continue
        depth = 0
        in_string = False
        escape = False
        for end in range(idx, length):
            ch = cleaned[end]
            if in_string:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_string = False
            else:
                if ch == '"':
                    in_string = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        candidate = cleaned[idx : end + 1]
                        try:
                            value = loads(candidate)
                        except ValueError:
                            break
                        if isinstance(value, dict):
                            return value
                        break
        idx += 1
    return {}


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
    text = dumps(dict(brief), sort_keys=True)
    return text if len(text) <= MAX_BRIEF_CHARS else text[:MAX_BRIEF_CHARS]


class Commander:
    """Ask one OpenAI-compatible model for bounded, validated advice."""

    def __init__(self, config: CommanderConfig, *,
                 actions: Mapping[str, str],
                 role: str,
                 id_field: str = "target",
                 max_decisions: int = MAX_DECISIONS,
                 session_id: str = "",
                 max_attempts: int = DEFAULT_MAX_ATTEMPTS):
        if not actions:
            raise ValueError("a commander needs at least one action")
        self.config = config
        self.actions = dict(actions)
        self.role = role
        self.id_field = id_field
        self.max_decisions = max(1, int(max_decisions))
        self.session_id = (session_id or config.session_id
                           or f"commander-{os.getpid()}")
        self.max_attempts = max(1, int(max_attempts))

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

    def _request_completion(
        self,
        url: str,
        body: Mapping[str, Any],
        gateway_headers: Mapping[str, str],
        *,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> Any:
        req_headers = dict(gateway_headers)
        if self.config.api_key:
            req_headers["Authorization"] = f"Bearer {self.config.api_key}"
        req_headers.setdefault("Accept", "application/json")
        last_error: Exception | None = None

        for attempt in range(self.max_attempts):
            if cancel_event is not None and cancel_event.is_set():
                raise CommanderError("commander request cancelled")
            attempt_timeout = self.config.timeout
            if deadline is not None:
                remaining = float(deadline) - time.monotonic()
                if remaining <= 0:
                    raise CommanderError("commander request deadline exceeded")
                attempt_timeout = min(attempt_timeout, remaining)

            try:
                if request_json_any is not _default_request_json_any:
                    return request_json_any(
                        url,
                        self.config.api_key,
                        "POST",
                        body,
                        timeout=attempt_timeout,
                        headers=gateway_headers,
                    )

                status, resp_headers, raw = request_bytes(
                    "POST",
                    url,
                    headers=req_headers,
                    json_body=body,
                    timeout=attempt_timeout,
                    deadline=deadline,
                    cancel_event=cancel_event,
                )
                if 200 <= status < 300:
                    return loads(raw or b"{}")

                body_text = raw.decode("utf-8", "replace")[:400]
                category, retryable = classify_http_status(status, body_text)
                retry_after = parse_retry_after(
                    resp_headers.get("retry-after")
                    or resp_headers.get("Retry-After")
                )
                err = CommanderError(
                    f"HTTP {status} ({category}): {body_text}"[:300]
                )
                if not retryable or attempt + 1 >= self.max_attempts:
                    raise err
                last_error = err
                delay = jittered_backoff(
                    attempt, retry_after=retry_after, deadline=deadline
                )
            except CommanderError:
                raise
            except RequestCancelledError as exc:
                raise CommanderError("commander request cancelled") from exc
            except Exception as exc:
                if cancel_event is not None and cancel_event.is_set():
                    raise CommanderError("commander request cancelled") from exc
                last_error = exc
                retryable_exc = isinstance(
                    exc, (TimeoutError, OSError, httpx.TransportError)
                )
                if not retryable_exc or attempt + 1 >= self.max_attempts:
                    raise CommanderError(
                        f"{type(exc).__name__}: {exc}"[:300]
                    ) from exc
                delay = jittered_backoff(attempt, deadline=deadline)

            if not sleep_with_cancel(delay, cancel_event, deadline=deadline):
                if cancel_event is not None and cancel_event.is_set():
                    raise CommanderError("commander request cancelled")
                raise CommanderError("commander request deadline exceeded")

        raise CommanderError(
            f"{type(last_error).__name__}: {last_error}"[:300]
            if last_error is not None
            else "commander request failed"
        )

    def advise(
        self,
        brief: Mapping[str, Any],
        *,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> Advice:
        endpoint = openai_chat_base(self.config.base_url)
        body = {
            "model": self.config.model,
            "temperature": 0.1,
            "max_tokens": self.config.max_tokens,
            "messages": [
                {"role": "system", "content": self.system_prompt()},
                {"role": "user", "content": _brief_text(brief)},
            ],
        }
        if self.config.reasoning_effort:
            body["reasoning_effort"] = self.config.reasoning_effort
        headers = gateway_session_headers(self.config.base_url, self.session_id)
        started = time.monotonic()
        data = self._request_completion(
            endpoint + "/chat/completions",
            body,
            headers,
            cancel_event=cancel_event,
            deadline=deadline,
        )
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
