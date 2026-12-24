"""Typed views of UI-facing RuntimeEvents. Unrecognized diagnostics stay on the raw stream."""
from __future__ import annotations

from collections import Counter
from typing import Annotated, Literal, Sequence

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from .contracts import RuntimeEvent, ToolResult


class _Payload(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)


class RequestStarted(_Payload):
    kind: Literal["model_started"]
    turn: int


class MessageDelta(_Payload):
    kind: Literal["model_text_delta", "model_reasoning_delta"]
    message_id: str
    text: str

    @property
    def channel(self) -> Literal["content", "reasoning"]:
        return "content" if self.kind == "model_text_delta" else "reasoning"


class MessageCommitted(_Payload):
    kind: Literal["message_committed"]
    message_id: str


class MessageTombstone(_Payload):
    kind: Literal["message_tombstoned"]
    message_id: str
    reason: str


class ToolInput(_Payload):
    kind: Literal["model_tool_call_delta"]
    message_id: str
    call_id: str
    name: str
    phase: str
    arguments_delta: str


class ToolStarted(_Payload):
    kind: Literal["tool_started"]
    call_id: str
    name: str


class ToolFinished(_Payload):
    kind: Literal["tool_completed"]
    call_id: str
    name: str
    status: str
    side_effect_unknown: bool


class ToolTombstone(_Payload):
    kind: Literal["tool_tombstoned"]
    call_id: str
    reason: str


class BatchItem(_Payload):
    call_id: str
    name: str
    status: str
    side_effect_unknown: bool


class BatchSummary(_Payload):
    kind: Literal["tool_batch_summary"]
    items: tuple[BatchItem, ...]
    summary: str


class RunSummary(_Payload):
    kind: Literal["run_summary"]
    status: str
    turns: int


Presentation = Annotated[
    RequestStarted | MessageDelta | MessageCommitted | MessageTombstone | ToolInput
    | ToolStarted | ToolFinished | ToolTombstone | BatchSummary | RunSummary,
    Field(discriminator="kind"),
]
_DECODER = TypeAdapter(Presentation)


def present(event: RuntimeEvent) -> Presentation | None:
    """Decode a display event without trusting a payload-supplied discriminator.

    Unknown extension events and malformed payloads cannot trigger UI actions.
    The original envelope retains sequence, run, turn and diagnostic fields.
    """
    data = dict(event.payload)
    if event.kind == "tool_batch_summary" and isinstance(data.get("items"), list):
        data["items"] = tuple(data["items"])
    data["kind"] = event.kind
    try:
        return _DECODER.validate_python(data)
    except ValidationError:
        return None


def batch_payload(results: Sequence[ToolResult]) -> dict:
    """Only committed metadata, never arguments, stdout, errors or model calls."""
    items = [dict(call_id=r.call_id, name=r.name, status=r.status,
                  side_effect_unknown=r.side_effect_unknown) for r in results]
    names = Counter(r.name for r in results)
    states = Counter("待核实" if r.side_effect_unknown else
                     "完成" if r.status == "completed" else
                     "待审批" if r.status == "approval_required" else r.status
                     for r in results)
    tools = "、".join(f"{name} × {n}" for name, n in names.items())
    counts = "，".join(f"{n} 项{state}" for state, n in states.items())
    return dict(items=items, summary=f"{tools}。{counts}。")
