"""Run-scoped skill manifests and evidence. No private instruction text in events."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import PurePosixPath
from threading import Lock
from typing import Mapping, Sequence

from ..skills import SkillCard, format_skills

_FILE_OPS = {"read_file": "read", "write_file": "write", "list_dir": "list"}


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def _resource(name, args):
    """Only singular operations with an identifiable target count as object evidence."""
    op = _FILE_OPS.get(name)
    raw = args.get("path")
    if not op or not isinstance(raw, str) or not raw.strip():
        return {}
    path = str(PurePosixPath(raw))
    key = _digest(path)
    # Keep local absolute paths, control characters and unbounded names out of telemetry.
    if (path.startswith(("/", "\\")) or ":" in path or ".." in path.split("/")
            or len(path) > 160 or not path.isprintable()):
        path = "#" + key[:12]
    return {"op": op, "object": path, "object_id": key}


def _matches(step, name, resource, answer):
    if answer is not None:
        if step.kind == "answer":
            return answer.strip() == step.value
        return step.kind == "contains" and step.value in answer
    if step.kind == "tool":
        return name == step.value
    return (step.kind == resource.get("op") and
            _digest(str(PurePosixPath(step.value))) == resource.get("object_id"))


@dataclass(frozen=True)
class _Entry:
    key: str
    card: SkillCard
    fragment: str
    chars: int


class SkillTrace:
    """One instance per run. Request views are transient, never appended to history."""
    def __init__(self, cards: Sequence[SkillCard]):
        self.entries = []
        self.active = []
        self.previous = {}
        self.compacted = False
        self._lock = Lock()
        self._dispatched = {}
        if len(cards) > 16 or not all(isinstance(c, SkillCard) for c in cards):
            raise ValueError("expected at most 16 SkillCard instances")
        parts = [(c.name[:100], c.body[:3000]) for c in cards if not c.embedded]
        self.block = format_skills(parts)
        offset = 0
        for i, card in enumerate(cards):
            if card.embedded:
                fragment = card.body
                chars = len(fragment)
            else:
                prefix = f"### {card.name[:100]}\n"
                body = card.body[:3000].strip()
                fragment = self.block[offset:offset + len(prefix) + len(body)]
                chars = max(0, len(fragment) - len(prefix))
                offset += len(prefix) + len(body) + 2
            self.entries.append(_Entry(f"s{i+1}", card, fragment, chars))

    def selected(self, emit):
        for entry in self.entries:
            c = entry.card
            spec = json.dumps([(s.id, s.kind, s.value) for s in c.steps])
            emit("skill_selected", skill_id=entry.key, name=c.name[:100],
                 source="embedded" if c.embedded else c.source,
                 version=c.version[:64], digest=c.digest, spec_digest=_digest(spec),
                 body_chars=len(c.body), step_ids=[s.id for s in c.steps],
                 invalid_steps=c.invalid_steps)

    def with_skills(self, messages):
        if not self.block:
            return messages
        items = list(messages)
        if (items and items[0].get("role") == "system"
                and isinstance(items[0].get("content"), str)):
            items[0] = {**items[0], "content": items[0]["content"] + "\n\n" + self.block}
        else:
            items.insert(0, {"role": "system", "content": self.block})
        return items

    def request(self, messages, emit):
        """After preparation, at primary adapter handoff. Count turns, not HTTP retries."""
        systems = []
        for m in messages:
            if m.get("role") != "system":
                continue
            content = m.get("content")
            if isinstance(content, str):
                systems.append(content)
            elif isinstance(content, list):
                systems.extend(b["text"] for b in content if isinstance(b, Mapping)
                               and isinstance(b.get("text"), str))
        self.active = []
        for entry in self.entries:
            c = entry.card
            present = bool(entry.chars and any(entry.fragment in s for s in systems))
            truncated = not c.embedded and (len(c.body) > 3000 or
                                            entry.chars < len(c.body[:3000].strip()))
            if present:
                self.active.append(entry)
            state = "absent" if not present else "partial" if truncated else "full"
            prev = self.previous.get(entry.key)
            if prev is not None and (prev != state or self.compacted):
                emit("skill_context_changed", skill_id=entry.key, previous=prev,
                     state=state, compacted=self.compacted)
            self.previous[entry.key] = state
            emit("skill_injected", skill_id=entry.key, state=state, present=present,
                 chars=entry.chars if present else 0, truncated=truncated,
                 fragment_digest=_digest(entry.fragment) if present else "",
                 compacted=self.compacted)

    def dispatch(self, call, emit):
        if not self.active:
            return
        resource = _resource(call.name, call.arguments)
        with self._lock:
            self._dispatched[call.id] = (call.name, resource)
        emit("tool_dispatched", call_id=call.id, name=call.name, **resource)

    def tool_result(self, result, emit):
        with self._lock:
            record = self._dispatched.pop(result.call_id, None)
        if record and result.status == "completed" and not result.side_effect_unknown:
            self.evaluate(emit, name=record[0], resource=record[1], call_id=result.call_id)

    def evaluate(self, emit, *, name="", resource=None, call_id="", answer=None):
        for entry in self.active:
            # One observation can advance at most one ordered step in each declaration.
            hits = [s.id for s in entry.card.steps
                    if _matches(s, name, resource or {}, answer)]
            if hits or answer is not None:
                emit("skill_evaluated", skill_id=entry.key, matches=hits,
                     evidence="answer" if answer is not None else "tool",
                     call_id=call_id, shared=len(self.active) > 1)
