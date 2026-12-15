"""子代理派发：同进程独立会话。

父对话把一个范围明确的任务交给子会话：子会话在本进程内运行，拥有自己的
消息历史、自己的会话记录，以及从父剩余额度派生的预算。子会话不能再派子
会话，它消耗的 token 会回冲父账本，所以父的额度反映的是整棵树。
"""
from __future__ import annotations

from dataclasses import replace
import json
import threading
from typing import Mapping
from uuid import uuid4

from oi_core.contracts import RuntimeEvent
from oi_core.tasks.process_worker import ProcessWorkerRuntime, ProcessWorkerSpec
from oi_core.tasks.process_worker_api import from_wire, tool_specs_to_wire
from oi_core.tasks.subagent import (
    ChildRuntime,
    SubagentDispatcher,
    SubagentFuture,
    SubagentReceipt,
    SubagentRequest,
)
from oi_core.tools import ToolEffect, ToolSpec
from local_chat_process import validate_public_model_config
from local_chat_tools import ChatToolExecutor
from subagent_process_broker import ParentSubagentBroker
from subagent_tools import child_tool_specs


SUBAGENT_CAPABILITY = "agent.dispatch"
DEFAULT_SUBAGENT_TURNS = 6
MAX_SUBAGENT_TURNS = 40

SUBAGENT_TOOL_SPEC = ToolSpec(
    "subagent", ("task",),
    ("label", "max_turns", "max_model_tokens", "max_request_attempts"),
    effect=ToolEffect.WRITE, capabilities=(SUBAGENT_CAPABILITY,),
    max_output_chars=4000,
    # Every call owns its own child session, so several children may run at
    # the same time inside one batch.
    concurrent_safe=True)
SUBAGENT_START_TOOL_SPEC = ToolSpec(
    "subagent_start", ("task",),
    ("label", "max_turns", "max_model_tokens", "max_request_attempts"),
    effect=ToolEffect.WRITE, capabilities=(SUBAGENT_CAPABILITY,),
    max_output_chars=1000, concurrent_safe=True)
SUBAGENT_RESULT_TOOL_SPEC = ToolSpec(
    "subagent_result", ("child_id",), read_only=True, parallel_safe=True,
    effect=ToolEffect.READ, capabilities=(SUBAGENT_CAPABILITY,),
    max_output_chars=4000)
SUBAGENT_CANCEL_TOOL_SPEC = ToolSpec(
    "subagent_cancel", ("child_id",), effect=ToolEffect.WRITE,
    capabilities=(SUBAGENT_CAPABILITY,), max_output_chars=1000)

SUBAGENT_HELP = (
    'subagent          {"tool":"subagent","task":"..."} starts a child and waits '
    'for its receipt. For background work, use subagent_start with the same task and '
    'budget fields; it returns child_id immediately so you can continue. Poll '
    'subagent_result with that child_id to read the receipt, or use subagent_cancel '
    'to stop it. Poll every started child to a terminal receipt, or cancel it, '
    'before your final answer. Handles expire at run end; unfinished children are cancelled then.')

SUBAGENT_INSTRUCTION = """

You are a sub-agent. You run in an isolated worker with your own conversation and
your own budget, and you cannot spawn another sub-agent. Do one scoped task
and report what you found; do not ask the user anything.
"""


def subagent_tool_specs(base: dict) -> dict:
    """Extend a tool surface with the sub-agent tool."""
    specs = dict(base)
    specs.update({
        "subagent": SUBAGENT_TOOL_SPEC,
        "subagent_start": SUBAGENT_START_TOOL_SPEC,
        "subagent_result": SUBAGENT_RESULT_TOOL_SPEC,
        "subagent_cancel": SUBAGENT_CANCEL_TOOL_SPEC,
    })
    return specs


