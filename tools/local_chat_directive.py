"""Deliver an operator instruction to the Router commander.

The operator sits in front of the console. An instruction from there
outranks the commander's own plan, so it travels through the router
mailbox: the Router picks it up on its next tick, puts it in the
commander's brief, and the commander thinks again with it.
"""
from __future__ import annotations

import os
from typing import Any

from agent_runtime.orchestration import MailboxError, send_message

OPERATOR_SENDER = "operator"
MAX_DIRECTIVE_CHARS = 600


def deliver(text: str, target: str = "router") -> dict[str, Any]:
    """Post the operator's instruction to the commander or to a worker.

    The commander listens on the "router" mailbox; a worker listens on the
    mailbox named after the challenge it is working on.
    """
    mailbox = os.environ.get("CTF_MAILBOX_DB", "").strip()
    if not mailbox:
        raise RuntimeError("这个控制台没有配置邮箱，指令送不到 Router")
    body = " ".join(str(text or "").split())
    if not body:
        raise ValueError("指令不能为空")
    if len(body) > MAX_DIRECTIVE_CHARS:
        raise ValueError(f"指令不能超过 {MAX_DIRECTIVE_CHARS} 字")
    recipient = str(target or "").strip() or "router"
    try:
        record = send_message(mailbox, sender=OPERATOR_SENDER,
                              recipient=recipient, text=body, kind="question",
                              extra={"operator_directive": "1"})
    except MailboxError as exc:
        raise RuntimeError(str(exc)) from exc
    return {"ok": True, "seq": record.get("seq"), "text": body,
            "target": record.get("mailbox", recipient)}


__all__ = ["MAX_DIRECTIVE_CHARS", "OPERATOR_SENDER", "deliver"]
