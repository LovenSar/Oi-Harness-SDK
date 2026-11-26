"""Task reading for the CTF domain adapter layer.

平台题目上下文的补齐（question 状态、choices、剩余作答次数）依赖具体平台的
实例接口，属于运行时契约，通用底座不再代为拉取；模型按平台文档自行获取并
自适应。本模块只负责读取本地任务并为提示词补齐本地标签。
"""
from __future__ import annotations

from typing import Any, Callable, Mapping

TagsFn = Callable[[str], list[str]]


def case_card_tags(challenge_id: str, *, load_case_card: Callable[[str], str]) -> list[str]:
    """The platform task carries no tags; the case card records them."""
    for line in load_case_card(challenge_id).splitlines():
        if line.lower().startswith("- tags:"):
            return [tag.strip() for tag in line.split(":", 1)[1].split(",") if tag.strip()]
    return []


def task_with_tags(task: Mapping[str, Any], *, tags_fn: TagsFn) -> dict[str, Any]:
    """Fill an empty tag list from the case card for every prompt consumer."""
    if not isinstance(task, dict):
        return {}
    challenge = task.get("challenge")
    if isinstance(challenge, dict) and not challenge.get("tags"):
        tags = tags_fn(str(challenge.get("id") or ""))
        if tags:
            return {**task, "challenge": {**challenge, "tags": tags}}
    return dict(task)


def read_task(*, runtime_task: Mapping[str, Any] | None,
              read_artifact: Callable[[Any], Any], work_dir: Any,
              tags_fn: TagsFn) -> dict[str, Any]:
    """Read the runtime task, completing tags from the local case card."""
    if runtime_task is not None:
        return task_with_tags(runtime_task, tags_fn=tags_fn)
    try:
        return task_with_tags(read_artifact(work_dir / "task.json"), tags_fn=tags_fn)
    except Exception:
        return {}


def is_reverse_challenge(ch: Mapping[str, Any]) -> bool:
    category = str(ch.get("category") or "").strip().lower()
    tags = {str(item).strip().lower() for item in (ch.get("tags") or [])}
    return category in {"reverse", "pwn"} or bool(
        tags & {"reverse_engineering", "reverse", "pwn", "elf", "binary"})
