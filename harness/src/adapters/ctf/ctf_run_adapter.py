"""把整个 CTF 多轮 run 呈现为一个 TaskDriver 拥有的长生命周期 task。

领域策略、工具回执、journal 仍由 CTF 提供；本类只负责把每轮决策
（停止检查、planner 旁路、solver runtime、结果处理）映射到 driver 契约。
一次 provider 响应仍是一个持久化事务边界。
"""
from __future__ import annotations

import json
import math
import os
import re
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable

from oi_core.budget import CheckpointedRequestBudget
from oi_core.context import LlmAutoCompactor, OverflowRecovery
from oi_core.note_memory import ledger_weights, read_note_summary
from oi_core.plan_mode import apply_saved_plan_phase
from oi_core.policy import default_deny_rules
from oi_core.contracts import RunStatus, ToolCall, ToolResult
from oi_core.orchestration import MailboxError, MailboxStore, message_is_interrupt
from oi_core.task_driver import TaskAdapter, TurnDecision
from oi_core.tools import shell_exit_code
from adapters.ctf import ctf_capabilities
from adapters.ctf.outcome import ctf_task_outcome
from adapters.ctf.verifier import iter_flag_candidates
from adapters.ctf.provider import CTFToolExecutor
from adapters.ctf.ctf_blackboard import ENV_KEY, mark_explored, unexplored_leads
from adapters.ctf.ctf_command_monitor import CTFCommandMonitor
from adapters.ctf.ctf_context import CTFToolContext
from adapters.ctf.ctf_planner import build_planner_prompt
from adapters.ctf.ctf_runtime import ctf_task_fully_solved
from adapters.ctf.ctf_strategy import progress_signature, technique_hint
from adapters.ctf.ctf_submission import adjudicate_answer, local_answer_verifier, record_answer_text
from adapters.ctf.ctf_tools import ToolBinding
from adapters.ctf.ctf_tools import browser as _ctf_browser

# The planner text is truncated to 2500 characters before injection, so a 6000
# token answer only burns wall-clock time and output tokens on text that is
# discarded.  Three short steps plus the required observables fit in 1400
# tokens; the prompt asks for under 1200 characters.

# 生产装配的压缩参数：与长跑驱动验证过的取值一致，避免「配置只在驱动里成立」。
# micro 线贴到 auto 的 90%（窗口 1,048,576 × 0.72 = 754,974），auto 线仍为 0.8；
# 尾部保留 40k token，micro 只清可回捞工具的旧输出，其余消息留给 auto 决策。
MICRO_COMPACT_WINDOW_RATIO = 0.72
COMPACT_KEEP_RECENT_TOKENS = 40_000
MICRO_COMPACT_TOOL_ALLOWLIST = ("read_file", "read_files", "bash", "bash_batch")
PLANNER_OUTPUT_TOKENS = 4096


FLAG_QUESTION_MODES = frozenset({"", "static", "dynamic", "flag"})

# A timeout is normally an uncertain side effect. These commands cannot write
# on their own, so a timeout only means the probe was slow; the run can keep
# going instead of stopping for reconciliation.
_READ_ONLY_SHELL = re.compile(
    r"^\s*(?:grep|rg|ls|cat|head|tail|sed\s+-n|wc|file|strings|xxd|hexdump|"
    r"readelf|objdump|nm|stat|du|df|pwd|echo|printf|which|type|id|uname)\b")
_WRITE_SHELL = re.compile(
    r"(?:>>|(?<![0-9])>|\|\s*(?:tee|sponge)\b|--delete\b|-delete\b|"
    r"-exec(?:dir)?\b|\bsed\s+-i\b)")


def _read_only_shell(command: Any) -> bool:
    text = str(command or "").strip()
    if not text or _WRITE_SHELL.search(text):
        return False
    return bool(_READ_ONLY_SHELL.match(text))


def _positive_float_env(name: str, default: float = 0.0) -> float:
    """Read a positive float checkpoint setting; invalid values disable it."""
    try:
        value = float(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) and value > 0 else default


def _worker_mode(checker: Any) -> bool:
    return bool(checker()) if callable(checker) else False


def _router_managed_worker(checker: Any) -> bool:
    return (_worker_mode(checker)
            and os.environ.get("CTF_ROUTER_MANAGED_SUBMISSION") == "1")


def _submission_managed_worker(checker: Any) -> bool:
    return _router_managed_worker(checker)


def _world_state_briefing(workspace: str) -> str:
    """Render the durable blackboard as a bounded lead briefing."""
    try:
        from adapters.ctf.ctf_blackboard import render_briefing
        data = json.loads((Path(workspace) / "blackboard.json").read_text(encoding="utf-8"))
        return render_briefing(data)
    except Exception:
        return ""


def _ctf_domain_capabilities():
    """Bind the CTF hooks the kernel asks for while preparing a request.

    Without this binding the kernel falls back to empty capabilities, so the
    notes, ledger weights, blackboard briefing, and flag retention would all
    silently stop reaching the model.
    """
    return ctf_capabilities(
        ledger_weights=lambda workspace: ledger_weights(
            workspace, extract_values=iter_flag_candidates),
        note_summary=read_note_summary,
        world_state=_world_state_briefing,
    )


def harvest_flag_candidate(task: Any, answers: dict,
                           outputs: Any) -> tuple[str, str] | None:
    """Return the first concrete flag in tool output for an unanswered flag question."""
    questions = [item for item in (task.get("questions", [])
                                   if isinstance(task, dict) else [])
                 if isinstance(item, dict) and item.get("id")
                 and str(item.get("mode") or "").lower() in FLAG_QUESTION_MODES]
    unanswered = [str(item["id"]) for item in questions
                  if str(item["id"]) not in answers]
    if not unanswered:
        return None
    seen = {str(value) for value in answers.values()}
    for output in outputs:
        for value in iter_flag_candidates(str(output or "")):
            if value not in seen:
                return unanswered[0], str(value)
    return None


def _message_texts(message: Any) -> list[str]:
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [part["text"] for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)]
    return []


def pending_flag_reminder(messages: list[dict], questions: Any,
                          solved: list[str], submitted: set[str], *,
                          router_managed_worker: bool = False) -> str | None:
    """Return a mode-specific nudge for the newest unhandled flag candidate."""
    question_ids = [str(item.get("id")) for item in questions or []
                    if isinstance(item, dict) and item.get("id")]
    if question_ids and all(item in solved for item in question_ids):
        return None
    candidate = None
    for message in reversed(messages):
        for text in _message_texts(message):
            for value in iter_flag_candidates(text):
                if str(value) not in submitted:
                    candidate = value
                    break
            if candidate:
                break
        if candidate:
            break
    if candidate is None:
        return None
    unanswered = [item for item in question_ids if item not in solved]
    question_id = unanswered[0] if unanswered else "flag"
    observed = (f"Observed flag candidate: {candidate}. If it answers "
               f"question_id={question_id!r}, ")
    if router_managed_worker:
        return (observed + "record it with record_answer as a candidate; the Router "
                "submits candidates. Do not use bash/curl to submit, and do not "
                "treat local verification as platform acceptance.")
    return (observed + "record it with record_answer for local verification; "
            "continue until the local verifier confirms it.")


