"""子代理派发：同进程独立会话。

父对话把一个范围明确的任务交给子会话：子会话在本进程内运行，拥有自己的
消息历史、自己的会话记录，以及从父剩余额度派生的预算。子会话不能再派子
会话，它消耗的 token 会回冲父账本，所以父的额度反映的是整棵树。
"""
from __future__ import annotations

import json
import threading

from agent_runtime.engine import AgentRuntime, RuntimeHooks
from agent_runtime.legacy import LegacyModelAdapter
from agent_runtime.tasks import (ChildRuntime, SubagentDispatcher,
                                 SubagentReceipt, SubagentRequest)
from agent_runtime.tools import ToolEffect, ToolSpec
from local_chat_tools import ChatToolExecutor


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

SUBAGENT_HELP = (
    'subagent          {"tool":"subagent","task":"...","label":"...","max_turns":6,'
    '"max_model_tokens":50000} hands one scoped task to a child session in this '
    'process; the child has its own conversation and cannot spawn another child. '
    'Send several subagent calls in one turn to run them at the same time.')

SUBAGENT_INSTRUCTION = """

You are a sub-agent. You run in this process with your own conversation and
your own budget, and you cannot spawn another sub-agent. Do one scoped task
and report what you found; do not ask the user anything.
"""


def subagent_tool_specs(base: dict) -> dict:
    """Extend a tool surface with the sub-agent tool."""
    specs = dict(base)
    specs["subagent"] = SUBAGENT_TOOL_SPEC
    return specs


class SubagentBridge:
    """父对话与子会话之间的桥。"""

    def __init__(self, chat):
        self.chat = chat
        self._dispatcher = None
        self._budget = None
        self._lock = threading.Lock()

    def dispatcher(self, budget):
        """当前父预算下的派发器；预算换了就换一个派发器。"""
        with self._lock:
            if self._dispatcher is not None and self._budget is budget:
                return self._dispatcher
            self._budget = budget
            self._dispatcher = SubagentDispatcher(
                budget, build_child=self._build_child,
                parent_session_id=self.chat.session_id)
            return self._dispatcher

    def refs(self) -> tuple[str, ...]:
        """父检查点可以引用的子运行引用。"""
        if self._dispatcher is None:
            return ()
        return self._dispatcher.refs

    def dispatch(self, request: SubagentRequest) -> SubagentReceipt:
        budget = self.chat.active_budget
        if budget is None:
            raise RuntimeError("no parent budget is available for a subagent")
        return self.dispatcher(budget).dispatch(request)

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
        messages = [{"role": "system", "content": self._child_system_prompt()},
                    {"role": "user", "content": request.task}]
        tool_specs = {name: spec for name, spec in chat.tool_specs.items()
                      if name != "subagent"}
        hooks = RuntimeHooks(on_event=self._child_event,
                             on_response=self._child_response,
                             history_lock=chat._lock)
        runtime = AgentRuntime(
            LegacyModelAdapter(chat.runtime_model()),
            ChatToolExecutor(chat),
            list(messages),
            tool_specs=tool_specs,
            hooks=hooks,
            session_id=child_session_id,
            max_turns=request.max_turns or DEFAULT_SUBAGENT_TURNS,
            request_budget=budget,
            context_window_tokens=chat.context_window_tokens,
            journal=chat.store,
            policy=chat.policy,
            workspace=str(chat.work.resolve()),
            cancel_event=getattr(request, "cancel_event", None) or chat._cancel_event,
            task_id="",
            parent_run_id=chat.active_run_id,
        )
        if chat.store:
            chat.store.create_session(child_session_id,
                                      self._child_metadata(child_id), [])
        return ChildRuntime(runtime=runtime, session_id=child_session_id)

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
