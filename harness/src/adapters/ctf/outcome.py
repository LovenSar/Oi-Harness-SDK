"""CTF 任务验收结论：把已验证题目集合聚合成 DomainOutcome。

这是验收分层设计里的 L2：输入是领域已确认的 ``solved`` 集合（只含验证器
接受的题目），输出是内核认识的唯一验收结论。它不读取平台接口，也不解释
回执；平台权威由 Router/宿主路径负责。
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from oi_core.contracts import DomainOutcome

_ACCEPTED_AUTHORITY = "automated_check"


def ctf_task_outcome(
    task: Mapping[str, Any],
    solved: Sequence[str],
    *,
    task_id: str,
    pending_reconciliation: Sequence[Any] = (),
) -> DomainOutcome:
    """生成一条 L2 验收结论。

    - 有未决副作用 → ``needs_reconciliation``；
    - 所有 required 题目都在 ``solved`` 中 → ``accepted``，证据是逐题的
      verifier 确认引用；
    - 否则 ``not_evaluated``，reason 写明缺失题目。
    """
    questions = [
        str(item.get("id")) for item in task.get("questions", [])
        if isinstance(item, Mapping) and item.get("id")
    ]
    solved_ids = {str(item) for item in solved if str(item)}
    if pending_reconciliation:
        return DomainOutcome(
            domain="ctf", task_id=task_id, status="needs_reconciliation",
            authority=_ACCEPTED_AUTHORITY,
            evidence_refs=("ctf-reconciliation:pending",),
            reason="one or more tool side effects have an unknown outcome")
    if questions and all(question_id in solved_ids for question_id in questions):
        refs = tuple(
            f"ctf-verdict:{question_id}" for question_id in questions)[:64]
        return DomainOutcome(
            domain="ctf", task_id=task_id, status="accepted",
            authority=_ACCEPTED_AUTHORITY, evidence_refs=refs, reason="")
    missing = [question_id for question_id in questions
               if question_id not in solved_ids]
    return DomainOutcome(
        domain="ctf", task_id=task_id, status="not_evaluated",
        authority=_ACCEPTED_AUTHORITY,
        evidence_refs=(f"ctf-solved:{len(solved_ids)}",) if solved_ids else (),
        reason=("missing verifier-confirmed answers: "
                + ", ".join(missing[:8])) if missing else "no required questions")