class CTFRunAdapter(TaskAdapter):
    """驱动整个 CTF run，中间轮提交 running、终轮提交最终状态。"""

    def __init__(self, ctx: CTFToolContext, *, seed: Any, state: Any,
                 messages: list[dict], started: float, limit: int,
                 base_turn: int, base_model_calls: int,
                 run_timeout_seconds: float | None, deadline_epoch: float | None,
                 on_close: Any = None):
        self.ctx = ctx
        self.services = ctx.services
        self.task = ctx.task
        self.work_dir = ctx.work_dir
        self.blackboard = ctx.blackboard
        board_data = (ctx.blackboard.as_dict()
                      if hasattr(ctx.blackboard, "as_dict") else ctx.blackboard)
        self.bb = board_data
        self.seed = seed
        self.state = state
        self.messages = messages
        self.started = started
        self.limit = limit
        self.base_turn = base_turn
        self.base_model_calls = base_model_calls
        self.cancel_event = ctx.cancel_event
        self.browser_state = ctx.browser_state if ctx.browser_state is not None else {}
        self.deadline = ctx.deadline
        self.lease = ctx.lease
        self.limits = ctx.limits
        managed_worker = _router_managed_worker(ctx.services.worker_mode)
        self.tool_specs = dict(ctx.tool_specs)
        self.registry = dict(ctx.registry)
        if managed_worker:
            self.tool_specs.pop("fleet_status", None)
            self.registry.pop("fleet_status", None)
            self.read_only_tools = tuple(
                name for name in ctx.read_only_tools if name != "fleet_status")
        else:
            self.read_only_tools = ctx.read_only_tools
        self.run_timeout_seconds = run_timeout_seconds
        self.deadline_epoch = deadline_epoch
        self._on_close = on_close
        self._mailbox = self._mailbox_config()
        self._update_interval = _positive_float_env(
            "CTF_MAILBOX_UPDATE_SECONDS", 45.0)
        self._last_update_at = 0.0
        self._checkpoint_seconds = _positive_float_env(
            "CHAMPION_STAGNATION_CHECKPOINT_SECONDS")
        self._checkpoint_interval = _positive_float_env(
            "CHAMPION_STAGNATION_INTERVAL_SECONDS")
        self._next_checkpoint = (self._checkpoint_seconds
                                 if self._checkpoint_seconds > 0 else None)
        self._checkpoint_count = 0
        self._conn_fail_streak = 0
        self._liveness_warned = False
        self._stagnant_streak = 0
        self._no_action_streak = 0
        self._last_distill_turn = 0
        self._claims_added_this_turn = False
        self._distill_interval = max(1, int(os.environ.get("CTF_DISTILL_INTERVAL", "5")))

        self.answers: dict = {}
        self.solved: list = []
        self.commands_tried: list = []
        self._checkpoint_signature = self._progress_signature()
        self.tool_calls_made = 0
        self.model_calls = 0
        self.turns_used = 0
        self.request_attempts = 0
        self.input_tokens = 0
        self.output_tokens = 0
        # A zero turn limit means the router disabled the cap.
        self.max_request_attempts = (None if limit <= 0
                                     else limit * self.limits.llm_retries)
        self.max_model_tokens = self.limits.model_token_limit
        self.context_tokens = self.limits.context_window_limit
        self.overflow_recovery = OverflowRecovery()
        self.input_usage_complete = True
        self.output_usage_complete = True
        self.stop_reason = "max_turns"
        self.consecutive_errors = 0
        self.parse_failures = 0
        self.techniques = seed.get("techniques") or []
        self.current_tech = None
        self.current_assigned = None
        self.turn_artifacts: dict = {}
        self.active_turn = {"number": 0}
        self.active_run_id = {"value": ""}
        self._submitted_values: set[str] = set()
        # record_answer is adjudicated at dispatch time and applied to the run
        # state when its ToolResult arrives; keyed FIFO by question id because
        # the wire call does not carry the ToolCall id.
        self._recorded: dict[str, list] = {}

        self._turn_index = base_turn
        self._calls_before = 0
        self._skip_decision: TurnDecision | None = None
        # E2 续跑提示：driver 传入的结构化计划与 journal.checkpoint 的归一化视图；
        # 无快照时为 None / 空 dict。提示只补本地基线缺口，权威结论仍以账本为准。
        self.resume_plan: Any = None
        self.resume_hints: dict[str, Any] = {}
        self._budget_reseeded = False
        self._assemble()

    # ── 装配 ────────────────────────────────────────────────────────────
    def _assemble(self) -> None:
        services = self.services
        # 装配期 resume_plan 尚未由 driver 传入（见 build_runtime），此处调用为
        # 无计划时的旧路径空操作；真实回补在 build_runtime 拿到计划后重做预算装配。
        self._seed_state_from_resume_plan()
        try:
            self.checkpointed_budget = CheckpointedRequestBudget(
                self.state, self.work_dir / "runtime_state.json",
                self.max_request_attempts, self.max_model_tokens)
        except Exception as exc:
            raise services.journal_error(
                "budget_state_unknown", f"refusing CTF resume: {exc}") from exc
        self.request_budget = self.checkpointed_budget.request_budget
        self.max_request_attempts = self.checkpointed_budget.max_attempts
        self.max_model_tokens = self.checkpointed_budget.max_tokens

        try:
            self.journal_metadata = services.session_metadata(self.task)
        except ValueError as exc:
            raise services.journal_error(
                "runtime_journal_invalid",
                f"refusing CTF runtime identity: {exc}") from exc
        prior_work = bool(
            self.state.turn or self.state.model_calls or self.state.request_attempts
            or self.state.accounted_model_tokens or self.state.reserved_model_tokens)
        self.journal = services.journal_cls.open(
            self.work_dir / "runtime.sqlite3", self.state,
            self.work_dir / "runtime_state.json", self.journal_metadata,
            self.messages, prior_work=prior_work, run_lease=self.lease)
        self.messages = self.journal.messages
        self._adopt_resume_hints()

        try:
            task_request = self.journal.bind_task_request(
                self.journal_metadata, self.run_timeout_seconds)
        except services.journal_error:
            self.journal.close()
            raise
        self.session_id = self.journal.session_id
        self.task_id = task_request.request_id
        self.request_id = task_request.request_id
        self._task_budget = {
            "max_request_attempts": self.max_request_attempts,
            "max_model_tokens": self.max_model_tokens,
        }

        if services.compact_messages is not None:
            self.messages, restored_summary = services.compact_messages(self.messages)
            if restored_summary:
                self.state.note_observation("restored CTF history compacted")
        self.journaled_message_count = len(self.messages)
        self._restore_invocations()
        if (not _submission_managed_worker(services.worker_mode)
                and ctf_task_fully_solved(self.task, self.solved)):
            self.stop_reason = "done"
        reminder = pending_flag_reminder(
            self.messages, self.task.get("questions", []),
            self.solved, self._submitted_values,
            router_managed_worker=_router_managed_worker(services.worker_mode))
        if reminder:
            self.messages.append({"role": "user", "content": reminder})
        self._build_model_and_executor()

    def _adopt_resume_hints(self) -> None:
        """把 checkpoint 提示并入适配器基线：轮次回补、已用令牌回补；结论仍以账本为准。

        职责：消费 ``journal.resume_hints()`` 归一化后的 turn/position/预算提示，消除
        journal.checkpoint 的死字段。输入无；无返回。前置：journal 已 open、
        request_budget 已装配。易误解点：提示只在本地基线落后于快照时补缺口，不覆盖
        权威账本；attempts 计数没有公开写入入口，仅作为提示保留在 resume_hints 供观测，
        不伪造预留额度；position 只作校验提示，消息装载口径以 journal.messages 为准。
        """
        hints = self.journal.resume_hints()
        self.resume_hints = hints
        hint_turn = hints.get("turn")
        if isinstance(hint_turn, int) and hint_turn > self._turn_index:
            self._turn_index = hint_turn
        hint_budget = hints.get("budget") or {}
        hint_tokens = hint_budget.get("tokens_used")
        if (isinstance(hint_tokens, int) and hint_tokens >= 0
                and hint_tokens > 0
                and self.request_budget.tokens_used == 0):
            self.request_budget.charge_nested_tokens(hint_tokens)

    @staticmethod
    def _effective_limit(configured: Any, saved: Any) -> Any:
        """有效上限：配置与快照保存上限都非 None 取小；任一 None 用另一个；都 None 不限。"""
        if configured is None:
            return saved
        if saved is None:
            return configured
        return min(configured, saved)

    def _seed_state_from_resume_plan(self) -> None:
        """把续跑计划里的预算已用计数种入运行状态，供准入预算构造器取作初始值。

        职责：``resume_plan["budget"]`` 是 checkpoint 折算好的
        :class:`RequestAttemptBudget`；恢复时若本地 state 计数落后于快照计划（状态
        文件滞后/记账错位），按只增不减取大值回补，再按有效上限夹取。输入无；
        无返回。前置：``state`` 非 None；无计划、无 state 或计划无 budget 时完全走
        旧路径，不写任何字段。
        易误解点：① 计数只增不减，不覆盖账本已记的更大值；② 有效上限取配置上限
        与快照保存上限的较小值，任一 None 用另一个，都 None 不限；③ reserved 随
        崩溃消失，种入后清零，由预算构造器把已用令牌并入 initial；④ 不新增写通道，
        只改领域侧 state 字段。
        """
        plan = self.resume_plan
        state = self.state
        if plan is None or state is None:
            return
        plan_budget = plan.get("budget")
        if plan_budget is None:
            return
        plan_attempts = getattr(plan_budget, "attempts_used", 0)
        plan_tokens = getattr(plan_budget, "tokens_used", 0)
        if not isinstance(plan_attempts, int) or plan_attempts < 0:
            plan_attempts = 0
        if not isinstance(plan_tokens, int) or plan_tokens < 0:
            plan_tokens = 0

        effective_attempt_limit = self._effective_limit(
            self.max_request_attempts, state.budget_max_request_attempts)
        effective_token_limit = self._effective_limit(
            self.max_model_tokens, state.budget_max_model_tokens)

        seeded_attempts = max(state.request_attempts, plan_attempts)
        state_tokens = (state.accounted_model_tokens
                        + state.reserved_model_tokens)
        seeded_tokens = max(state_tokens, plan_tokens)
        if effective_attempt_limit is not None:
            seeded_attempts = min(seeded_attempts, effective_attempt_limit)
        if effective_token_limit is not None:
            seeded_tokens = min(seeded_tokens, effective_token_limit)
        state.request_attempts = seeded_attempts
        state.accounted_model_tokens = seeded_tokens
        state.reserved_model_tokens = 0

    def _rebuild_checkpointed_budget(self) -> None:
        """种子回补后按更新后的 state 重建准入预算；装配期只在有续跑计划时调用一次。"""
        self.checkpointed_budget = CheckpointedRequestBudget(
            self.state, self.work_dir / "runtime_state.json",
            self.max_request_attempts, self.max_model_tokens)
        self.request_budget = self.checkpointed_budget.request_budget
        self.max_request_attempts = self.checkpointed_budget.max_attempts
        self.max_model_tokens = self.checkpointed_budget.max_tokens

    def _restore_invocations(self) -> None:
        services = self.services
        applied = self.journal.applied_tool_invocations()
        services.restore_submissions(self.task, applied)
        platform_worker = _submission_managed_worker(services.worker_mode)
        for invocation in applied:
            result = invocation.get("result") or {}
            output = str(result.get("output") or "")
            name = invocation.get("name")
            arguments = invocation.get("arguments") or {}
            if name == "submit_flag":
                self._submitted_values.add(str(services.submission_text(arguments)))
            if name == "submit_flag" and output.startswith("✅ CORRECT"):
                question_id = self._question_id(arguments)
                self.answers[question_id] = services.submission_text(arguments)
                if not platform_worker and question_id not in self.solved:
                    self.solved.append(question_id)
            elif name == "record_answer" and (
                    output.startswith("Recorded answer for ")
                    or output.startswith("Recorded candidate for ")
                    or output.startswith("✅ CORRECT (local verifier)")):
                question_id = self._question_id(arguments)
                answer = adjudicate_answer(
                    self.task, question_id, services.submission_text(arguments))[0]
                self.answers[question_id] = answer
                if (not platform_worker
                        and output.startswith("✅ CORRECT (local verifier)")
                        and question_id not in self.solved):
                    self.solved.append(question_id)

    def _question_id(self, arguments: Any) -> str:
        question_id = str(arguments.get("question_id") or "")
        if question_id:
            return question_id
        known = [str(q.get("id")) for q in self.task.get("questions", [])
                 if q.get("id")]
        return known[0] if known else "flag"

    def _build_model_and_executor(self) -> None:
        services = self.services
        self.model = services.model_adapter_cls(
            lambda history, attempt_guard=None, cancel_event=None, deadline=None,
                   max_tokens=None: services.llm(
                list(history), cancel_event=cancel_event, attempt_guard=attempt_guard,
                deadline=deadline, max_tokens=max_tokens),
            services.parse_tool_calls,
            read_only_tools=self.read_only_tools,
            max_output_tokens=self.limits.llm_max_tokens,
            reasoning=services.last_reasoning,
            begin_usage=services.begin_model_usage,
            usage_snapshot=services.usage_snapshot,
        )
        ctf_capabilities = frozenset(
            capability for spec in self.tool_specs.values()
            for capability in spec.capabilities)
        self.policy = services.policy_cls(
            ctf_capabilities, workspace=str(self.work_dir.resolve()),
            version="ctf-core-v1", deny_rules=default_deny_rules())
        self.policy = apply_saved_plan_phase(self.state, self.policy, self.task)
        # 上下文压缩由大模型写摘要；模型失败时 LlmAutoCompactor 内部退回
        # 确定性摘要，保证 run 不因压缩调用失败而丢历史。
        self.auto_compact = LlmAutoCompactor(
            self.model.complete,
            complete_with_context=getattr(
                self.model, "complete_with_context", None))
        # submit_flag / record_answer 依赖 adapter 运行状态（question 解析、
        # 已录答案队列、候选发布），由 adapter 闭包绑定；其余工具由装配层
        # 经 ctx.registry 注册。
        self.registry["submit_flag"] = ToolBinding(
            spec=self.tool_specs.get("submit_flag"),
            run=self._run_submit_flag)
        self.registry["record_answer"] = ToolBinding(
            spec=self.tool_specs.get("record_answer"),
            run=self._run_record_answer)
        self.executor = CTFToolExecutor(
            self.registry, classify=self._classify, context=self.ctx)

    def _run_submit_flag(self, _ctx: Any, call: dict, *,
                         cancel_event: Any = None,
                         deadline: float | None = None) -> str:
        question_id = self._question_id(call)
        return self.services.submit_flag(
            self.services.submission_text(call), question_id,
            cancel_event=cancel_event, deadline=deadline or self.deadline)

    def _run_record_answer(self, _ctx: Any, call: dict, *,
                           cancel_event: Any = None,
                           deadline: float | None = None) -> str:
        services = self.services
        question_id = self._question_id(call)
        known = [str(q.get("id")) for q in self.task.get("questions", [])
                 if q.get("id")]
        if known and question_id not in known:
            return f"Error: question_id {question_id!r} is not in {known}."
        answer = services.submission_text(call)
        verifier = local_answer_verifier(self.task, self.work_dir)
        answer, decision, shape_error = adjudicate_answer(
            self.task, question_id, answer, verifier=verifier)
        if shape_error:
            return shape_error
        router_managed = _router_managed_worker(services.worker_mode)
        accepted = (not router_managed and decision is not None
                    and decision.status == "accepted")
        pending = self.__dict__.setdefault("_recorded", {})
        pending.setdefault(question_id, []).append((answer, accepted))
        publish = services.publish_candidate
        if callable(publish):
            publish(question_id, answer,
                    evidence=f"record_answer for {question_id}",
                    allow_text=True)
        return record_answer_text(
            question_id, decision,
            worker_mode=_worker_mode(services.worker_mode),
            router_managed=router_managed)

    def _classify(self, call: ToolCall, raw: str) -> ToolResult:
        binding = (self.registry.get(call.name)
                   if getattr(self, "registry", None) else None)
        classify = getattr(binding, "classify", None) if binding is not None else None
        if classify is not None:
            return classify(call, raw, self)
        return self.classify_with_binding(call, raw)

    def classify_with_binding(self, call: ToolCall, raw: str, *,
                             extra_preflight: bool = False,
                             extra_markers: tuple[str, ...] = ()) -> ToolResult:
        services = self.services
        text = services.redact(raw)
        effect = getattr(getattr(self.tool_specs.get(call.name), "effect", None),
                         "value", "unknown")
        preflight = any(marker in text.lower() for marker in (
            "question_id", "expects one of", "placeholder flag", "attempts remaining",
            "submission not started", "path resolves outside the workspace",
            "path could not be resolved safely",
            # The harness refuses to post submissions: nothing was sent, so
            # there is no side effect to reconcile.
            "does not model platform submission",
            # run_bash marks validation and process-creation failures this way:
            # the command never ran, so the failure has no side effect.
            "[not started]",
            # MCP reports these after the remote tool rejected the request, so the
            # side effect is known and the run can continue with the error text.
            "mcp tool failed", "error calling tool", "instance_not_found",
            "challenge_not_found", "tool_not_found"))
        if extra_markers:
            preflight = preflight or any(
                marker in text.lower() for marker in extra_markers)
        navigation_failed = (
            call.name == "browser"
            and str(call.arguments.get("action") or "navigate") in {"navigate", "text"}
            and text.startswith("Browser error:"))
        # send_message validates and commits in one store call; a returned
        # Error means no message row was written.
        mailbox_rejected = (call.name == "send_message"
                            and text.startswith("Error:"))
        read_only_timeout = False
        if ("[TIMEOUT" in text and call.name in {"bash", "bash_batch"}):
            if call.name == "bash":
                read_only_timeout = _read_only_shell(
                    call.arguments.get("command"))
            else:
                commands = call.arguments.get("commands")
                if isinstance(commands, str):
                    try:
                        commands = json.loads(commands)
                    except ValueError:
                        commands = [commands]
                read_only_timeout = bool(commands) and all(
                    _read_only_shell(item.get("command") if isinstance(item, dict)
                                     else item)
                    for item in commands)
        preflight = (preflight or navigation_failed or mailbox_rejected
                     or read_only_timeout or bool(extra_preflight))
        submission_error = False
        known_rate_limit = False
        if call.name == "submit_flag" and "—" in text:
            try:
                payload = json.loads(text.split("—", 1)[1].strip())
                submission_error = isinstance(payload, dict) and bool(payload.get("error"))
                status = payload.get("status_code", payload.get("status")) \
                    if isinstance(payload, dict) else None
                error = payload.get("error", "") if isinstance(payload, dict) else ""
                known_rate_limit = (status == 429 or str(status) == "429" or bool(
                    re.search(r"(?:HTTP Error 429\b|\b429\s+Too Many Requests\b)",
                              str(error), re.IGNORECASE)))
            except (TypeError, ValueError):
                pass
        failed = (text.startswith("Error:") or "[TIMEOUT" in text
                  or "[CANCELLED]" in text
                  or text.startswith("Browser error:") or submission_error)
        not_started = (call.name != "submit_flag"
                       and text.lstrip().startswith("Error: [not started]"))
        unknown = (failed and not preflight and not known_rate_limit
                   and effect in {"write", "irreversible", "unknown"})
        exit_code = shell_exit_code(text) if call.name == "bash" else None
        artifact = None
        if services.spill_output is not None:
            text, artifact_path = services.spill_output(
                text, self.work_dir / "artifacts", call.name,
                self.active_turn["number"] * 100 + call.ordinal)
            if artifact_path:
                artifact = str(artifact_path)
        if artifact:
            self.turn_artifacts[call.id] = artifact
        return ToolResult(call.id, call.name, text,
                          "not_started" if not_started else "failed" if failed else "completed",
                          text[:1000] if failed else "", unknown, artifact or "",
                          exit_code)

    # ── TaskAdapter 契约 ───────────────────────────────────────────────
    def task_budget(self) -> dict:
        return dict(self._task_budget)

    def task_deadline(self):
        return self.deadline_epoch

    def build_runtime(self, *, cancel_event=None, resume_plan=None) -> Any:
        # E2：driver 传入的结构化续跑计划；None 表示首次运行或无快照。计划与
        # journal.checkpoint 同源，留存供本轮装配读取 turn/position/预算提示。
        self.resume_plan = resume_plan
        # 拿到续跑计划后把快照预算计数真回补进 state，再重建准入预算；装配期
        # resume_plan 为 None，首次带计划的 build_runtime 才重做一次。
        if resume_plan is not None:
            self._seed_state_from_resume_plan()
            if not self._budget_reseeded:
                self._rebuild_checkpointed_budget()
                self._budget_reseeded = True
        services = self.services
        turn = self._turn_index
        if (not _submission_managed_worker(services.worker_mode)
                and ctf_task_fully_solved(self.task, self.solved)):
            return self._stop_turn("done")
        if self.deadline is not None and time.monotonic() >= self.deadline:
            return self._stop_turn("deadline_exceeded")
        if self.cancel_event.is_set():
            reason = ("deadline_exceeded" if self.deadline is not None
                      and time.monotonic() >= self.deadline else "cancelled")
            return self._stop_turn(reason)
        if (self.limit > 0
                and self.base_model_calls + self.model_calls >= self.limit):
            return self._stop_turn("max_turns")
        if self.request_budget.exhausted:
            reason = ("model_token_budget_exceeded"
                      if self.request_budget.exhausted_reason == "model_tokens"
                      else "request_budget_exceeded")
            return self._stop_turn(reason)

        self.turns_used += 1
        self._inject_directives()
        self.active_turn["number"] = turn + 1
        self.state.turn = turn + 1
        self.state.model_calls = self.base_model_calls + self.model_calls
        if self.techniques:
            selected, self.current_assigned = services.pick_technique(
                self.bb.setdefault("trials", {}), self.techniques, turn)
            self.current_tech = selected["pattern"] if selected else None
            hint = technique_hint(self.current_tech)
            if hint:
                self.messages.append({"role": "user", "content": hint})

        replan_due = (self.state is not None
                      and services.should_replan(self.state, turn))
        if (replan_due and self.state is not None and turn > 0 and
                services.has_planner_message(self.messages, self.session_id, turn - 1)):
            replan_due = False
            if self.state.last_replan_turn < turn - 1:
                self.state.last_replan_turn = turn - 1
                self.state.replan_count += 1
                self.state.note_observation("replan resumed from the durable CTF conversation")
                if not self.checkpointed_budget.checkpoint():
                    return self._stop_turn("runtime_error")
        if (replan_due and not self.solved
                and (self.limit <= 0
                     or self.base_model_calls + self.model_calls < self.limit)):
            return self._planner_side_path(turn)

        if self._inject_stagnation_checkpoint():
            return self._stop_turn("stagnation_exit")
        self._calls_before = self.model_calls
        start_messages = self.messages[self.journaled_message_count:]
        return services.runtime_cls(
            self.model, self.executor, self.messages, max_turns=1,
            request_budget=self.request_budget, max_parallel_tools=4,
            policy=self.policy, context_window_tokens=self.context_tokens,
            workspace=str(self.work_dir.resolve()), cancel_event=self.cancel_event,
            deadline=self.deadline, session_id=self.session_id,
            interrupt_checker=self._mailbox_interrupt_checker,
            journal=self.journal.store, start_messages=start_messages,
            tool_specs=self.tool_specs,
            task_id=self.task_id, overflow_recovery=self.overflow_recovery,
            capabilities=_ctf_domain_capabilities(),
            auto_compact=self.auto_compact,
            fallback_model=services.fallback_model,
            fallback_threshold=services.fallback_threshold,
            micro_compact_window_ratio=MICRO_COMPACT_WINDOW_RATIO,
            compact_keep_recent_tokens=COMPACT_KEEP_RECENT_TOKENS,
            micro_compact_tool_allowlist=MICRO_COMPACT_TOOL_ALLOWLIST)

    def _stop_decision(self, reason: str) -> TurnDecision:
        self.stop_reason = reason
        return TurnDecision(True, self.services.task_status(reason), reason=reason)

    def _progress_signature(self) -> tuple:
        """Evidence that can change between checkpoints; commands alone do not count."""
        return progress_signature(self.bb, self.answers, self.solved,
                                  self.work_dir / "notes.md")

    @staticmethod
    def _mailbox_config() -> tuple[str, str] | None:
        path = os.environ.get("CTF_MAILBOX_DB", "").strip()
        ident = os.environ.get("CTF_MAILBOX_ID", "").strip()
        return (path, ident) if path and ident else None

    def _mailbox_interrupt_checker(self) -> bool:
        """G0-3：在工具结果边界只读轮询信箱，发现打断类待投递消息即请求取消。"""
        mailbox = self._mailbox
        if not mailbox:
            return False
        path, ident = mailbox
        try:
            store = MailboxStore(path)
            try:
                page = store.poll(ident, limit=1000, unconsumed=True)
            finally:
                store.close()
        except MailboxError as exc:
            self.services.log(f"[!] router mailbox unavailable: {exc}")
            return False
        return any(message_is_interrupt(message)
                   for message in page.get("messages", ()))

    def _inject_directives(self) -> None:
        """Consume router directives and peer messages at a work-unit boundary.

        The router posts a directive only for model decisions that keep the
        worker running; peer workers post notes and questions with
        ``send_message``.  Each batch is taken before the next model request so
        it reaches the same run, and it stays in the durable conversation
        rather than only in the process log.
        """
        if self._mailbox is None:
            from oi_core.directives import LocalFileDirectiveSource
            for text in LocalFileDirectiveSource(
                    self.work_dir / "directives.txt").read():
                self.messages.append({"role": "user", "content": text})
            return
        path, ident = self._mailbox
        try:
            store = MailboxStore(path)
            try:
                page = store.take(ident, limit=4)
            finally:
                store.close()
        except MailboxError as exc:
            self.services.log(f"[!] router mailbox unavailable: {exc}")
            return
        for message in page["messages"]:
            text, label = self._message_text(message)
            if not text:
                continue
            self.messages.append({"role": "user", "content": text})
            if self.state is not None:
                payload = message.get("payload") or {}
                detail = (str(payload.get("action") or "note")
                          if message.get("sender") == "router"
                          else str(message.get("sender") or ""))
                self.state.note_observation(
                    f"{label} {message.get('seq')}: {detail}")

    def _append_local_event(self, payload: dict) -> None:
        """Local runs keep the progress stream on disk for post-run inspection."""
        path = self.work_dir / "runtime_events.jsonl"
        try:
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError as exc:
            self.services.log(f"[!] local event stream write failed: {exc}")

    def _command_monitor(self) -> CTFCommandMonitor:
        monitor = getattr(self, "_command_monitor_state", None)
        if monitor is None:
            monitor = CTFCommandMonitor()
            self._command_monitor_state = monitor
        return monitor

    def _command_semantic_progress(self, previous_bb: dict,
                                   previous_answers: dict, signal_score: Any,
                                   model_claim_added: bool) -> tuple[bool, str]:
        if self.answers != previous_answers:
            return True, "answer"
        if model_claim_added:
            return True, "claim"
        for key, kind in (("claims", "claim"),
                          ("findings", "blackboard_findings"),
                          ("credentials", "blackboard_credentials"),
                          ("hints", "blackboard_hints")):
            before = previous_bb.get(key, [])
            after = self.bb.get(key, [])
            if isinstance(before, list) and isinstance(after, list):
                if any(item not in before for item in after):
                    return True, kind
        if signal_score > 0:
            return True, "signal"
        return False, "none"

    def _apply_command_state(self, command_state: dict[str, Any]) -> None:
        action = str(command_state.get("action") or "")
        if action not in {"review", "handoff"}:
            return
        sequence = int(command_state.get("command_sequence") or 0)
        emitted = getattr(self, "_command_actions_emitted", None)
        if emitted is None:
            emitted = set()
            self._command_actions_emitted = emitted
        action_key = (sequence, action)
        if action_key in emitted:
            return
        emitted.add(action_key)
        if len(emitted) > 64:
            emitted.clear()
            emitted.add(action_key)

        if action == "review":
            messages = getattr(self, "messages", None)
            if isinstance(messages, list):
                messages.append({
                    "role": "user",
                    "content": (
                        "[COMMAND STAGNATION REVIEW] 停止当前无进展的命令循环；"
                        "写出已经排除的假设，换一个入口或技巧，并说明下一步"
                        "会产生什么新证据。不要重试相同命令。"
                    ),
                })
        state = getattr(self, "state", None)
        note = getattr(state, "note_observation", None)
        if callable(note):
            note(f"command stagnation {action} at command {sequence}")

        mailbox = getattr(self, "_mailbox", None)
        if action == "handoff" and mailbox:
            path, ident = mailbox
            payload = {
                "challenge_code": str(ident)[:96],
                "worker_id": os.environ.get("CTF_WORKER_ID", "").strip()[:96],
                "worker_generation": os.environ.get("CTF_WORKER_GENERATION", "")[:64],
                "command_state": dict(command_state),
            }
            try:
                store = MailboxStore(path)
                try:
                    store.post("router", sender=ident, kind="command_state",
                               payload=payload)
                finally:
                    store.close()
            except MailboxError as exc:
                self.services.log(
                    f"[!] router command-state callback failed: {exc}")
            return

        work_dir = getattr(self, "work_dir", None)
        if not mailbox and work_dir is not None:
            task = getattr(self, "task", None)
            challenge = task.get("challenge") if isinstance(task, Mapping) else None
            challenge_id = (
                challenge.get("id") if isinstance(challenge, Mapping) else None)
            self._append_local_event({
                "event": "command_state",
                "challenge_code": (
                    str(challenge_id)[:96] if challenge_id is not None else ""),
                "command_state": dict(command_state),
            })

    def _post_update(self, text: str, status: Any,
                     tool_calls: Any = None) -> None:
        """Send a throttled, structured progress line to the router.

        A local run has no router mailbox, so the same line goes to the local
        event stream instead of being dropped.
        """
        now = time.monotonic()
        if now - self._last_update_at < self._update_interval:
            return
        kind = str(getattr(status, "value", status) or "").lower()
        names = ",".join(
            str(getattr(call, "name", "") or "") for call in (tool_calls or ())
        ).strip(",")[:80]
        summary = (f"turn={self.turns_used} tools={self.tool_calls_made} "
                   f"status={kind or 'running'}")
        if names:
            summary += f" last={names}"
        elif str(text or "").strip():
            summary += " reply"
        payload = {
            "turn": self.turns_used,
            "tool_calls": self.tool_calls_made,
            "status": kind,
            "text": summary[:280],
        }
        if self._mailbox is None:
            self._append_local_event(payload)
            self._last_update_at = now
            return
        path, ident = self._mailbox
        payload = {
            "challenge_code": ident,
            "worker_id": os.environ.get("CTF_WORKER_ID", "").strip(),
            **payload,
        }
        try:
            store = MailboxStore(path)
            try:
                store.post("router", sender=ident, kind="worker_update",
                           payload=payload)
            finally:
                store.close()
        except MailboxError as exc:
            self.services.log(f"[!] router mailbox update failed: {exc}")
            return
        self._last_update_at = now

    @classmethod
    def _message_text(cls, message: Any) -> tuple[str, str]:
        """Render a router directive or a peer message for the next request."""
        payload = message.get("payload") or {}
        sender = str(message.get("sender") or "").strip()
        kind = str(message.get("kind") or "").strip().lower()
        if sender == "router":
            action = str(payload.get("action") or "").strip()
            reason = str(payload.get("reason") or "").strip()
            return cls._directive_text(action, reason), "router directive"
        body = str(payload.get("text") or "").strip()
        if not body:
            return "", ""
        header = "AGENT QUESTION" if kind == "question" else "AGENT MESSAGE"
        text = (f"[{header} from {sender or 'peer'}] {body[:800]} "
                "Reply with send_message to the sender only when you have a "
                "concrete answer or a fact it needs; otherwise continue your "
                "challenge.")
        return text, "peer message"

    @staticmethod
    def _directive_text(action: str, reason: str) -> str:
        if action == "extend":
            return ("[ROUTER DIRECTIVE] More budget was granted for this challenge. "
                    "Keep going while evidence is still moving; change hypothesis "
                    "only when the current one is exhausted.")
        if not reason:
            return ""
        return (f"[ROUTER DIRECTIVE] {reason[:600]} Follow it unless it conflicts "
                "with platform state or recorded evidence; state the conflict "
                "before choosing a different step.")

    def _inject_stagnation_checkpoint(self) -> bool:
        """Force a deliberate step-back; return True to early-stop on dead loops."""
        if self._next_checkpoint is None:
            return False
        elapsed = max(0.0, time.monotonic() - self.started)
        if elapsed < self._next_checkpoint:
            return False
        number = int(elapsed)
        self._checkpoint_count += 1
        signature = self._progress_signature()
        stagnant = signature == self._checkpoint_signature
        self._checkpoint_signature = signature
        self._stagnant_streak = self._stagnant_streak + 1 if stagnant else 0
        if self._stagnant_streak >= 4:
            return True
        if stagnant:
            review = (
                "No new answer, finding, credential, hint, failed-path, or notes "
                "change since the previous checkpoint. STOP the current micro-loop. "
                "State the one hypothesis that is now ruled out, choose a different "
                "entry point or technique, record it in notes.md, and do not repeat "
                "a command already in the transcript. Record the new hypothesis as a "
                "CLAIM: line and the dead path as RULED_OUT:."
            )
            leads = unexplored_leads(self.bb)
            if leads:
                review += (" Unexplored leads you discovered but never acted on: "
                           + "; ".join(v[:80] for v in leads[:8])
                           + ". Pursue these, and enumerate any confirmed directory "
                             "or endpoint you have not yet listed, before abandoning them.")
            kind = "STAGNANT"
        else:
            review = (
                "New evidence exists. Name the single fact that changed, connect it "
                "to the next decision, and discard probes that no longer test the "
                "current hypothesis. Keep the next step narrow."
            )
            kind = "PROGRESS"
        self.messages.append({
            "role": "user",
            "content": (
                f"[STAGNATION CHECKPOINT {number}s: {kind}] {review}"
            ),
        })
        if self.state is not None:
            self.state.note_observation(
                f"stagnation checkpoint {self._checkpoint_count} at {number}s: "
                + ("stagnant" if stagnant else "progress"))
        interval = self._checkpoint_interval or self._checkpoint_seconds
        while self._next_checkpoint <= elapsed:
            self._next_checkpoint += interval
        return False

    def _stop_turn(self, reason: str) -> None:
        self._skip_decision = self._stop_decision(reason)
        return None

    def handle_result(self, result: Any) -> TurnDecision:
        services = self.services
        self.journaled_message_count = len(self.messages)
        self.active_run_id["value"] = result.run_id
        self.model_calls += max(0, result.turns)
        self.request_attempts += result.request_attempts
        if result.input_tokens is None:
            self.input_usage_complete = False
        elif self.input_usage_complete:
            self.input_tokens += result.input_tokens
        if result.output_tokens is None:
            self.output_usage_complete = False
        elif self.output_usage_complete:
            self.output_tokens += result.output_tokens
        response_text = self.model.last_response
        self.state.model_calls = self.base_model_calls + self.model_calls
        self.checkpointed_budget.checkpoint()
        self._post_update(response_text, result.status, result.tool_calls)
        if result.tool_results:
            try:
                if len(result.tool_calls) != len(result.tool_results):
                    raise ValueError("shared runtime returned unpaired CTF tool results")
                self._process_results(result.tool_calls, result.tool_results,
                                      response_text)
                self._maybe_distill_claims()
                self.journal.mark_results_applied(
                    result.run_id,
                    (item.call_id for item in result.tool_results))
            except Exception as exc:
                services.log(f"[!] could not persist CTF domain result handling: {exc}")
                return self._stop_decision("runtime_journal_error")
        if self.checkpointed_budget.error:
            return self._stop_decision("runtime_error")
        if self._worker_answers_complete():
            # Preserve local-mode completion; a platform Worker must wait for
            # the model to observe acceptance and return DONE itself.
            return self._stop_decision("done")
        return self._map_turn_status(result, response_text)

    def _worker_answers_complete(self) -> bool:
        worker_mode = self.services.worker_mode
        if not callable(worker_mode) or not worker_mode():
            return False
        if _submission_managed_worker(worker_mode):
            return False
        questions = [str(item.get("id")) for item in self.task.get("questions", [])
                     if isinstance(item, dict) and item.get("id")]
        return bool(questions) and all(qid in self.answers for qid in questions)

    def _map_turn_status(self, result: Any, response_text: str) -> TurnDecision:
        services = self.services
        if result.status == RunStatus.CANCELLED:
            return self._stop_decision("cancelled")
        if result.status == RunStatus.MODEL_ERROR:
            self.consecutive_errors += 1
            error_text = self.model.last_error or result.error
            services.log(f"[!] LLM error: {error_text}")
            can_retry = (result.retryable if result.retryable is not None
                         else services.retryable_llm_error(error_text))
            if self.consecutive_errors >= 3 or not can_retry:
                return self._stop_decision("llm_error")
            note = "The model gateway returned a temporary error. Continue with the next tool call."
            if not (self.messages and self.messages[-1].get("content") == note):
                self.messages.append({"role": "user", "content": note})
            self._advance()
            return TurnDecision(False, "running", reason="model_error")
        self.consecutive_errors = 0
        if result.status == RunStatus.WAITING_APPROVAL:
            return self._stop_decision("waiting_approval")
        if result.status == RunStatus.BUDGET_EXCEEDED:
            if result.error_kind == "context_window":
                return self._stop_decision("context_window_exceeded")
            token_error = (self.request_budget.exhausted_reason == "model_tokens"
                           or "token budget" in result.error.lower())
            return self._stop_decision(
                "model_token_budget_exceeded" if token_error
                else "request_budget_exceeded")
        if self.model.invalid_batch:
            calls = (services.parse_tool_calls(response_text)
                     if self.model.last_response else [])
            self.tool_calls_made += len(calls)
            rejected = self.model.invalid_batch_reason
            self.messages.append({"role": "assistant", "content": response_text[:2000]})
            self.messages.append({"role": "user",
                                  "content": f"Result:\n{rejected}\n\nNext tool call?"})
            self._advance()
            return TurnDecision(False, "running", reason="invalid_batch")
        if result.status in (RunStatus.PERSISTENCE_ERROR, RunStatus.RUNTIME_ERROR,
                             RunStatus.PROTOCOL_ERROR):
            return self._stop_decision("runtime_error")
        if result.status == RunStatus.NEEDS_RECONCILIATION:
            return self._stop_decision("needs_reconciliation")
        if result.status == RunStatus.DEADLINE_EXCEEDED:
            return self._stop_decision("deadline_exceeded")
        if result.status == RunStatus.EMPTY or not response_text.strip():
            self.messages.append({"role": "user", "content": services.format_reminder})
            self._advance()
            return TurnDecision(False, "running", reason="empty")
        if response_text.strip() == "DONE" and not result.tool_calls:
            if _router_managed_worker(services.worker_mode):
                self.messages.append({"role": "user", "content":
                    "The Router has not reported platform acceptance. Do not claim solved; "
                    "record evidence-supported candidates with record_answer and continue."})
                self._advance()
                return TurnDecision(False, "running", reason="done_pending")
            if ctf_task_fully_solved(self.task, self.solved):
                return self._stop_decision("done")
            self.messages.append({"role": "user", "content":
                "Completion requires verifier-confirmed answers to every question."})
            self._advance()
            return TurnDecision(False, "running", reason="done_pending")
        if not result.tool_calls:
            self.parse_failures += 1
            self._no_action_streak += 1
            services.log(f"[!] unparsed model reply ({self.parse_failures}): "
                     f"{response_text[:120]}")
            self.messages.append({"role": "user", "content": services.format_reminder})
            if self.parse_failures >= 4:
                self.messages.append({"role": "user",
                                      "content": services.format_reminder_hard})
            if self._no_action_streak >= 3:
                self.messages.append({"role": "user", "content":
                    "[ACTION REQUIRED] Several turns produced no tool call. Stop "
                    "narrating; issue one concrete tool call that tests an open "
                    "claim or an unexplored lead now."})
            self._advance()
            return TurnDecision(False, "running", reason="parse_failure")
        self.parse_failures = 0
        self._no_action_streak = 0
        if self.state is not None and services.compact_messages is not None:
            self.messages, summary = services.compact_messages(self.messages)
            self.journaled_message_count = len(self.messages)
            if summary:
                self.state.note_observation("context compacted")
            self.state.model_calls = self.base_model_calls + self.model_calls
            self.state.stop_reason = ""
            try:
                self.state.write(self.work_dir / "runtime_state.json")
            except OSError as exc:
                services.log(f"[!] could not checkpoint runtime state: {exc}")
        if self.model_calls <= self._calls_before:
            return self._stop_decision("runtime_error")
        self._advance()
        return TurnDecision(False, "running", reason="max_turns")

    def handle_skip(self) -> TurnDecision:
        return self._skip_decision  # type: ignore[return-value]

    def on_cancelled(self) -> None:
        self.stop_reason = "cancelled"

    def on_stale_generation(self) -> None:
        self.services.log("[!] a newer CTF task generation superseded this result")

    # ── planner 旁路 ───────────────────────────────────────────────────
    def _planner_side_path(self, turn: int) -> None:
        services = self.services
        prompt = build_planner_prompt(self.messages)
        planner_tokens = None
        if self.request_budget.max_tokens is not None:
            input_reservation = services.estimate_tokens(prompt, 0)
            remaining = self.request_budget.tokens_remaining or 0
            planner_tokens = min(PLANNER_OUTPUT_TOKENS, max(0, remaining - input_reservation))
            if planner_tokens < 1:
                planner_tokens = None
        if not (self.request_budget.max_tokens is None or planner_tokens is not None):
            return self._stop_turn("model_token_budget_exceeded")
        planner_output_limit = planner_tokens or min(
            PLANNER_OUTPUT_TOKENS, self.limits.llm_max_tokens)

        def complete_planner(history, *, attempt_guard=None, cancel_event=None,
                             deadline=None, max_tokens=None):
            return services.llm(
                list(history), attempt_guard=attempt_guard,
                cancel_event=cancel_event, deadline=deadline,
                max_tokens=(planner_output_limit if max_tokens is None else max_tokens),
                timeout=120, reasoning_effort=None)

        try:
            planner_outcome = services.run_planner(
                store=self.journal.store, parent_session_id=self.session_id,
                session_metadata=self.journal_metadata, planner_turn=turn,
                prompt=prompt, complete=complete_planner,
                max_output_tokens=planner_output_limit,
                request_budget=self.request_budget, begin_usage=services.begin_model_usage,
                usage_snapshot=services.usage_snapshot, end_usage=services.end_model_usage,
                context_window_tokens=self.context_tokens,
                cancel_event=self.cancel_event, deadline=self.deadline,
                workspace=str(self.work_dir.resolve()))
        except Exception as exc:
            services.log(f"[!] CTF planner runtime failed: {exc}")
            return self._stop_turn("runtime_journal_error")

        self.request_attempts += planner_outcome.request_attempts
        if planner_outcome.usage_complete:
            if planner_outcome.input_tokens is not None and self.input_usage_complete:
                self.input_tokens += planner_outcome.input_tokens
            else:
                self.input_usage_complete = False
            if planner_outcome.output_tokens is not None and self.output_usage_complete:
                self.output_tokens += planner_outcome.output_tokens
            else:
                self.output_usage_complete = False
        elif planner_outcome.turns:
            self.input_usage_complete = self.output_usage_complete = False
        if planner_outcome.request_attempts or planner_outcome.status == "interrupted":
            self.model_calls += max(1, planner_outcome.turns)
        self.state.model_calls = self.base_model_calls + self.model_calls
        if planner_outcome.status == "interrupted":
            self.state.note_failure(
                "planner response was interrupted; the request was not replayed")
        if not self.checkpointed_budget.checkpoint():
            return self._stop_turn("runtime_error")
        if planner_outcome.status == RunStatus.PERSISTENCE_ERROR.value:
            return self._stop_turn("runtime_journal_error")
        if self.deadline is not None and time.monotonic() >= self.deadline:
            return self._stop_turn("deadline_exceeded")
        if self.cancel_event.is_set():
            return self._stop_turn("cancelled")
        if self.checkpointed_budget.error:
            return self._stop_turn("runtime_error")
        self.state.last_replan_turn = turn
        self.state.replan_count += 1
        self.state.note_observation("replan requested")
        plan = planner_outcome.plan
        if plan:
            self.messages.append(services.planner_message(self.session_id, turn, plan))
            self.state.note_observation("replan: " + plan)
            self._advance()
            self._skip_decision = TurnDecision(False, "running", reason="planner")
            return None
        if (self.limit > 0
                and self.base_model_calls + self.model_calls >= self.limit):
            return self._stop_turn("max_turns")
        self._advance()
        self._skip_decision = TurnDecision(False, "running", reason="planner_empty")
        return None

    # ── 负证据 / 环境存活 / 语义观察（黑板语义权威化）─────────────────────
    _CONN_FAIL_RE = re.compile(
        r"\b000\b|Connection refused|Failed to connect|Could not resolve host|"
        r"Connection timed out|Network is unreachable|\[TIMEOUT", re.IGNORECASE)

    def _record_failure(self, tool: str, args: dict, output: str) -> None:
        cmd = str(args.get("command") or args)[:100]
        value = f"{tool}:{cmd}"
        fp = self.bb.setdefault("failed_paths", [])
        if not any(isinstance(e, dict) and e.get("value") == value for e in fp):
            fp.append({"value": value, "reason": output[:120],
                       "turn": self.model_calls})
            self.blackboard.save()

    _NEG_HTTP_RE = re.compile(r"\b40[34]\b|文件不存在|Not Found|Forbidden", re.IGNORECASE)

    def _harvest_negatives(self, tool: str, args: dict, output: str) -> None:
        # 成功的 bash 里也可能含 404/403；把这类负证据持久化，避免跨压缩重探。
        if not self._NEG_HTTP_RE.search(output):
            return
        cmd = str(args.get("command") or args)[:80]
        value = f"{tool}:{cmd}"
        fp = self.bb.setdefault("failed_paths", [])
        if not any(isinstance(e, dict) and e.get("value") == value for e in fp):
            fp.append({"value": value, "reason": "404/403 in output",
                       "turn": self.model_calls})
            self.blackboard.save()

    def _track_environment(self, output: str) -> None:
        env = self.bb.setdefault(ENV_KEY, {})
        if self._CONN_FAIL_RE.search(output):
            self._conn_fail_streak += 1
            if self._conn_fail_streak >= 3 and not self._liveness_warned:
                env["target_reachable"] = False
                self._liveness_warned = True
                self.messages.append({"role": "user", "content":
                    "[ENVIRONMENT] Repeated connection failures: the target may be "
                    "down or your session expired. Send one minimal liveness probe "
                    "and re-authenticate if needed before continuing enumeration."})
                self.blackboard.save()
        else:
            if self._conn_fail_streak or env.get("target_reachable") is False:
                env["target_reachable"] = True
                self._liveness_warned = False
                self.blackboard.save()
            self._conn_fail_streak = 0

    def _harvest_claims(self, model_text: str) -> None:
        if not model_text:
            return
        claims = self.bb.setdefault("claims", [])
        seen = {str(c.get("text")) for c in claims if isinstance(c, dict)}
        added = False
        for line in model_text.splitlines():
            m = re.match(r"\s*(CLAIM|RULED_OUT|CONFIRMED)\s*[:：]\s*(.+)", line)
            if not m:
                continue
            verdict = {"CLAIM": "open", "RULED_OUT": "ruled_out",
                       "CONFIRMED": "confirmed"}[m.group(1)]
            text = m.group(2).strip()[:300]
            if not text or text in seen:
                continue
            claims.append({"text": text, "verdict": verdict,
                           "turn": self.model_calls})
            seen.add(text)
            added = True
            if verdict == "ruled_out":
                fp = self.bb.setdefault("failed_paths", [])
                if not any(isinstance(e, dict) and e.get("value") == text for e in fp):
                    fp.append({"value": text, "reason": "model ruled out",
                               "turn": self.model_calls})
        if added:
            self._claims_added_this_turn = True
            self._sync_claims_notes()
            self.blackboard.save()

    def _sync_claims_notes(self) -> None:
        try:
            notes = self.work_dir / "notes.md"
            lines = ["\n## Claims (auto-synced from blackboard)"]
            for c in self.bb.get("claims", [])[-20:]:
                if isinstance(c, dict):
                    lines.append(f"- [{c.get('verdict')}] {c.get('text')}")
            with notes.open("a", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
        except OSError:
            pass

    # ── 后台观察蒸馏（Fork 模式，共享缓存，治主模型不主动记标记）─────────────
    _DISTILL_PROMPT = (
        "You are a background observation extractor. Review the transcript above and "
        "output ONLY marker lines, no prose and no tool calls:\n"
        "CLAIM: <a hypothesis still worth testing>\n"
        "RULED_OUT: <a path or hypothesis the evidence proved dead>\n"
        "CONFIRMED: <a fact the evidence verified>\n"
        "At most 6 lines. Prefer non-obvious decisions and why over re-listing files.")

    def _maybe_distill_claims(self) -> None:
        turn = self.model_calls
        if turn - self._last_distill_turn < self._distill_interval:
            return
        self._last_distill_turn = turn
        if self._claims_added_this_turn:
            return  # 互斥：主模型本轮已记标记，跳过后台提取
        model = self.model
        streak = getattr(model, "_empty_streak", 0)
        try:
            msgs = list(self.messages) + [
                {"role": "user", "content": self._DISTILL_PROMPT}]
            content, failure = model.once(msgs, 600, 60)
            if failure is None and isinstance(content, str) and content:
                self._harvest_claims(content)
        except Exception:
            pass  # 蒸馏失败绝不影响主循环
        finally:
            try:
                model._empty_streak = streak
            except Exception:
                pass

    # ── 结果处理（对应原 process_results）──────────────────────────────
    def _process_results(self, calls, results, model_text: str) -> None:
        services = self.services
        platform_worker = _submission_managed_worker(services.worker_mode)
        self._claims_added_this_turn = False
        claims_before_turn = list(self.bb.get("claims", []))
        self._harvest_claims(model_text)
        claims_after_turn = self.bb.get("claims", [])
        model_claim_added = (
            isinstance(claims_after_turn, list)
            and any(item not in claims_before_turn for item in claims_after_turn))
        for result_index, (call, tool_result) in enumerate(zip(calls, results)):
            tool = call.name
            args = dict(call.arguments)
            output = tool_result.output
            self.tool_calls_made += 1
            previous_bb = json.loads(json.dumps(self.bb))
            previous_answers = dict(self.answers)
            signal_score = 0.0
            # 截断预览会丢掉源码深处的线索；展开完整 artifact 再收割（题型无关）。
            harvest_text = output
            fm = re.search(r"\[full output:\s*([^\]]+)\]", output)
            if fm:
                try:
                    with open(fm.group(1).strip(), encoding="utf-8",
                              errors="replace") as fh:
                        harvest_text = output + "\n" + fh.read()
                except OSError:
                    pass
            if tool == "bash":
                self.commands_tried.append(str(args.get("command", ""))[:120])
                services.harvest(self.bb, harvest_text)
                mark_explored(self.bb, str(args.get("command", "")))
                self.blackboard.save()
            elif tool == "bash_batch":
                services.harvest(self.bb, harvest_text)
                mark_explored(self.bb, str(args))
                self.blackboard.save()
            elif tool == "browser":
                services.harvest(self.bb, harvest_text)
                mark_explored(self.bb, str(args))
                self.blackboard.save()
            elif tool == "submit_flag" and output.startswith("✅ CORRECT"):
                question_id = self._question_id(args)
                answer = services.submission_text(args)
                self.answers[question_id] = answer
                if not platform_worker:
                    if question_id not in self.solved:
                        self.solved.append(question_id)
                    self.bb["hints"].append({"type": "solved", "question": question_id,
                                             "flag": answer})
                    self.blackboard.save()
            elif tool == "record_answer":
                question_id = self._question_id(args)
                entries = getattr(self, "_recorded", {}).get(question_id) or []
                accepted = False
                if entries:
                    answer, accepted = entries.pop(0)
                elif (output.startswith("Recorded answer for ")
                      or output.startswith("Recorded candidate for ")
                      or output.startswith("✅ CORRECT (local verifier)")):
                    answer = services.submission_text(args)
                    accepted = output.startswith("✅ CORRECT (local verifier)")
                else:
                    answer = None
                if answer is not None:
                    self.answers[question_id] = answer
                    if (accepted and not platform_worker
                            and question_id not in self.solved):
                        self.solved.append(question_id)
                        self.bb["hints"].append({"type": "solved",
                                                 "question": question_id,
                                                 "flag": answer})
                        self.blackboard.save()

            artifact = self.turn_artifacts.pop(call.id, None)
            if artifact:
                self.state.note_observation(f"artifact: {artifact}")
            failed = (tool_result.status in {"failed", "rejected", "cancelled"}
                      or output.startswith("Error:") or "[TIMEOUT" in output
                      or "[CANCELLED]" in output or "LOOP" in output)
            if failed:
                self.state.note_failure(f"{tool}: {output}")
                self._record_failure(tool, args, output)
            else:
                self.state.note_observation(f"{tool}: {output}")
            if tool in ("bash", "bash_batch", "browser"):
                self._track_environment(output)
                self._harvest_negatives(tool, args, output)
            if tool in ("bash", "browser"):
                signal_fn = getattr(services, "signal", None)
                if callable(signal_fn):
                    signal_score = signal_fn(previous_bb, output, tool)
                if signal_score > 0:
                    # A successful process exit alone is not semantic progress.
                    self.state.mark_progress()
                    self.state.mark_step("recon", "done", output[:300])
                    self.state.mark_step("probe", "active")
            if tool == "submit_flag" and output.startswith("✅"):
                self.state.mark_step("verify", "done", output[:300])
                self.state.mark_step("submit", "done", output[:300])
            if tool_result.side_effect_unknown:
                safe_arguments = _safe_redact(services.redact, args)
                pending = {
                    "run_id": self.active_run_id["value"], "call_id": call.id,
                    "tool_name": tool, "arguments": safe_arguments,
                    "status": tool_result.status,
                    "error": services.redact(tool_result.error)[:500],
                    "output": services.redact(output)[:1000], "recorded_at": time.time()}
                if not any(item.get("run_id") == pending["run_id"]
                           and item.get("call_id") == pending["call_id"]
                           for item in self.state.pending_reconciliation):
                    self.state.pending_reconciliation.append(pending)
                self.state.stop_reason = "needs_reconciliation"
                try:
                    self.state.write(self.work_dir / "runtime_state.json")
                except OSError as exc:
                    services.log(f"[!] could not persist unknown tool outcome: {exc}")

            declared = services.trial_re.search(model_text)
            if not failed and declared and tool in ("bash", "browser"):
                pattern = declared.group(1)
                assigned = ("uct" if pattern == self.current_tech
                            and self.current_assigned == "uct" else "model")
                reward = signal_score
                services.record_trial(self.bb, pattern, assigned, reward,
                                  worked=str(args.get("command", ""))[:200])
            elif not failed and tool in ("bash", "browser") and self.techniques:
                technique, assigned = services.pick_technique(
                    self.bb.setdefault("trials", {}), self.techniques,
                    self._turn_index)
                if technique:
                    reward = signal_score
                    services.record_trial(self.bb, technique["pattern"], assigned, reward,
                                      worked=str(args.get("command", ""))[:200])
                    self.current_tech = technique["pattern"]
                    self.current_assigned = assigned
            semantic_progress, progress_kind = self._command_semantic_progress(
                previous_bb, previous_answers, signal_score,
                model_claim_added and result_index == 0)
            monitor = self._command_monitor()
            sequence = getattr(self, "_command_sequence", 0) + 1
            self._command_sequence = sequence
            command_state = monitor.observe(
                sequence=sequence, tool_name=tool, arguments=args,
                status=tool_result.status, output_text=output,
                semantic_progress=semantic_progress,
                progress_kind=progress_kind)
            self._apply_command_state(command_state)
            services.log(f"  [{self._turn_index}] {tool}: {output[:80]}")

        if _worker_mode(services.worker_mode):
            harvested = harvest_flag_candidate(
                self.task, self.answers, (result.output for result in results))
            if harvested is not None:
                question_id, value = harvested
                self.answers[question_id] = value
                publish = services.publish_candidate
                if callable(publish):
                    publish(question_id, value,
                            evidence=next((str(result.output)
                                           for result in results
                                           if value in str(result.output)), value))
                self.state.note_observation(
                    f"auto-recorded flag candidate for {question_id}")
                services.log(f"[+] auto-recorded flag candidate for {question_id}")

    # ── 收尾 ───────────────────────────────────────────────────────────
    def ctf_result(self) -> dict:
        services = self.services
        platform_worker = _submission_managed_worker(services.worker_mode)
        resolved_solved = [] if platform_worker else self.solved
        questions = self.task.get("questions", [])
        fully = (not platform_worker
                 and ctf_task_fully_solved(self.task, resolved_solved))
        if resolved_solved:
            if fully:
                self.stop_reason = "done"
            self.bb["hints"].append({"type": "run_solved", "answers": self.answers})
        else:
            self.bb["failed_paths"].append({
                "challenge": self.task.get("challenge", {}).get("name", "?"),
                "approaches": "; ".join(self.commands_tried[:10])[:300]})
        self.blackboard.save()
        try:
            self.journal.record_task_stop(self.stop_reason)
        except services.journal_error as exc:
            services.log(f"[!] could not record CTF task stop: {exc}")
            self.stop_reason = exc.stop_reason
        self.state.stop_reason = self.stop_reason
        self.state.turn = self.base_turn + self.turns_used
        self.state.model_calls = self.base_model_calls + self.model_calls
        self.checkpointed_budget.sync_state()
        try:
            self.state.write(self.work_dir / "runtime_state.json")
        except OSError as exc:
            services.log(f"[!] could not persist runtime state: {exc}")
        task_id = str(getattr(self, "request_id", "") or "").strip() or "ctf-task"
        if any(character.isspace() for character in task_id) or len(task_id) > 256:
            task_id = "ctf-task"
        domain_outcome = ctf_task_outcome(
            self.task, resolved_solved, task_id=task_id,
            pending_reconciliation=self.state.pending_reconciliation)
        result = {
            "answers": self.answers, "solved": resolved_solved,
            "tool_calls_made": self.tool_calls_made,
            "stop_reason": self.stop_reason, "fully_solved": fully,
            "domain_outcome": domain_outcome.to_dict(),
            "schema_version": 3, "runtime": "core", "turns": self.turns_used,
            "model_calls": self.model_calls, "request_attempts": self.request_attempts,
            "max_request_attempts": self.max_request_attempts,
            "max_model_tokens": self.request_budget.max_tokens,
            "accounted_model_tokens": (self.request_budget.tokens_used
                                      if self.request_budget.max_tokens is not None else None),
            "input_tokens": self.input_tokens if self.input_usage_complete else None,
            "output_tokens": self.output_tokens if self.output_usage_complete else None,
            "usage_complete": self.input_usage_complete and self.output_usage_complete,
            "run_timeout_seconds": self.run_timeout_seconds,
            "pending_reconciliation": [dict(item)
                                       for item in self.state.pending_reconciliation],
            "elapsed_seconds": round(time.monotonic() - self.started, 3)}
        self.journal.close()
        if self._on_close is not None:
            self._on_close()
        self._release_resources()
        return result

    def _release_resources(self) -> None:
        """关闭浏览器并终止 OOB 后台进程；取消或正常收尾都不留残留进程。"""
        try:
            _ctf_browser.close_browser_state(self.browser_state)
        finally:
            oob = getattr(self.ctx, "oob_state", None)
            if oob is not None:
                _ctf_browser.stop_oob_state(oob)

    # ── 轮次推进 ───────────────────────────────────────────────────────
    def _advance(self) -> None:
        self._turn_index += 1


def _safe_redact(redact: Callable[[Any], Any], arguments: dict) -> dict:
    try:
        return json.loads(redact(json.dumps(
            arguments, ensure_ascii=False, allow_nan=False)))
    except (TypeError, ValueError):
        return {"recording_error": "arguments could not be serialized"}
