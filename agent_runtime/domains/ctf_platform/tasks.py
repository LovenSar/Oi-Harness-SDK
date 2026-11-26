"""Task enrichment and challenge tagging for the CTF domain adapter layer.

Platform question-state merging only runs when an instance id, token and base
URL are all present; a local task returns unchanged (D42). Tag completion fills
an empty platform tag list from the local case card, never contacting a
platform. This module does not import ``champion_agent``.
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


def enrich_task(task: Mapping[str, Any], *, transport: Callable[..., Mapping[str, Any]],
                environ: Mapping[str, str], atomic_json: Callable[..., None],
                work_dir: Any) -> Mapping[str, Any]:
    """Merge the platform's current question state into the task payload.

    task.json carries ids and prompts but not choices, unlock state or the
    remaining attempt count. A single-select question is unanswerable without
    its choices, so fetch the instance record once before the run. Without an
    instance id, token or base URL the task is returned unchanged.
    """
    instance_id = str(task.get("target_instance") or "")
    token = environ.get("CTFY_TOKEN", "")
    base = (environ.get("CTFY_PLATFORM_URL") or task.get("platform_url") or "").rstrip("/")
    if not instance_id or not token or not base:
        return task
    try:
        data = transport(base + "/api/v1/instances/" + instance_id,
                         token, "GET", None, timeout=20)
    except Exception:
        return task
    remote = data.get("questions")
    if not isinstance(remote, list):
        return task
    by_id = {str(q.get("id")): q for q in remote
             if isinstance(q, dict) and q.get("id")}
    merged, known = [], set()
    for question in task.get("questions", []):
        qid = str(question.get("id") or "")
        extra = by_id.get(qid, {})
        if extra.get("unlocked") is False:
            continue
        item = dict(question)
        for key in ("mode", "choices", "answered_correctly", "attempts_remaining"):
            if key in extra:
                item[key] = extra[key]
        merged.append(item)
        known.add(qid)
    for qid, question in by_id.items():
        if qid in known or question.get("unlocked") is False:
            continue
        merged.append({key: question.get(key) for key in
                        ("id", "prompt", "mode", "choices",
                         "answered_correctly", "attempts_remaining")
                        if key in question})
    if not merged:
        return task
    task = dict(task)
    task["questions"] = merged
    try:
        atomic_json(work_dir / "task.json", task)
    except Exception:
        pass
    return task


def is_reverse_challenge(ch: Mapping[str, Any]) -> bool:
    category = str(ch.get("category") or "").strip().lower()
    tags = {str(item).strip().lower() for item in (ch.get("tags") or [])}
    return category in {"reverse", "pwn"} or bool(
        tags & {"reverse_engineering", "reverse", "pwn", "elf", "binary"})
