"""独立的计划符合性复核会话。只读工具集，用量不计入主循环。"""
from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Mapping
from dataclasses import dataclass

from .budget import RequestAttemptBudget
from .policy import CapabilityPolicy
from .tools import TOOL_SPECS, read_only_tool_names
from .usage import UsageMeter


@dataclass(frozen=True)
class PlanSnapshot:
    """复核开始时冻结的步骤清单。之后改 RuntimeState.plan 不会影响它。"""

    steps: tuple[tuple[str, str, str, tuple[str, ...]], ...]

    def step_ids(self) -> tuple[str, ...]:
        return tuple(step[0] for step in self.steps)


@dataclass
class PlanReviewSession:
    session_id: str
    tool_names: frozenset[str]
    policy: CapabilityPolicy
    request_budget: RequestAttemptBudget
    usage: UsageMeter
    cancel_event: threading.Event
    tool_calls: int = 0


@dataclass(frozen=True)
class ReviewFinding:
    step_id: str
    evidence: tuple[str, ...]
    detail: str = ""


@dataclass(frozen=True)
class PlanReviewReport:
    compliance: tuple[ReviewFinding, ...]
    deviation: tuple[ReviewFinding, ...]
    omission: tuple[ReviewFinding, ...]


@dataclass
class PlanReviewOutcome:
    session: PlanReviewSession
    snapshot: PlanSnapshot
    raw: object
    report: PlanReviewReport | None = None
    blocks_harvest: bool = False
    event: object = None


def plan_review_session_id(parent_session_id: str, review_turn: int) -> str:
    if not isinstance(parent_session_id, str) or not parent_session_id.strip():
        raise ValueError("parent session ID is required")
    if type(review_turn) is not int or review_turn < 0:
        raise ValueError("review turn must be a non-negative integer")
    identity = f"{parent_session_id}\0plan-review\0{review_turn}".encode("utf-8")
    return "plan-review-" + hashlib.sha256(identity).hexdigest()


def freeze_plan(state) -> PlanSnapshot:
    return PlanSnapshot(tuple(
        (step.id, step.goal, step.status, tuple(step.evidence))
        for step in state.plan
    ))


def open_plan_review_session(parent_session_id: str, review_turn: int = 0,
                             specs: Mapping | None = None) -> PlanReviewSession:
    """能力集只含 read_only_tool_names。取消信号不与父会话共用。"""
    table = TOOL_SPECS if specs is None else specs
    names = read_only_tool_names(table)
    capabilities = frozenset(
        capability
        for name, spec in table.items()
        if name in names
        for capability in spec.capabilities
    )
    return PlanReviewSession(
        session_id=plan_review_session_id(parent_session_id, review_turn),
        tool_names=names,
        policy=CapabilityPolicy(capabilities, read_only=True),
        request_budget=RequestAttemptBudget(),
        usage=UsageMeter(),
        cancel_event=threading.Event(),
    )


def parse_review_report(payload) -> PlanReviewReport:
    """把桩会话或模型输出收成 compliance / deviation / omission。"""
    body = _report_body(payload)
    return PlanReviewReport(
        compliance=_findings(body.get("compliance")),
        deviation=_findings(body.get("deviation")),
        omission=_findings(body.get("omission")),
    )


def review_event_payload(report: PlanReviewReport) -> dict:
    """台账里的三段正文和摘要。"""

    def dump(items: tuple[ReviewFinding, ...]) -> list[dict]:
        return [{"step_id": item.step_id, "evidence": list(item.evidence),
                 "detail": item.detail} for item in items]

    return {
        "compliance": dump(report.compliance),
        "deviation": dump(report.deviation),
        "omission": dump(report.omission),
        "summary": {
            "compliance": len(report.compliance),
            "deviation": len(report.deviation),
            "omission": len(report.omission),
        },
    }


