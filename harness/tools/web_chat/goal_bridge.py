"""Bridge the Web Chat runtime into the shared durable Goal driver."""
from __future__ import annotations

import time
from typing import Any, Mapping

from oi_core.budget import RequestAttemptBudget
from oi_core.contracts import RunStatus
from oi_core.goal import GoalDecision


class WebGoalTaskAdapter:
    """Adapt one Web Chat Goal beat to the existing AgentRuntime.

    The bridge owns no loop or persistence. ``DurableGoalRunner`` remains the
    owner of task generations, leases, checkpoints and recovery. The Web
    session only supplies the already configured runtime dependencies.
    """

    def __init__(self, session: Any, *, goal_id: str, prompt: str,
                 budget: Mapping[str, Any] | None = None,
                 first_beat: bool = True) -> None:
        self.session = session
        self.goal_id = goal_id
        self.prompt = prompt
        self._first_beat = bool(first_beat)
        self._last_run_id = ""
        self._started_at = 0.0
        self._budget = dict(budget or {})
        self.session_id = str(session.session_id)
        self.task_id = f"web-goal-task:{self.session_id}:{goal_id}"
        self.request_id = f"web-goal-request:{self.session_id}:{goal_id}"

    def task_budget(self) -> Mapping[str, Any]:
        return dict(self._budget)

    def task_deadline(self) -> float | None:
        return getattr(self.session, "run_deadline_epoch", None)

    def build_runtime(self, *, cancel_event: Any = None,
                      goal_context: str | None = None,
                      resume_plan: Any = None,
                      request_budget: RequestAttemptBudget | None = None) -> Any:
        messages = list(self.session.messages)
        if goal_context:
            messages.append({
                "role": "system",
                "content": "受控Goal上下文，仅执行当前闭环，不扩展目标。\n" + goal_context,
            })
        text = self.prompt if self._first_beat else (
            "继续当前Goal闭环。只处理尚未完成的当前步骤，并保留可核验的工具证据。"
        )
        runtime = self.session._runtime(
            messages,
            journal=self.session.store,
            start_messages=({"role": "user", "content": text},),
            start_input_id=None,
            skills=(),
            request_budget=request_budget,
        )
        self._first_beat = False
        self._last_run_id = str(getattr(runtime, "run_id", "") or "")
        self._started_at = time.monotonic()
        with self.session.lock:
            self.session.active_run_id = self._last_run_id
        return runtime

    def handle_result(self, result: Any) -> GoalDecision:
        status = getattr(getattr(result, "status", ""), "value", result.status)
        status = str(status or "failed")
        with self.session.lock:
            messages = getattr(result, "messages", None)
            if isinstance(messages, list):
                self.session.messages = messages
            self.session.status = status
        reason = str(getattr(result, "error", "") or status)[:200]
        turns = int(getattr(result, "turns", 0) or 0)
        seconds = round(max(0.0, time.monotonic() - self._started_at), 3)
        input_tokens = getattr(result, "input_tokens", None)
        output_tokens = getattr(result, "output_tokens", None)
        with self.session.lock:
            self.session._run_input_tokens = int(input_tokens or 0)
            self.session._run_output_tokens = int(output_tokens or 0)
            self.session.last_run = {
                "status": status,
                "seconds": seconds,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "finished_at": time.time(),
            }
        self.session.hub.publish(
            "run_finished",
            run_id=self._last_run_id,
            status=status,
            turns=turns,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            error=reason,
            error_kind=str(getattr(result, "error_kind", "") or ""),
            goal_id=self.goal_id,
            seconds=seconds,
        )
        if status == RunStatus.COMPLETED.value:
            verifier = getattr(self.session, "goal_verifier", None)
            verdict: Any = None
            if callable(verifier):
                try:
                    verdict = verifier(result)
                except Exception:
                    verdict = None
            verified = False
            evidence_refs: tuple[str, ...] = ()
            if isinstance(verdict, Mapping):
                verified = verdict.get("verified") is True
                raw_refs = verdict.get("evidence_refs")
                if isinstance(raw_refs, (list, tuple)):
                    evidence_refs = tuple(
                        item for item in raw_refs
                        if isinstance(item, str) and item.strip())
            elif verdict is True:
                verified = True
            if verified and evidence_refs:
                return GoalDecision(
                    stop=True, status="completed", phase="done",
                    next_action="", reason="verified", progress=turns > 0,
                    verified=True, evidence_refs=evidence_refs)
            return GoalDecision(
                stop=True, status="paused", phase="verification",
                next_action="verify", reason="awaiting_verification",
                progress=turns > 0, verified=False)
        if status == RunStatus.WAITING_APPROVAL.value:
            return GoalDecision(
                stop=True, status="waiting_approval", phase="approval",
                next_action="approve_or_reject", reason=reason)
        if status == RunStatus.NEEDS_RECONCILIATION.value:
            return GoalDecision(
                stop=True, status="needs_reconciliation", phase="reconciliation",
                next_action="reconcile", reason=reason)
        if status == RunStatus.BUDGET_EXCEEDED.value:
            return GoalDecision(
                stop=True, status="budget_exhausted", phase="budget",
                next_action="revise_budget", reason=reason)
        if status == RunStatus.CANCELLED.value:
            return GoalDecision(
                stop=True, status="cancelled", phase="cancelled",
                next_action="resume", reason=reason, verified=True)
        return GoalDecision(
            stop=True, status="failed", phase="error", next_action="recover",
            reason=reason, failure=True)

    def handle_skip(self) -> GoalDecision:
        return GoalDecision(
            stop=True, status="paused", phase="verification",
            next_action="verify", reason="runtime_skipped", verified=False)
