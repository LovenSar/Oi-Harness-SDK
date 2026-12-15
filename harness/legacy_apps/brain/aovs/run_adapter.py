"""Drive a whole AOVS research run through one long-lived task driver."""
from __future__ import annotations

import threading
import time
from typing import Any

from agent_runtime.task_driver import TaskAdapter, TurnDecision

from .context import profile_fingerprint
from .counting import count_request
from .providers import build_request
from .tools import SPECS
from .util import AppError, uid


def _run_level_status(run_status: str) -> str:
    """Map a domain run status to the durable task status vocabulary."""
    if run_status in {"needs_review", "awaiting_approval"}:
        return "waiting_approval"
    if run_status == "needs_reconciliation":
        return "needs_reconciliation"
    if run_status == "cancelled":
        return "cancelled"
    if run_status in {"error", "budget", "incomplete", "blocked",
                      "interrupted"}:
        return "failed"
    # paused and other resumable stops keep the task recoverable.
    return "running"


class AOVSRunAdapter(TaskAdapter):
    """Present one research run as a single driver-owned long-lived task.

    The driver keeps the run-level task across turns. Each turn still builds a
    step runtime through :class:`AOVSCoreBridge`, so one provider response
    remains a durable transaction boundary.
    """

    def __init__(self, engine: Any, rid: str, *, cancel_event: Any = None):
        self.engine = engine
        self.store = engine.store
        self.bridge = engine.core_bridge
        self.runtime_store = engine.runtime_store
        self.rid = rid
        self.cancel_event = cancel_event or threading.Event()
        initial = self.store.run(rid)
        self._base_elapsed = initial["elapsed"]
        self._start = time.monotonic()
        self.session_id = f"aovs-run-{rid}"
        self.task_id = self.session_id
        self.request_id = rid
        if self.runtime_store.get_session(self.session_id) is None:
            self.runtime_store.create_session(self.session_id, {
                "domain": "research", "runtime": "run-driver",
                "aovs_run_id": rid,
            })
        self._step_adapter: Any = None
        self._activated = False
        self._skip_decision: TurnDecision | None = None

    def task_budget(self) -> dict:
        record = self.store.run(self.rid)
        return {"max_seconds": record["max_seconds"]}

    def task_deadline(self):
        return None

    def build_runtime(self, *, cancel_event=None):
        rid = self.rid
        if not self._activated:
            if not self.engine._set_active_status(rid, "running", error=""):
                return self._stop_for_current_state("activation_lost")
            self._activated = True
        record = self.store.run(rid)
        elapsed = self._base_elapsed + time.monotonic() - self._start
        self.store.update_run(rid, elapsed=elapsed)
        if elapsed >= record["max_seconds"]:
            raise AppError("达到累计运行时间预算；可调整上限后继续", 409, "budget")

        checkpoint = record["checkpoint"]
        if checkpoint.get("phase") == "review" and record["report"]:
            self.engine._review(rid)
            return self._stop_for_current_state("review_finished")
        if checkpoint.get("pending"):
            pending = checkpoint["pending"]
            if pending.get("runtime_core") and not pending.get(
                    "core_history_committed"):
                # A saved response whose results were never committed must be
                # replayed by a step runtime, not by the legacy tool loop.
                if pending.get("next", 0) != 0 or pending.get("results"):
                    raise AppError(
                        "共享运行时发现部分旧检查点；拒绝切回旧工具循环",
                        409, "runtime_recovery_required")
                profile = checkpoint.get("profile")
                if not isinstance(profile, dict):
                    raise AppError(
                        "共享运行时检查点缺少模型配置；拒绝重建旧请求",
                        409, "runtime_checkpoint_invalid")
                source = self.engine._demo_source(record["project_id"])
                step_adapter, _last = self.bridge.prepare_step(
                    record, profile, checkpoint, "", source,
                    self.cancel_event, self.engine._invoke,
                    saved_response=True, bind_task=False)
                self._step_adapter = step_adapter
                return step_adapter.build_runtime(
                    cancel_event=self.cancel_event)
            self.engine._pending(rid, checkpoint)
            if self.engine._halt(rid):
                return self._stop_for_current_state("paused")
            record = self.store.run(rid)
            checkpoint = record["checkpoint"]
            if record["report"] and checkpoint.get("phase") == "review":
                self.engine._review(rid)
                return self._stop_for_current_state("review_finished")

        self.store.drain_outbox(record["project_id"])
        profile, decision = self.engine.scheduler.choose(record)
        if decision["action"] in {"recover", "reframe", "verify"}:
            checkpoint["force_rebuild"] = True
        guidance = ("\n运行时本轮建议：" + decision["action"] +
                    "；可观察瓶颈：" + decision["bottleneck"] + "。建议不是事实证明。")
        checkpoint = self._maybe_rebuild(record, profile, checkpoint)
        if self._search_requested(record, profile, checkpoint, decision):
            return self._skip_decision
        source = self.engine._demo_source(record["project_id"])
        step_adapter, _last = self.bridge.prepare_step(
            record, profile, checkpoint, guidance, source,
            self.cancel_event, self.engine._invoke, bind_task=False)
        self._step_adapter = step_adapter
        return step_adapter.build_runtime(cancel_event=self.cancel_event)

    def _stop_for_current_state(self, reason: str) -> None:
        run_status = self.store.run(self.rid)["status"]
        self._skip_decision = TurnDecision(
            True, _run_level_status(run_status), reason=reason)
        return None

    def _search_requested(self, record: dict, profile: dict,
                          checkpoint: dict, decision: dict) -> bool:
        signals = decision["signals"]
        options = self.store.options(record["id"])
        if not (signals.get("search_recovery") or
                (decision["action"] == "explore" and
                 options["search_mode"] != "off")):
            return False
        mode = (options["search_mode"] if options["search_mode"] != "adaptive"
                else "paired_probe")
        request_id = signals.get("requested_search")
        if signals.get("search_recovery"):
            search_result = self.engine.explorer.resume_request(
                record["id"], request_id)
            if search_result.get("needs_reconciliation"):
                self._reconcile_search(request_id, search_result)
                return True
        else:
            search_result = self._start_search(
                record, profile, checkpoint, mode, request_id)
            if search_result is None:
                return True
        chosen = search_result.get("selected_id")
        if chosen:
            candidate = self.store.object(
                record["project_id"], chosen)
            checkpoint["history"].append({
                "role": "user",
                "content": "隔离候选建议（尚未验收；不得视为独立证据）："
                           + candidate["body"]["content"][:12000]})
        self.store.update_run(self.rid, checkpoint=checkpoint)
        return False

    def _start_search(self, record: dict, profile: dict, checkpoint: dict,
                      mode: str, request_id):
        if request_id:
            obj = self.store.object(record["project_id"], request_id)
            self.store.put_object(
                record["project_id"], "search_request", obj["body"],
                self.rid, "processing", request_id)
        search_result = self.engine.explorer.run(
            self.rid, profile, checkpoint["instructions"],
            checkpoint["history"], mode, request_id=request_id)
        if request_id and (search_result.get("skipped") or
                           search_result.get("needs_reconciliation")):
            self._reconcile_search(request_id, search_result)
            return None
        if request_id:
            saved = self.store.object(record["project_id"], request_id)
            self.store.put_object(
                record["project_id"], "search_request",
                {**saved["body"], "result": search_result},
                self.rid, "completed", request_id)
        return search_result

    def _reconcile_search(self, request_id: str, search_result: dict) -> None:
        reason = (search_result.get("reason") or search_result.get("skipped")
                  or "搜索请求结果未知；请核对后再继续，不会重放模型调用。")
        self.store.require_reconciliation(
            self.rid, f"search:{request_id}", str(reason))
        self._stop_for_current_state("needs_reconciliation")

    def _maybe_rebuild(self, record: dict, profile: dict, checkpoint: dict) -> dict:
        current_revision = self.store.project(record["project_id"])["revision"]
        need_rebuild = (
            not checkpoint.get("history") or checkpoint.get("force_rebuild")
            or checkpoint.get("profile_id") != profile["id"]
            or checkpoint.get("fingerprint") != profile_fingerprint(profile)
            or checkpoint.get("project_revision") != current_revision
            or checkpoint.get("epoch_steps", 0) >= profile["rebuild_every"])
        if not need_rebuild:
            return checkpoint
        instructions, history, info = self.engine.context.build(
            record, profile, SPECS)
        rebuilt = {
            "instructions": instructions, "history": history,
            "profile_id": profile["id"], "protocol": profile["protocol"],
            "profile": profile, "fingerprint": profile_fingerprint(profile),
            "project_revision": info["project_revision"],
            "epoch_steps": 0, "epoch_id": uid("E"),
            "runtime_mode": "core-v1",
        }
        self.store.update_run(self.rid, checkpoint=rebuilt)
        self.store.event(self.rid, "context_built", {
            **info, "to_profile": profile["id"], "epoch_id": rebuilt["epoch_id"],
            "note": "重建上下文；原始资料、事件与候选结论未删除。"})
        return rebuilt

    def handle_result(self, result) -> TurnDecision:
        step_result, task_status = self._step_adapter._apply_receipts(result)
        self._step_adapter.last_result = step_result
        value = step_result.status.value
        if value == "persistence_error":
            # A failed save leaves an ambiguous state; raise instead of replaying
            # into a ledger mismatch, matching the legacy worker.
            raise AppError(
                step_result.error or "共享运行时保存失败", 409, "runtime_persistence")
        if value in {"budget_exceeded", "deadline_exceeded"}:
            raise AppError(
                step_result.error or "共享运行预算已耗尽", 409, "budget")
        if value in {"model_error", "protocol_error", "runtime_error"}:
            raise AppError(
                step_result.error or "共享运行时未能完成本轮", 502,
                step_result.error_kind or "runtime_error")
        checkpoint = self.store.run(self.rid)["checkpoint"]
        if checkpoint.get("phase") == "review" or checkpoint.get("report_ready"):
            # The report is in; run the review now instead of stopping and waiting
            # for a re-entry that the driver would never trigger on its own.
            self.engine._review(self.rid)
            final_run = self.store.run(self.rid)
            return TurnDecision(
                True, _run_level_status(final_run["status"]),
                reason="review_finished")
        # max_turns is the normal one-turn boundary. waiting_approval also
        # continues: the next build_runtime reconciles the committed pending via
        # _pending, which either parks at awaiting_approval or enters review.
        keep_going = value in {"max_turns", "waiting_approval"}
        return TurnDecision(not keep_going, task_status, reason=value)

    def handle_skip(self) -> TurnDecision:
        return self._skip_decision

    def on_cancelled(self) -> None:
        if self._step_adapter is not None:
            self._step_adapter.on_cancelled()

    def on_stale_generation(self) -> None:
        if self._step_adapter is not None:
            self._step_adapter.on_stale_generation()