def record_plan_review(store, session_id: str, run_id: str, report: PlanReviewReport,
                       *, emit=None):
    """写入 plan_review。能走运行时发射器就走，否则保持 store 直写回退。

    输入：store、会话/运行标识、已解析报告；可选 ``emit`` 为
    ``callable(kind, **payload)``，返回事件或 None。前置：report 可序列化。
    易误解点：传入 emit 后，事件的 session_id/run_id/trace_id/sequence 由运行时
    填充，不再手工构造 RuntimeEvent；不传 emit 时维持今天的
    append_event → append_run_event 回退，旧调用方只传旧参数即可工作。
    """
    payload = review_event_payload(report)
    if callable(emit):
        return emit("plan_review", **payload)
    from uuid import uuid4

    from .contracts import RuntimeEvent
    from .storage import RuntimeStoreError

    event = RuntimeEvent(
        event_id=uuid4().hex, session_id=session_id, run_id=run_id,
        turn_id="", sequence=0, kind="plan_review", payload=payload,
    )
    try:
        return store.append_event(event)
    except RuntimeStoreError:
        return store.append_run_event(session_id, run_id, "plan_review", payload)


def blocks_harvest(report: PlanReviewReport, *, enabled: bool = False,
                   max_deviations: int = 0, max_omissions: int = 0) -> bool:
    """默认只记录，不拦住答案收割。质量门打开后，偏差或遗漏超过阈值才拦截。"""
    if not enabled:
        return False
    return (len(report.deviation) > max_deviations
            or len(report.omission) > max_omissions)


def _report_body(payload) -> Mapping:
    if isinstance(payload, str):
        payload = json.loads(payload)
    if not isinstance(payload, Mapping):
        raise ValueError("plan review report must be an object")
    nested = payload.get("report")
    if isinstance(nested, str):
        nested = json.loads(nested)
    if isinstance(nested, Mapping):
        return nested
    return payload


def _findings(value) -> tuple[ReviewFinding, ...]:
    if not value:
        return ()
    if not isinstance(value, (list, tuple)):
        raise ValueError("review section must be a list")
    found = []
    for item in value:
        if isinstance(item, str):
            found.append(ReviewFinding(item, ()))
            continue
        if not isinstance(item, Mapping):
            raise ValueError("review finding must be an object")
        evidence = item.get("evidence") or ()
        if isinstance(evidence, str):
            evidence = (evidence,)
        found.append(ReviewFinding(
            str(item.get("step_id") or item.get("id") or ""),
            tuple(str(piece) for piece in evidence),
            str(item.get("detail") or ""),
        ))
    return tuple(found)


def run_plan_review(state, *, complete, executed=(), session: PlanReviewSession | None = None,
                    parent_session_id: str = "plan-review-parent", review_turn: int = 0,
                    quality_gate: bool = False, max_deviations: int = 0,
                    max_omissions: int = 0, journal=None, journal_session_id: str = "",
                    journal_run_id: str = "", emit=None):
    """跑一次隔离复核。不改调用方的预算，也不增加主循环工具调用计数。

    ``emit`` 透传给 record_plan_review；传入时复核事件走运行时发射器，不传时
    维持 journal 直写。其余签名与既有调用方完全兼容。
    """
    if not callable(complete):
        raise TypeError("complete must be callable")
    session = session or open_plan_review_session(parent_session_id, review_turn)
    snapshot = freeze_plan(state)
    if not session.request_budget.reserve_attempt():
        raise RuntimeError("plan review budget exhausted")
    session.usage.begin()
    session.usage.begin_attempt()
    raw = None
    try:
        raw = complete(snapshot, executed)
    finally:
        if isinstance(raw, Mapping) and isinstance(raw.get("usage"), Mapping):
            session.usage.record_usage(raw)
        session.usage.finish_attempt()
        session.usage.end()
    report = parse_review_report(raw)
    event = None
    if journal is not None:
        if not journal_session_id or not journal_run_id:
            raise ValueError("journal session and run ids are required")
        event = record_plan_review(journal, journal_session_id, journal_run_id, report,
                                   emit=emit)
    return PlanReviewOutcome(
        session, snapshot, raw, report,
        blocks_harvest(report, enabled=quality_gate, max_deviations=max_deviations,
                       max_omissions=max_omissions),
        event,
    )
