"""D6/D7：多寻址路由（直连、别名、组、广播）与停止-恢复消息策略复用。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from .mailbox import (
    MAX_MESSAGE_CHARS,
    MESSAGE_KINDS,
    MailboxError,
    MailboxStore,
    message_is_interrupt,
    route_worker_message,
)

ROUTER_ALIASES = {"commander": "router", "main": "router"}


@dataclass(frozen=True)
class AddressResolution:
    mode: str
    recipients: tuple[str, ...]
    input_target: str


class AddressBook:
    """Deterministic multi-address table: direct / alias / @group / * broadcast."""

    def __init__(self) -> None:
        self._aliases: dict[str, str] = {}
        self._groups: dict[str, tuple[str, ...]] = {}

    def register_alias(self, name: str, target: str) -> None:
        key = str(name or "").strip()
        value = str(target or "").strip()
        if not key or not value:
            raise ValueError("alias name and target must be non-empty")
        if key.startswith("@") or key == "*":
            raise ValueError("alias name must not be a group or broadcast token")
        self._aliases[key] = value

    def register_group(self, name: str, members) -> None:
        key = str(name or "").strip().lstrip("@")
        if not key or key == "*":
            raise ValueError("group name must be non-empty")
        cleaned = tuple(dict.fromkeys(
            str(member or "").strip() for member in members if str(member or "").strip()))
        self._groups[key] = cleaned

    def known_targets(self) -> tuple[str, ...]:
        names: list[str] = []
        for value in self._aliases.values():
            names.append(value)
        for members in self._groups.values():
            names.extend(members)
        return tuple(dict.fromkeys(item for item in names if item))

    def resolve(self, target: str, *, limit: int = 64) -> AddressResolution:
        raw = str(target or "").strip()
        if not raw:
            raise MailboxError("address target must be non-empty")
        if raw == "*":
            members = tuple(list(self.known_targets())[:limit])
            if not members:
                raise MailboxError("broadcast has no known recipients")
            return AddressResolution("broadcast", members, raw)
        if raw.startswith("@"):
            key = raw[1:]
            if key not in self._groups:
                raise MailboxError(f"unknown address group: {key}")
            members = tuple(self._groups[key])
            if not members:
                raise MailboxError(f"address group {key!r} is empty")
            return AddressResolution("group", members[:limit], raw)
        seen: set[str] = set()
        current = raw
        for _ in range(8):
            if current in seen:
                raise MailboxError("address alias cycle detected")
            seen.add(current)
            mapped = self._aliases.get(current)
            if mapped is None:
                mapped = ROUTER_ALIASES.get(current.lower(), current)
                return AddressResolution("direct", (mapped,), raw)
            current = mapped
        raise MailboxError("address alias chain too deep")

    def recipients(self, target: str) -> tuple[str, ...]:
        return self.resolve(target).recipients


def send_routed(store: MailboxStore, book: AddressBook, *, sender: Any,
                target: str, text: Any, kind: str = "note",
                extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Send one bounded text to every resolved recipient and record the mode."""
    origin = str(sender or "").strip()
    if not origin:
        raise MailboxError("sender must be non-empty")
    body = " ".join(str(text or "").split())
    if not body:
        raise MailboxError("message text must be non-empty")
    if len(body) > MAX_MESSAGE_CHARS:
        raise MailboxError(
            f"message text exceeds {MAX_MESSAGE_CHARS} characters")
    message_kind = str(kind or "note").strip().lower()
    if message_kind not in MESSAGE_KINDS:
        raise MailboxError("kind must be note, question, or answer")
    resolution = book.resolve(target)
    if resolution.mode == "direct" and resolution.recipients == (origin,):
        raise MailboxError("cannot send a message to the sender")
    results = []
    for recipient in resolution.recipients:
        if recipient == origin:
            continue
        payload: dict[str, Any] = {"text": body, "to": recipient}
        for key, value in (extra or {}).items():
            if isinstance(value, str) and value.strip():
                payload[str(key)[:40]] = value.strip()[:200]
        results.append(store.post(recipient, sender=origin, kind=message_kind,
                                  payload=payload))
    return {"mode": resolution.mode, "target": resolution.input_target,
            "recipients": list(resolution.recipients), "messages": results}


def decide_worker_route(*, running: bool, instruction: str, queue: list[str],
                        kind: str = "note", interrupt: bool = False,
                        payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """D7 policy alias: stop/interrupt and resume both go through one decision."""
    return route_worker_message(running=running, instruction=instruction,
                                queue=queue, kind=kind, interrupt=interrupt,
                                payload=payload)


__all__ = [
    "AddressBook", "AddressResolution", "ROUTER_ALIASES",
    "decide_worker_route", "message_is_interrupt", "send_routed",
]