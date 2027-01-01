"""Context-window fitting for one runtime turn."""
from __future__ import annotations

import hashlib
import time
from typing import Any, Mapping

from ..context._core import (
    CONTEXT_WINDOW_BLOCKING_RATIO,
    CONTEXT_WINDOW_WARNING_RATIO,
    SUMMARY_PREFIX,
    CompactionError,
    context_window_grade,
    summary_budget_chars,
)
from ..contracts import ModelRequestContext, ModelResponse, ProtocolError, RunStatus
from ..errors import ModelErrorKind, ModelRequestError
from ..context.llm_compact import LlmAutoCompactor
from ..observability.diagnostics import timed_phase
from .adapters import _context_output_limit, _estimate_request_tokens
from .hooks import CompactHookContext


def _find_compacted_summary(messages) -> str:
    return next(
        (str(message.get("content") or "") for message in messages
         if str(message.get("content") or "").startswith(SUMMARY_PREFIX)), "")


class ContextPrepMixin:
    def _fit_context_window(self, request_messages, micro_compacted):
        def estimate_one(candidate):
            return _estimate_request_tokens(self.model, candidate, 1)

        def estimate_input(candidate):
            return _estimate_request_tokens(self.model, candidate, 0)

        def cancelled():
            return self._stop_status() is not None
        retained = self._capabilities.retained()
        summary_chars = summary_budget_chars(self.context_window_tokens,
                                            retained=retained)
        weights = self._capabilities.weights(self.workspace)
        extract_values = self._capabilities.values
        self._observe_compact("before_compact", request_messages, "auto", estimate_input)
        auto_compacted = False
        auto_provenance = None
        # 职责：auto 调用前的两道前置闸门，顺序固定为先熔断、后 rapid-refill。
        if self._auto_compact_skip_reason() is None:
            request_messages, auto_compacted, auto_provenance = (
                self._run_auto_compact(
                    request_messages,
                    summary_chars=summary_chars,
                    weights=weights,
                    retained=retained,
                    extract_values=extract_values,
                    estimate_input=estimate_input,
                    cancelled=cancelled,
                ))
        # 记录本趟 auto 结果，供下一轮护栏判定；overflow 与 micro 不算 auto。
        self._auto_compacted_last_turn = bool(auto_compacted)
        # Reserve the transient instruction block when fitting the window. Never
        # compact these instructions into persistent chat history.
        skills = getattr(self, "_skills", None)
        def fits(candidate, minimum):
            view = skills.with_skills(candidate) if skills else candidate
            return _estimate_request_tokens(self.model, view, minimum) <= self.compact_budget_tokens

        compact_kwargs = {}
        if self.minimum_context_output_tokens is not None:
            compact_kwargs["minimum_output_tokens"] = (
                self.minimum_context_output_tokens)
        history_messages, compacted, compact_provenance = self._compact_to_fit(
            request_messages,
            fits,
            **compact_kwargs,
            summary_chars=summary_chars,
            weights=weights,
            retained=retained,
            extract_values=extract_values,
            should_cancel=cancelled,
        )
        request_messages = self._inject_note_summary(history_messages)
        if skills:
            request_messages = skills.with_skills(request_messages)
        compacted = compacted or auto_compacted or micro_compacted
        compact_provenance = self._merge_compact_provenance(
            auto_provenance, compact_provenance, request_messages)
        compact_trigger = None
        if compacted:
            compact_trigger = self._compact_trigger_label(
                auto_compacted, micro_compacted)
            self._observe_compact(
                "after_compact", request_messages, compact_trigger, estimate_input)
        context_output_limit, context_estimate = _context_output_limit(
            self.model, request_messages, self.context_window_tokens,
        )
        minimum_output_tokens = self.minimum_context_output_tokens
        if (minimum_output_tokens is not None
                and context_output_limit < minimum_output_tokens):
            return {
                "stopped_status": RunStatus.BUDGET_EXCEEDED,
                "error": (
                    "model context window cannot preserve the configured "
                    f"minimum output tokens ({minimum_output_tokens})"),
                "error_kind": "context_window",
                "estimate": context_estimate,
                "window_grade": self._window_grade(request_messages),
            }
        event = None
        if compacted:
            self._overflow_recovery.record_success()
            event = self._compact_event(
                request_messages, compact_trigger, compact_provenance, estimate_one)
        self._observe_window_grade(request_messages)
        return {
            "messages": request_messages,
            "history_messages": history_messages,
            "compacted": compacted,
            "output_limit": context_output_limit,
            "estimate": context_estimate,
            "event": event,
        }

    def _auto_compact_skip_reason(self) -> str | None:
        """Emit and name the pre-auto gate that suppresses folding, if any.

        契约：连续失败计数、累计总数与阈值由 runtime 落地（streak/total 初值 0，
        默认上限 3），本层只负责读、增、归零与事件发射。这三个属性是本链路
        必有的运行期状态，显式访问；命名漂移直接抛 AttributeError，不再用
        getattr 静默降级成默认值。
        """
        auto_streak = self._auto_compact_failure_streak
        auto_limit = self._auto_compact_max_consecutive_failures
        if auto_streak >= auto_limit:
            # 熔断打开：跳过 auto 调用，本趟降级走 to_fit/overflow 路径；
            # 事件名与 payload 键按共享契约固定，不另造。熔断期间计数不自增。
            self._emit(
                "auto_compact_skipped",
                reason="circuit_open",
                failures=auto_streak,
                limit=auto_limit,
                total_failures=self._auto_compact_failure_total,
            )
            return "circuit_open"
        # C4：rapid refill 护栏——上一轮刚 auto 压缩过，本轮抑制 auto 折叠，
        # 避免连续两轮把历史挤进摘要；overflow(to_fit) 路径不受此护栏约束。
        if getattr(self, "_auto_compacted_last_turn", False):
            self._emit(
                "auto_compact_suppressed",
                reason="rapid_refill_guard:auto_compacted_on_previous_turn",
                previous_turn_auto_compacted=True,
                total_failures=self._auto_compact_failure_total,
            )
            return "rapid_refill"
        return None

    def _effective_keep_recent_tokens(self) -> int | None:
        # 职责：合并尾部保留 token 预算。契约：recent 为 None 表示不启用
        # token 预算，整段不传该关键字，旧按条数 keep_recent 路径行为不变；
        # 非 None 时有效预算 = max(recent, min)。
        recent_tokens = self._compact_keep_recent_tokens
        if recent_tokens is None:
            return None
        return max(recent_tokens, self._compact_keep_min_tokens)

    def _auto_compact_kwargs(
        self, *, summary_chars, weights, retained, extract_values,
        estimate_input, cancelled,
    ) -> dict[str, Any]:
        # 预算只以关键字传入；自定义注入实现不吃该参数时，由调用方
        # try/except 兜底为失败降级，不炸循环。
        kwargs: dict[str, Any] = {
            "estimate_input_tokens": estimate_input,
            "context_window_tokens": self.compact_budget_tokens,
            "compact_ratio": self.auto_compact_ratio,
            "summary_chars": summary_chars,
            "weights": weights,
            "retained": retained,
            "extract_values": extract_values,
            "should_cancel": cancelled,
            "provider_input_tokens": getattr(
                self, "_last_provider_input_tokens", None),
        }
        keep_recent_tokens = self._effective_keep_recent_tokens()
        if keep_recent_tokens is not None:
            kwargs["keep_recent_tokens"] = keep_recent_tokens
        return kwargs

    def _record_auto_compact_failure(self, exc: Exception, auto_limit: int) -> None:
        # 非取消失败语义（定论，与事件字段一致）：吞掉异常，本趟按未压缩
        # 处理，继续走 to_fit/overflow 降级路径；run 不因此停跑。连续失败
        # streak+1，生命周期累计 total+1，发 auto_compact_failed；streak 达
        # 上限再补一条 auto_compact_circuit_open。total 只增不减、成功不
        # 归零，仅新建 Runtime（新 run）复位 0。链路边界：该失败只计入本
        # 链路 streak/total，不上抛外层通用 except，因此不进
        # OverflowRecovery.record_failure 计数、不触发其 targeted recovery
        # 收口；OverflowRecovery 只统计逃出本方法的压缩异常。两条熔断链路
        # 刻意分离、互不复用、互不改写。
        auto_streak = self._auto_compact_failure_streak + 1
        self._auto_compact_failure_streak = auto_streak
        self._auto_compact_failure_total += 1
        total_failures = self._auto_compact_failure_total
        self._emit(
            "auto_compact_failed",
            error_kind=type(exc).__name__,
            streak=auto_streak,
            limit=auto_limit,
            total_failures=total_failures,
        )
        if auto_streak >= auto_limit:
            self._emit(
                "auto_compact_circuit_open",
                failures=auto_streak,
                limit=auto_limit,
                total_failures=total_failures,
            )

    def _run_auto_compact(
        self, request_messages, *, summary_chars, weights, retained,
        extract_values, estimate_input, cancelled,
    ):
        auto_limit = self._auto_compact_max_consecutive_failures
        auto_kwargs = self._auto_compact_kwargs(
            summary_chars=summary_chars,
            weights=weights,
            retained=retained,
            extract_values=extract_values,
            estimate_input=estimate_input,
            cancelled=cancelled,
        )
        if isinstance(self._auto_compact, LlmAutoCompactor):
            auto_kwargs["complete_override"] = self._compaction_model_caller(summary_chars)
        try:
            compacted, auto_compacted, provenance = self._auto_compact(
                request_messages, **auto_kwargs)
        except Exception as exc:
            # 前置：先判取消态。非 None 说明异常由取消引起，必须原样抛出，
            # 交外层 _prepare_context_window 的取消分支处理，不计失败、不降级。
            if self._stop_status() is not None:
                raise
            self._record_auto_compact_failure(exc, auto_limit)
            return request_messages, False, None
        # 成功归零连续失败计数。易误解点：熔断在本实例内不自愈——熔断打开后
        # auto 每轮被跳过、根本不产生调用，走不到本分支；streak 只在新建
        # Runtime（新 run）时由 runtime 初值 0 复位，不另发事件。
        self._auto_compact_failure_streak = 0
        return compacted, auto_compacted, provenance

    def _compaction_model_caller(self, summary_chars: int):
        """Bind one LLM summary request to this run's budget and cancellation.

        The compactor asks for a text summary, not tool calls, so the request
        must go through the same admission path as a normal turn: one budget
        attempt, the run's cancel event, the run deadline, and the run's usage
        totals. Otherwise a compaction call is an invisible provider request
        that neither the budget nor the run summary accounts for.
        """
        def call(messages: list[dict[str, Any]]) -> ModelResponse:
            return self._complete_compaction_model(messages, summary_chars)
        return call

    def _complete_compaction_model(self, messages: list[dict[str, Any]],
                                   summary_chars: int | None = None) -> ModelResponse:
        """Run an LLM summary through this run's budget and cancellation contract."""
        if self._stop_status() is not None:
            raise CompactionError("run stopped before model compaction")
        if summary_chars is None:
            summary_chars = getattr(self._auto_compact, "max_summary_chars", 6_000)
        output_limit = max(1, min(
            getattr(self.model, "output_token_limit", max(1, summary_chars // 3)),
            max(1, summary_chars // 3)))
        reservation = _estimate_request_tokens(self.model, messages, output_limit)
        if type(reservation) is not int or reservation < 0:
            raise ProtocolError("compaction token estimate must be non-negative")
        budget = self.request_budget
        attempts_before = budget.attempts_used
        started = time.monotonic()
        budget.begin_request()
        self._emit_budget_snapshot("request_prepared", token_reservation=reservation)
        diagnostic_request = self._diagnostic_model_request_started("compaction")
        response = None
        try:
            def reserve_attempt() -> bool:
                # An adapter may wait before admitting a retry. Recheck the run
                # stop gate at each admission, not only before entering it.
                stopped = self._stop_status()
                if stopped is not None:
                    self._emit_budget_snapshot(
                        "attempt_rejected", token_reservation=reservation,
                        reason=stopped.value)
                    return False
                admitted = budget.reserve_attempt(reservation)
                self._emit_budget_snapshot(
                    "reserved" if admitted else "attempt_rejected",
                    attempt_number=budget.attempts_used if admitted else None,
                    token_reservation=reservation,
                    reason="" if admitted else budget.exhausted_reason)
                return admitted

            contextual = getattr(self.model, "complete_with_context", None)
            if callable(contextual):
                response = contextual(
                    messages,
                    ModelRequestContext(
                        self.cancel_event, reserve_attempt, self.deadline,
                        output_limit,
                        capabilities=getattr(self, "_model_capabilities", None),
                        reasoning_effort=getattr(self, "reasoning_effort", None),
                        allow_tool_calls=False,
                        on_observation=self._model_observation_callback(
                            diagnostic_request)))
            else:
                if not reserve_attempt():
                    raise ModelRequestError(
                        "model request attempt budget exhausted",
                        kind=ModelErrorKind.BUDGET_EXCEEDED, retryable=False)
                cancellable = getattr(self.model, "complete_with_cancel", None)
                response = (cancellable(messages, self.cancel_event)
                            if callable(cancellable) else self.model.complete(messages))
            if not isinstance(response, ModelResponse):
                raise ProtocolError("compaction model must return ModelResponse")
            attempts = budget.attempts_used - attempts_before
            # 空回复后的新请求可分别计量，HTTP重试仅保留末次用量。
            attempt_usage = (response.input_tokens, response.output_tokens)
            if attempts > 1:
                covered = response.metrics.get("usage_covered_attempts")
                if not (
                    type(covered) is int
                    and covered == response.request_attempts == attempts
                    and response.input_tokens is not None
                    and response.output_tokens is not None
                ):
                    attempt_usage = (None, None)
            settled = budget.settle_request(*attempt_usage)
            self._emit_budget_snapshot(
                "settled", input_tokens=attempt_usage[0],
                output_tokens=attempt_usage[1], settled_tokens=settled)
            self._diagnostic_model_request_finished(
                diagnostic_request, "completed")
        except Exception as exc:
            error_category = getattr(getattr(exc, "kind", None), "value", None)
            self._diagnostic_model_request_finished(
                diagnostic_request, "failed",
                error_category or type(exc).__name__)
            attempts = budget.attempts_used - attempts_before
            # A later retry error can report only its own usage. Earlier
            # attempts remain unknown, so settle the full reservation instead.
            attempt_usage = ((None, None) if attempts > 1 else (
                getattr(exc, "input_tokens", None),
                getattr(exc, "output_tokens", None)))
            try:
                settled = budget.settle_request(*attempt_usage)
                self._emit_budget_snapshot(
                    "settled", input_tokens=attempt_usage[0],
                    output_tokens=attempt_usage[1], settled_tokens=settled)
            finally:
                totals = getattr(self, "_active_run_totals", None)
                if totals is not None:
                    totals.finish_model_call(started)
                    no_usage_reported = all(value is None for value in attempt_usage)
                    stopped_before_dispatch = (
                        attempts == 0 and self._stop_status() is not None)
                    known_not_dispatched = (
                        attempts == 0 and no_usage_reported and (
                            getattr(exc, "kind", None) in {
                                ModelErrorKind.BUDGET_EXCEEDED,
                                ModelErrorKind.INVALID_REQUEST}
                            or stopped_before_dispatch))
                    if not known_not_dispatched:
                        totals.record_usage(attempts, *attempt_usage)
                        if type(attempt_usage[0]) is int and attempt_usage[0] > 0:
                            totals.cache_read_complete = False
            raise
        totals = getattr(self, "_active_run_totals", None)
        if totals is not None:
            totals.finish_model_call(started, response)
            totals.record_usage(
                attempts, *attempt_usage)
            totals.record_cache_usage(response)
        return response

    def _merge_compact_provenance(
        self, auto_provenance, compact_provenance, request_messages,
    ):
        if auto_provenance is not None:
            compact_provenance = {**(compact_provenance or {}), **auto_provenance}
        if compact_provenance is None:
            return None
        merged = dict(compact_provenance)
        final_summary = _find_compacted_summary(request_messages)
        if final_summary:
            # The auto pass and the overflow pass can fold different amounts.
            # The digest must name the summary actually sent.
            merged["summary_sha256"] = hashlib.sha256(
                final_summary.encode("utf-8")).hexdigest()
        return merged

    @staticmethod
    def _compact_trigger_label(auto_compacted, micro_compacted) -> str:
        # 标注要跟实际生效的层级一致：只有 auto 折叠才记 auto，纯微压缩记
        # micro，其余走 overflow，否则事后统计会把 micro 洗成 auto。
        if auto_compacted:
            return "auto"
        if micro_compacted:
            return "micro"
        return "overflow"

    def _compact_event(
        self, request_messages, compact_trigger, compact_provenance, estimate_one,
    ) -> dict[str, Any]:
        event = {
            "original_estimated_request_tokens": estimate_one(self.messages),
            "compacted_estimated_request_tokens": estimate_one(request_messages),
            "original_message_count": len(self.messages),
            "compacted_message_count": len(request_messages),
            "history_replaced": False,
            "trigger": compact_trigger,
        }
        if compact_provenance is not None:
            event.update(compact_provenance)
        return event

    def _persist_summary_message(self, request_messages, provenance) -> None:
        """把压缩摘要落盘为一条 source='summary' 消息，带折叠区间元数据。

        职责：压缩结果给模型看的同时，持久化一条摘要供重启裁剪历史。输入：本轮
        请求副本消息、压缩 provenance（含 folded_ordinal_start/end）；无返回。
        前置：journal 存在且 run 进行中。易误解点：摘要正文取请求副本里
        SUMMARY_PREFIX 开头那条，禁止二次改写；折叠边界复用 provenance 已算好的
        序号，不重新推导、不用 len(messages) 猜。落盘失败只发
        summary_persist_failed 事件，不中断 run，也不写入 journal_error（摘要是
        重启收益，不是权威数据）；请求侧压缩结果照常发送。
        """
        if provenance is None or self.journal is None:
            return
        start = provenance.get("folded_ordinal_start")
        end = provenance.get("folded_ordinal_end")
        if type(start) is not int or type(end) is not int:
            return
        summary = next(
            (str(message.get("content") or "") for message in request_messages
             if str(message.get("content") or "").startswith(SUMMARY_PREFIX)), "")
        if not summary:
            return
        # provenance 的 start/end 是请求副本 enumerate 下标，与 DB ordinal 在存在
        # 未落盘注入消息时会错位；落盘前翻译成真实 ordinal。翻译不到（下标超出已
        # 落盘条数）夹取到最大 ordinal 并标 scope_partial。桩 journal 无翻译方法时
        # 退回原下标，行为不变。
        scope: dict[str, Any] = {"start": start, "end": end}
        translate = getattr(self.journal, "message_ordinal_at", None)
        if callable(translate):
            actual_max = self.journal.message_max_ordinal(self.session_id)
            start_db = translate(self.session_id, start)
            end_db = translate(self.session_id, end)
            partial = False
            if start_db is None:
                start_db, partial = actual_max, True
            if end_db is None:
                end_db, partial = actual_max, True
            scope = {"start": start_db, "end": end_db}
            if partial:
                scope["scope_partial"] = True
        message = {
            "role": "assistant",
            "content": summary,
            "_summary_scope": scope,
        }
        try:
            self.journal.append_messages(self.session_id, [message],
                                         run_id=self.run_id, source="summary")
        except Exception as exc:
            self._emit("summary_persist_failed",
                       error=f"{type(exc).__name__}: {exc}"[:1000])

    def _world_state_briefing(self) -> str:
        """Read the bounded world-state briefing the domain supplies, if any."""
        return self._capabilities.briefing(self.workspace)

    def _inject_note_summary(self, messages: list[dict[str, Any]]):
        """Attach a bounded, request-local view of persisted notes and world state."""
        summary = self._capabilities.summary(self.workspace)
        briefing = self._world_state_briefing()
        if not summary and not briefing:
            return messages
        marker = "[PERSISTED NOTES]"
        block = marker + "\nUse these durable notes first; append only new facts.\n"
        from ..reinjection import ReinjectionBudget, apply_reinjection_budget
        capped = apply_reinjection_budget(
            {"notes": summary, "world": briefing}, ReinjectionBudget.default())
        summary = capped.get("notes", "")
        briefing = capped.get("world", "")
        if summary:
            block += summary
        if briefing:
            block += ("\n\n[WORLD STATE]\nRuntime-discovered artifacts (durable; "
                      "pursue leads not yet acted on):\n" + briefing)
        result = list(messages)
        for index, message in enumerate(result):
            if not isinstance(message, Mapping):
                continue
            if message.get("role") not in {"system", "developer"}:
                continue
            content = str(message.get("content") or "")
            if marker in content:
                return result
            result[index] = {
                **message,
                "content": content + "\n\n" + block,
            }
            return result
        # V-03：没有 system/developer 承载消息时，优先在队首插入一条
        # developer 消息承载摘要；结构异常无法插入时发 note_summary_skipped
        # 事件并带回原因，两条路径都留有可观测信号。原有 system 路径不变。
        if any(not isinstance(item, Mapping) for item in result):
            self._emit(
                "note_summary_skipped",
                reason="message list contains a non-object entry; "
                       "developer summary slot unavailable")
            return messages
        try:
            result.insert(0, {"role": "developer", "content": block})
        except Exception as exc:
            self._emit(
                "note_summary_skipped",
                reason=f"developer message insert failed: {type(exc).__name__}: {exc}"[:500])
            return messages
        return result

    def _compaction_failure(self, exc: Exception) -> dict[str, Any]:
        if not isinstance(exc, CompactionError):
            exc = CompactionError(
                f"model context estimate failed: {type(exc).__name__}: {exc}", cause=exc)
        failures = self._overflow_recovery.record_failure()
        circuit_open = self._overflow_recovery.circuit_open
        status = RunStatus.BUDGET_EXCEEDED if circuit_open else RunStatus.MODEL_ERROR
        reason = ("context compaction circuit breaker open" if circuit_open
                  else "context compaction failed")
        error = f"{reason}: {exc}"[:1000]
        self._emit("runtime_error", category="context_budget", error=error,
                   consecutive_compaction_failures=failures, circuit_open=circuit_open)
        return {"stopped_status": status, "error": error, "error_kind": "compaction_failed",
                "retryable": False if circuit_open else True}

    def _prepare_context_window(self, request_messages, micro_compacted) -> dict[str, Any]:
        with timed_phase(self, "context_window"):
            return self._prepare_context_window_inner(request_messages, micro_compacted)

    def _prepare_context_window_inner(self, request_messages,
                                     micro_compacted) -> dict[str, Any]:
        last_error: Exception = CompactionError("context compaction failed")
        for attempt in range(2):
            if self._stop_status() is not None:
                return {"stopped_status": self._stop_status(),
                        "error": "run cancelled during context compaction"}
            try:
                fitted = self._fit_context_window(request_messages, micro_compacted)
            except ProtocolError:
                raise
            except Exception as exc:
                if self._stop_status() is not None:
                    return {"stopped_status": self._stop_status(),
                            "error": "run cancelled during context compaction"}
                last_error = exc
                failure = self._compaction_failure(exc)
                if failure["stopped_status"] == RunStatus.BUDGET_EXCEEDED or attempt == 1:
                    return failure
                try:
                    self._overflow_recovery.begin_targeted_recovery()
                except CompactionError:
                    return failure
                continue
            if fitted.get("stopped_status") is not None:
                return fitted
            if fitted.get("stopped_status") is not None:
                return fitted
            if fitted["output_limit"] < 1:
                return {
                    "stopped_status": RunStatus.BUDGET_EXCEEDED,
                    "error": ("model context window cannot fit the request input "
                              "and one output token"),
                    "error_kind": "context_window",
                    "estimate": fitted["estimate"],
                    "window_grade": self._window_grade(fitted["messages"]),
                }
            return fitted
        return self._compaction_failure(last_error)

    def _window_grade_and_estimate(self, messages) -> tuple[str | None, int | None]:
        try:
            estimated = _estimate_request_tokens(self.model, messages, 0)
        except Exception:
            return None, None
        if type(estimated) is not int or estimated < 0:
            return None, None
        try:
            return context_window_grade(estimated, self.compact_budget_tokens), estimated
        except (TypeError, ValueError):
            return None, None

    def _window_grade(self, messages) -> str | None:
        return self._window_grade_and_estimate(messages)[0]

    def _observe_window_grade(self, messages) -> None:
        grade, estimated = self._window_grade_and_estimate(messages)
        if grade not in {"warning", "danger"}:
            return
        self._emit(
            "context_window_pressure",
            grade=grade,
            estimated_input_tokens=estimated,
            context_window_tokens=self.context_window_tokens,
            compact_budget_tokens=self.compact_budget_tokens,
            warning_ratio=CONTEXT_WINDOW_WARNING_RATIO,
            blocking_ratio=CONTEXT_WINDOW_BLOCKING_RATIO,
            provenance="context_window_grade",
        )

    def _observe_compact(self, slot: str, messages, trigger: str, estimate_input) -> None:
        has_active = getattr(self, "_has_active_hook", None)
        if callable(has_active) and not has_active(slot):
            return
        try:
            estimated = estimate_input(messages)
        except Exception:
            estimated = 0
        if type(estimated) is not int or estimated < 0:
            estimated = 0
        summary = next(
            (str(message.get("content") or "") for message in messages
             if str(message.get("content") or "").startswith(SUMMARY_PREFIX)), "")
        context = CompactHookContext(
            session_id=self.session_id,
            run_id=self.run_id,
            trigger=trigger,
            message_count=len(messages),
            estimated_tokens=estimated,
            summary=summary if slot == "after_compact" else "",
        )
        self._observe_hook(slot, context)

