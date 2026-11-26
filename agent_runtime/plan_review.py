"""Compatibility import. The implementation moved to ``oi_core.plan_review``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.plan_review`` directly.
"""
from __future__ import annotations

from oi_core.plan_review import (
    PlanReviewOutcome,
    PlanReviewReport,
    PlanReviewSession,
    PlanSnapshot,
    ReviewFinding,
    _findings,
    _report_body,
    blocks_harvest,
    freeze_plan,
    open_plan_review_session,
    parse_review_report,
    plan_review_session_id,
    record_plan_review,
    review_event_payload,
    run_plan_review,
)

__all__ = [
    "PlanReviewOutcome",
    "PlanReviewReport",
    "PlanReviewSession",
    "PlanSnapshot",
    "ReviewFinding",
    "_findings",
    "_report_body",
    "blocks_harvest",
    "freeze_plan",
    "open_plan_review_session",
    "parse_review_report",
    "plan_review_session_id",
    "record_plan_review",
    "review_event_payload",
    "run_plan_review",
]