class SubagentBridge:
    """父对话与子会话之间的桥。"""

    def __init__(self, chat):
        self.chat = chat
        self._dispatcher = None
        self._budget = None
        self._futures: dict[str, SubagentFuture] = {}
        self._child_workers: dict[str, ProcessWorkerRuntime] = {}
        self._lock = threading.RLock()

    def _dispatcher_locked(self, budget):
        if self._dispatcher is not None and self._budget is budget:
            return self._dispatcher
        if self._futures:
            raise RuntimeError("previous subagent run was not finalized")
        self._budget = budget
        self._dispatcher = SubagentDispatcher(
            budget, build_child=self._build_child,
            parent_session_id=self.chat.session_id,
            interrupt_child=self._interrupt_child)
        return self._dispatcher

    def dispatcher(self, budget):
        """Return the dispatcher bound to the active parent run budget."""
        with self._lock:
            return self._dispatcher_locked(budget)

    def _start_future(self, request: SubagentRequest, *,
                      unique_label: bool = False) -> SubagentFuture:
        budget = self.chat.active_budget
        if budget is None:
            raise RuntimeError("no parent budget is available for a subagent")
        if unique_label:
            label = str(request.label or "child").strip()[:55] or "child"
            request = replace(request, label=f"{label}-{uuid4().hex[:8]}")
        # Serialize child admission with Chat.cancel so cancellation cannot
        # miss a child between the stop check and handle publication.
        with self.chat._lock:
            if self.chat._cancel_event.is_set():
                raise RuntimeError("parent run is cancelling")
            with self._lock:
                future = self._dispatcher_locked(budget).dispatch_async(request)
                self._futures[future.child_id] = future
        return future

    def refs(self) -> tuple[str, ...]:
        """Child-run references for the parent checkpoint."""
        if self._dispatcher is None:
            return ()
        return self._dispatcher.refs

    def dispatch(self, request: SubagentRequest) -> SubagentReceipt:
        future = self._start_future(request)
        try:
            return future.result()
        finally:
            with self._lock:
                self._futures.pop(future.child_id, None)

    def start(self, request: SubagentRequest) -> SubagentFuture:
        return self._start_future(request, unique_label=True)

    def future(self, child_id: str) -> SubagentFuture | None:
        with self._lock:
            return self._futures.get(str(child_id or "").strip())

    def poll(self, child_id: str) -> tuple[str, SubagentReceipt | None, str]:
        future = self.future(child_id)
        if future is None:
            return "unknown", None, ""
        if not future.done():
            return "running", None, ""
        try:
            receipt = future.result(timeout=0)
        except BaseException as exc:
            return "failed", None, f"{type(exc).__name__}: {exc}"[:1000]
        return receipt.status, receipt, ""

    def cancel(self, child_id: str) -> bool:
        future = self.future(child_id)
        if future is None or future.done():
            return False
        dispatcher = self._dispatcher
        if dispatcher is None:
            return future.cancel()
        cancelled = dispatcher.cancel(future.child_id)
        if not cancelled:
            return False
        with self._lock:
            process_worker = future.child_id in self._child_workers
        if process_worker:
            dispatcher.interrupt(future.child_id)
        return True

    def cancel_all(self) -> int:
        with self._lock:
            child_ids = [future.child_id for future in self._futures.values()
                         if not future.done()]
        return sum(int(self.cancel(child_id)) for child_id in child_ids)

    def _interrupt_child(self, child_id: str) -> bool:
        with self._lock:
            worker = self._child_workers.get(child_id)
            future = self._futures.get(child_id)
        if worker is None or (future is not None and future.done()):
            return False
        return worker.interrupt()

    def finish_run(self) -> None:
        """Close this run's children before the parent budget leaves scope.

        职责：按「取消 → 有界等 → 强制中断 → 有界等 → 抛弃并隔离」收尾。
        前置：本 run 已进入收尾。易误解点：``finish_run`` 的契约是**一定返回**，
        不是**一定等到子线程退出**；被抛弃的子线程已被封住预算与日志，即使它
        日后再醒也只能自生自灭，不会把父 run 拖住或写脏父会话。
        """
        with self._lock:
            futures = list(self._futures.values())
            dispatcher = self._dispatcher
        if dispatcher is None:
            for future in futures:
                if future.done():
                    continue
                future.cancel()
                future.abandon()
            with self._lock:
                self._futures.clear()
                self._child_workers.clear()
            return
        dispatcher.close_children(futures)
        with self._lock:
            self._futures.clear()
            self._child_workers.clear()

    def _child_system_prompt(self) -> str:
        chat = self.chat
        system = ""
        if chat.messages and chat.messages[0].get("role") == "system":
            system = str(chat.messages[0].get("content") or "")
        return f"{system}{SUBAGENT_INSTRUCTION}"

    def _child_metadata(self, child_id: str) -> dict:
        chat = self.chat
        return {
            "workspace": str(chat.work.resolve()),
            "runtime": "core-v1",
            "parent_session_id": chat.session_id,
            "parent_run_id": chat.active_run_id,
            "child_id": child_id,
            "domain": chat.domain,
        }

    def _build_child(self, budget, child_id: str,
                     request: SubagentRequest) -> ChildRuntime:
        chat = self.chat
        child_session_id = f"{chat.session_id}-sub-{child_id}"
        parent_run_id = str(chat.active_run_id or "")
        if not parent_run_id:
            raise RuntimeError("Local child requires an active parent run id")
        descriptor_factory = getattr(chat.agent, "process_worker_descriptor", None)
        if not callable(descriptor_factory):
            raise RuntimeError(
                "Local child isolation requires agent.process_worker_descriptor()")
        descriptor = descriptor_factory()
        if not isinstance(descriptor, Mapping):
            raise TypeError("process_worker_descriptor() must return an object")
        model_factory = descriptor.get("factory")
        model_config = descriptor.get("config")
        if not isinstance(model_factory, str) or not isinstance(model_config, Mapping):
            raise ValueError("local process worker descriptor lacks factory or config")
        validate_public_model_config(model_config)

        child_system_prompt = self._child_system_prompt()
        messages = [{"role": "system", "content": child_system_prompt},
                    {"role": "user", "content": request.task}]
        tool_specs = child_tool_specs(chat.tool_specs)
        workspace = str(chat.work.resolve())
        if chat.store is not None:
            chat.store.create_session(
                child_session_id, self._child_metadata(child_id), messages)
        worker_ref: dict[str, ProcessWorkerRuntime] = {}
        broker = ParentSubagentBroker(
            child_id=child_id,
            session_id=child_session_id,
            workspace=workspace,
            tool_specs=tool_specs,
            executor=ChatToolExecutor(chat),
            policy=chat.policy,
            cancel_event=request.cancel_event,
            journal=lambda: getattr(worker_ref.get("worker"), "journal", None),
        )

        def relay_worker_event(payload):
            if payload.get("kind") == "child_response":
                response = from_wire(payload.get("response"))
                self._child_response(response)
                return
            event = from_wire(payload)
            if isinstance(event, RuntimeEvent):
                self._child_event(event)

        payload = {
            "session_id": child_session_id,
            "parent_run_id": parent_run_id,
            "workspace": workspace,
            "system_prompt": child_system_prompt,
            "task": request.task,
            "max_turns": request.max_turns or DEFAULT_SUBAGENT_TURNS,
            "max_request_attempts": budget.max_attempts,
            "max_model_tokens": budget.max_tokens,
            "context_window_tokens": chat.context_window_tokens,
            "compact_budget_tokens": None,
            "reasoning_effort": (str(getattr(chat.agent, "reasoning_effort", "") or "")
                                  or None),
            "model_capabilities": None,
            "tool_specs": tool_specs_to_wire(tool_specs),
            "journal_enabled": chat.store is not None,
            "policy_version": str(getattr(chat.policy, "version", "1")),
            "model_factory": model_factory,
            "model_config": dict(model_config),
            "relay_response": True,
            "auto_compact": False,
        }
        worker = ProcessWorkerRuntime(
            ProcessWorkerSpec(
                factory="local_chat_process:build_worker",
                child_id=child_id,
                parent_run_id=parent_run_id,
                generation=uuid4().hex,
                payload=payload,
            ),
            private_config={"model_private_config": descriptor.get("private_config")},
            cancel_event=request.cancel_event or chat._cancel_event,
            child_budget=budget,
            on_rpc=broker,
            on_event=relay_worker_event,
        )
        worker.journal = chat.store
        worker_ref["worker"] = worker
        with self._lock:
            self._child_workers[child_id] = worker
        return ChildRuntime(runtime=worker, session_id=child_session_id)

    def _child_event(self, event) -> None:
        kind = getattr(event, "kind", "")
        payload = getattr(event, "payload", {}) or {}
        if kind == "answer":
            self._note(f"answer: {str(payload.get('text', '')).strip()}")
        elif kind == "runtime_error":
            self._note(f"error: {payload.get('error', 'runtime error')}")
        elif kind == "budget_exceeded":
            self._note(f"budget exceeded: {payload.get('budget', '')}")

    def _child_response(self, response) -> None:
        reasoning = str(getattr(response, "reasoning", "") or "").strip()
        if reasoning:
            self._note(f"think: {reasoning}")

    def _note(self, text: str) -> None:
        try:
            self.chat._emit({"kind": "note", "text": f"[subagent] {text}"})
        except Exception:
            pass


def subagent_receipt_text(receipt: SubagentReceipt) -> str:
    """The receipt the parent model reads."""
    payload = {
        "status": receipt.status,
        "child": receipt.child_id,
        "session": receipt.session_id,
        "turns": receipt.turns,
        "summary": receipt.summary[:2000],
        "usage": dict(receipt.usage or {}),
    }
    return json.dumps(payload, ensure_ascii=False)
