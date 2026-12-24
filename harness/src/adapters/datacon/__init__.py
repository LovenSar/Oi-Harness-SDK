"""DataCon 决赛领域适配器：交付物关键值识别与跨压缩保留。

与 CTF 包对称：内核只通过 ``DomainCapabilities`` 询问本领域的高价值标记
与保留值策略，``oi_core`` 不 import 本包。识别模式收窄到 ``prompt.md`` 与
``final_pack.py`` 里出现的固定形状，避免把随机长串一并保留。
"""
from __future__ import annotations

import os
import re
from typing import Any, Mapping, Sequence

from oi_core.capabilities import DomainCapabilities
from oi_core.contracts import render_values_within_budget

from .final_pack_guard import FinalPackGuard, build_final_pack_hooks

# 提交 ZIP：<战队ID>-<CVE>.zip（prompt.md：48888-<CVE>.zip）。
ZIP_PATH_RE = re.compile(r"48888-CVE-\d{4}-\d{4,}\.zip")
# 镜像名：48888:cve-<CVE 小写>（prompt.md README 模板）。
IMAGE_RE = re.compile(r"48888:cve-[a-z0-9][a-z0-9.-]*")
# selfcheck 通过回执：.final_pack_receipts/<战队ID>-<CVE>.json（final_pack.py:131）。
RECEIPT_RE = re.compile(r"\.final_pack_receipts/48888-CVE-\d{4}-\d{4,}\.json")
# selfcheck 未通过占位标记（prompt.md / final_pack.py:361）。
SELFCHECK_FAIL_MARKER = "SELFCHECK_NOT_PASSED"
# PoC 触发证据标记：TRIGGERED: ...（prompt.md 触发判定示例）。
TRIGGERED_RE = re.compile(r"TRIGGERED:\s*\S[^\n,;]*")
# 后台任务 id：jobs.py 用 uuid4().hex[:12]，转录形态 job_id=<id> / job <id>。
JOB_ID_RE = re.compile(r"(?:job_id=|job )([0-9a-f]{12})(?![0-9a-f])")
# 交付闭环阶段判定：selfcheck/pack/verify 行内的明确结论。
DELIVERABLE_STATUS_RE = re.compile(
    r"\b(selfcheck|pack|verify)\b[^\n]{0,80}?"
    r"(rc=0|passed|ok|accepted|NOT_PASSED|failed)\b")

MAX_DATACON_VALUES = 8
DATACON_VALUE_PREFIX = "DataCon retained: "
DATACON_REMINDER = (
    "- DataCon deliverables: keep the submission ZIP path, image name, "
    "selfcheck receipt/marker, job id, and pack/verify status in notes.")


def _text_parts(message: Mapping[str, Any]) -> list[str]:
    content = message.get("content")
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [part["text"] for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)]
    return []


def _iter_values(text: str):
    body = text or ""
    yield from ZIP_PATH_RE.findall(body)
    yield from IMAGE_RE.findall(body)
    yield from RECEIPT_RE.findall(body)
    if SELFCHECK_FAIL_MARKER in body:
        yield SELFCHECK_FAIL_MARKER
    yield from TRIGGERED_RE.findall(body)
    for job_id in JOB_ID_RE.findall(body):
        yield f"job {job_id}"
    for stage, verdict in DELIVERABLE_STATUS_RE.findall(body):
        yield f"{stage} {verdict}"


def iter_datacon_values(text: str):
    """Yield DataCon high-value tokens found in one piece of text."""
    yield from _iter_values(text)


class DataConRetainedValuePolicy:
    """Keep DataCon deliverable values visible after a compaction fold.

    与 CTF 策略同一协议：``extract`` 按发现顺序去重取出必须存活的值，
    ``render`` 输出独立保留行，``reminder`` 给出记录提醒。
    """

    def extract(self, messages: Sequence[Mapping]) -> list[str]:
        found: list[str] = []
        for message in messages:
            for text in _text_parts(message):
                for value in _iter_values(text):
                    if value and value not in found:
                        found.append(value)
        return found

    def render(self, values: Sequence[str]) -> str:
        if not values:
            return ""
        return DATACON_VALUE_PREFIX + ", ".join(values[:MAX_DATACON_VALUES])

    def render_budgeted(self, values: Sequence[str], max_chars: int) -> str:
        return render_values_within_budget(
            DATACON_VALUE_PREFIX, values[:MAX_DATACON_VALUES], max_chars)

    def reminder(self) -> str:
        return DATACON_REMINDER


def final_pack_guard_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Report whether the DataCon final-pack guard is enabled in the environment."""
    env = os.environ if environ is None else environ
    return str(env.get("OI_FINAL_SUBMIT_GUARD", "")).strip().lower() in {
        "1", "true", "yes", "on"}


def datacon_capabilities(
    *,
    ledger_weights=None,
    note_summary=None,
    world_state=None,
) -> DomainCapabilities:
    """Build the capabilities a DataCon run hands to the kernel.

    ``ledger_weights`` / ``note_summary`` 读持久笔记；交付物标记抽取器与
    保留值策略固定为本域实现。
    """
    return DomainCapabilities(
        ledger_weights=ledger_weights,
        note_summary=note_summary,
        world_state=world_state,
        value_extractor=iter_datacon_values,
        retained_values=DataConRetainedValuePolicy(),
    )


__all__ = [
    "DATACON_REMINDER",
    "DataConRetainedValuePolicy",
    "DELIVERABLE_STATUS_RE",
    "IMAGE_RE",
    "JOB_ID_RE",
    "RECEIPT_RE",
    "SELFCHECK_FAIL_MARKER",
    "TRIGGERED_RE",
    "ZIP_PATH_RE",
    "FinalPackGuard",
    "build_final_pack_hooks",
    "datacon_capabilities",
    "final_pack_guard_enabled",
    "iter_datacon_values",
]
