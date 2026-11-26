"""平台能力包：客户端、邮箱通道、提交/配置工具与任务字段补齐。

核心循环不直接调用本包的邮箱与状态工具；装配层按运行环境决定哪些
平台工具进入 ``ctx.registry``（D40/D49）。本包不 import ``champion_agent``。
"""
from __future__ import annotations

from typing import Mapping

from .client import (PlatformClient, PlatformConfig, read_platform_config,
                     retry_after_seconds)
from .mailbox import (MessageBudget, render_fleet_status, send_agent_message)
from .tasks import (case_card_tags, enrich_task, is_reverse_challenge, read_task,
                    task_with_tags)
from .tools import configure_platform, submit_flag

__all__ = [
    "PlatformClient", "PlatformConfig", "read_platform_config",
    "retry_after_seconds", "MessageBudget", "render_fleet_status",
    "send_agent_message", "case_card_tags", "enrich_task",
    "is_reverse_challenge", "read_task", "task_with_tags",
    "configure_platform", "submit_flag", "available_platform_tools",
]


def available_platform_tools(environ: Mapping[str, str], *, worker: bool) -> frozenset[str]:
    """Return the platform tools eligible for registry binding in this run.

    - ``send_message`` needs a configured mailbox (db + sender id).
    - ``fleet_status`` needs a router status snapshot path.
    - ``configure_platform`` is a non-worker console tool, registered only
      when a platform endpoint/credentials are already configured (D40).

    Without any of these the platform package contributes no bindings; local
    tools (bash/read/write/kb/record_answer) are unaffected (D49).
    """
    names: set[str] = set()
    if (environ.get("CTF_MAILBOX_DB", "").strip()
            and environ.get("CTF_MAILBOX_ID", "").strip()):
        names.add("send_message")
    if environ.get("CTF_ROUTER_STATUS", "").strip():
        names.add("fleet_status")
    if not worker:
        configured = bool(environ.get("CORTEX_AGENT_URL")
                          or (environ.get("CTFY_PLATFORM_URL")
                              and environ.get("CTFY_TOKEN")))
        if configured:
            names.add("configure_platform")
    return frozenset(names)
