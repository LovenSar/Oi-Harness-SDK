"""平台无关的编排能力包：邮箱通道与本地任务读取。

平台提交、评分回执、题目问答结构与平台实例接口属于具体平台的运行时契约，
不在此包内——由模型按任务书提供的平台文档与凭据自行适配。本包不 import
``champion_agent``。
"""
from __future__ import annotations

from typing import Mapping

from adapters.ctf.ctf_platform.mailbox import (MessageBudget, render_fleet_status, send_agent_message)
from adapters.ctf.ctf_platform.tasks import (case_card_tags, is_reverse_challenge, read_task,
                    task_with_tags)

__all__ = [
    "MessageBudget", "render_fleet_status", "send_agent_message",
    "case_card_tags", "is_reverse_challenge", "read_task", "task_with_tags",
    "available_platform_tools",
]


def available_platform_tools(environ: Mapping[str, str], *, worker: bool) -> frozenset[str]:
    """Return the platform-neutral orchestration tools for this run.

    - ``send_message`` needs a configured mailbox (db + sender id).
    - ``fleet_status`` needs a router status snapshot path.

    Without either, this package contributes no bindings; local tools
    (bash/read/write/kb/record_answer) are unaffected.
    """
    names: set[str] = set()
    if (environ.get("CTF_MAILBOX_DB", "").strip()
            and environ.get("CTF_MAILBOX_ID", "").strip()):
        names.add("send_message")
    if not worker and environ.get("CTF_ROUTER_STATUS", "").strip():
        names.add("fleet_status")
    return frozenset(names)
