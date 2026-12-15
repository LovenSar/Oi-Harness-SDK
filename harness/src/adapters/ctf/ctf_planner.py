"""Run CTF replanning as a durable shared-runtime model request."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import html
import re
from collections.abc import Mapping, Sequence
from typing import Any, Callable

from oi_core.budget import RequestAttemptBudget
from oi_core.contracts import RunStatus
from oi_core.engine import AgentRuntime
from oi_core.policy import CapabilityPolicy
from oi_core.storage import RuntimeStoreError, SQLiteRuntimeStore
from adapters.ctf.provider import CTFModelAdapter, CTFToolExecutor


@dataclass(frozen=True)
class CTFPlannerOutcome:
    plan: str | None
    status: str
    turns: int
    request_attempts: int
    input_tokens: int | None
    output_tokens: int | None
    usage_complete: bool
    error: str = ""
    recovered: bool = False


_DSML_PARAM_RE = re.compile(
    r'<[^>\n]*?parameter\s*(?:name\s*=\s*|=\s*)?["\']([^"\']+)["\'][^>]*>(.*?)'
    r'(?=</[^>\n]*?parameter>|<[^>\n]*?parameter\s*(?:name\s*=\s*|=\s*)?["\']|</[^>\n]*?invoke>|$)', re.S)


def planner_evidence(messages: Sequence[Mapping[str, Any]]) -> tuple[list[str], list[str]]:
    commands, results = [], []
    for message in messages:
        content = message.get("content", "")
        if not isinstance(content, str):
            continue
        if message.get("role") == "assistant":
            for match in _DSML_PARAM_RE.finditer(content):
                if html.unescape(match.group(1)).strip() != "command":
                    continue
                command = html.unescape(match.group(2)).strip()
                if command:
                    commands.append(re.sub(r"\s+", " ", command)[:240])
        elif content.startswith("Result:"):
            results.append(content[:900])
    return commands[-12:], results[-6:]


def build_planner_prompt(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    """Build the planner request without relying on champion message helpers."""
    header = []
    if messages and messages[0].get("role") == "system":
        for line in str(messages[0].get("content", "")).splitlines():
            if line.startswith("**Challenge**") or line.startswith("**Description**"):
                header.append(line[:900])
    commands, results = planner_evidence(messages)
    evidence = ["CHALLENGE:", *(header or ["(not available)"]),
                "", "ALREADY EXECUTED COMMANDS (do not repeat):",
                *(["- " + item for item in commands] or ["- (none)"]),
                "", "RECENT RESULTS:", *(results or ["(none)"])]
    return [
        {"role": "system", "content":
            "You are an offensive-security attack planner. You cannot run tools. Read the "
            "executed commands and recent results, then output at most 3 new steps. Each step "
            "must be one exact shell command, the expected observable, and the hypothesis it "
            "tests. Do not propose a command that repeats an executed command. Do not claim an "
            "endpoint was never tested unless it is absent from the executed list. Use the exact "
            "target URL from the challenge header; never write placeholders such as TARGET or "
            "BASE. If the description mentions error, exception, fallback, degraded, debug, "
            "timeout, or upstream, prioritize the failure branch and edge-case identifiers. "
            "Keep the whole answer under 1200 characters. No tool calls, plan only."},
        {"role": "user", "content": "\n".join(evidence)[:7000] +
            "\n\nProduce a NEW plan that avoids repeating the commands above."}]


def ctf_planner_session_id(parent_session_id: str, planner_turn: int) -> str:
    if not isinstance(parent_session_id, str) or not parent_session_id.strip():
        raise ValueError("parent CTF session ID is required")
    if type(planner_turn) is not int or planner_turn < 0:
        raise ValueError("planner turn must be a non-negative integer")
    identity = f"{parent_session_id}\0planner\0{planner_turn}".encode("utf-8")
    return "ctf-planner-" + hashlib.sha256(identity).hexdigest()


def ctf_planner_metadata(session_metadata: Mapping[str, Any], parent_session_id: str,
                         planner_turn: int) -> dict[str, Any]:
    if not isinstance(session_metadata, Mapping):
        raise ValueError("CTF session metadata must be an object")
    if (session_metadata.get("domain") != "ctf" or
            session_metadata.get("runtime") != "core-v1"):
        raise ValueError("planner requires a CTF core session")
    metadata = dict(session_metadata)
    metadata.update({
        "runtime_role": "planner-v1",
        "parent_session_id": parent_session_id,
        "planner_turn": planner_turn,
    })
    return metadata


def ctf_planner_message(parent_session_id: str, planner_turn: int,
                        plan: str) -> dict[str, str]:
    if not isinstance(plan, str) or not plan.strip():
        raise ValueError("planner output must be non-empty text")
    session_id = ctf_planner_session_id(parent_session_id, planner_turn)
    content = (
        "⚠️ COORDINATOR RE-PLAN (attempts so far failed):\n"
        f"{plan.strip()[:2500]}\n\n"
        "Follow this NEW plan — different attack surface.\n"
        f"<!-- ctf-planner-session:{session_id} -->"
    )
    return {"role": "user", "content": content}


def has_ctf_planner_message(messages: Sequence[Mapping[str, Any]],
                            parent_session_id: str, planner_turn: int) -> bool:
    session_id = ctf_planner_session_id(parent_session_id, planner_turn)
    marker = f"<!-- ctf-planner-session:{session_id} -->"
    return any(
        isinstance(message, Mapping) and message.get("role") == "user" and
        isinstance(message.get("content"), str) and marker in message["content"]
        for message in messages
    )


def run_ctf_planner(*, store: SQLiteRuntimeStore, parent_session_id: str,
                    session_metadata: Mapping[str, Any], planner_turn: int,
                    prompt: Sequence[Mapping[str, Any]], complete: Callable[..., Any],
                    max_output_tokens: int, request_budget: RequestAttemptBudget,
                    begin_usage: Callable[[], Any] | None = None,
                    usage_snapshot: Callable[[], Mapping[str, Any]] | None = None,
                    end_usage: Callable[[], Any] | None = None,
                    context_window_tokens: int | None = None,
                    cancel_event: Any = None, deadline: float | None = None,
                    workspace: str = "", trace_id: str | None = None,
                    parent_run_id: str | None = None) -> CTFPlannerOutcome:
    """Run once per CTF turn; recover completed responses and never replay an interrupted call."""
    if not isinstance(store, SQLiteRuntimeStore):
        raise TypeError("store must be a SQLiteRuntimeStore")
    if not callable(complete):
        raise TypeError("complete must be callable")
    if not isinstance(request_budget, RequestAttemptBudget):
        raise TypeError("request_budget must be a RequestAttemptBudget")
    if type(max_output_tokens) is not int or max_output_tokens < 1:
        raise ValueError("max_output_tokens must be a positive integer")
    if not isinstance(prompt, Sequence) or isinstance(prompt, (str, bytes)) or any(
            not isinstance(message, Mapping) for message in prompt):
        raise ValueError("planner prompt must be a sequence of message objects")

    parent = store.get_session(parent_session_id)
    if parent is None or parent.get("metadata") != dict(session_metadata):
        raise RuntimeStoreError("CTF planner parent session metadata changed")
    session_id = ctf_planner_session_id(parent_session_id, planner_turn)
    base_metadata = ctf_planner_metadata(session_metadata, parent_session_id, planner_turn)
    session = store.get_session(session_id)
    if session is None:
        store.create_session(session_id, {
            **base_metadata,
            "request_attempts_before": request_budget.attempts_used,
        })
        session = store.get_session(session_id)
    saved_metadata = session.get("metadata") if session is not None else None
    if (not isinstance(saved_metadata, Mapping) or
            {key: value for key, value in saved_metadata.items()
             if key != "request_attempts_before"} != base_metadata):
        raise RuntimeStoreError("CTF planner session belongs to another run")
    attempts_before = saved_metadata.get("request_attempts_before")
    if type(attempts_before) is not int or attempts_before < 0:
        attempts_before = None

    store.recover_interrupted(session_id)
    session = store.get_session(session_id)
    if session is None:
        raise RuntimeStoreError("CTF planner session disappeared")
    runs = store.list_runs(session_id)
    if runs:
        if session["status"] not in {"idle", "interrupted"}:
            raise RuntimeStoreError("CTF planner session is not recoverable")
        interrupted_attempts = (
            max(0, request_budget.attempts_used - attempts_before)
            if attempts_before is not None else 0
        )
        return _recover_outcome(
            store, session_id, runs[-1], interrupted_attempts=interrupted_attempts)
    if session["status"] != "idle":
        raise RuntimeStoreError("CTF planner session is not ready")

    planner_model = CTFModelAdapter(
        complete, lambda _text: (), read_only_tools=frozenset(),
        max_tool_calls=1, max_output_tokens=max_output_tokens,
        begin_usage=begin_usage, usage_snapshot=usage_snapshot,
    )
    # Planner 会话不绑定任何领域工具；模型若产出工具调用，executor 按
    # 未注册工具返回错误，invocation 不会落盘。
    executor = CTFToolExecutor({})
    try:
        result = AgentRuntime(
            planner_model, executor, [dict(message) for message in prompt],
            tool_specs={}, session_id=session_id, max_turns=1,
            request_budget=request_budget, context_window_tokens=context_window_tokens,
            cancel_event=cancel_event, deadline=deadline,
            journal=store, start_messages=prompt,
            policy=CapabilityPolicy(frozenset()), workspace=workspace,
            trace_id=trace_id, parent_run_id=parent_run_id,
        ).run()
    finally:
        if end_usage is not None:
            end_usage()
    plan = None
    if result.status == RunStatus.COMPLETED and planner_model.last_response.strip():
        plan = planner_model.last_response.strip()[:2500]
    return CTFPlannerOutcome(
        plan=plan, status=result.status.value, turns=result.turns,
        request_attempts=result.request_attempts,
        input_tokens=result.input_tokens, output_tokens=result.output_tokens,
        usage_complete=result.usage_complete, error=result.error,
    )


def _recover_outcome(store: SQLiteRuntimeStore, session_id: str,
                     run: Mapping[str, Any], *,
                     interrupted_attempts: int = 0) -> CTFPlannerOutcome:
    status = str(run.get("status") or "")
    saved = run.get("outcome")
    if not isinstance(saved, Mapping):
        saved = {}
    if status == "interrupted":
        return CTFPlannerOutcome(
            plan=None, status=status, turns=1,
            request_attempts=interrupted_attempts,
            input_tokens=None, output_tokens=None, usage_complete=False,
            error="planner request was interrupted; it was not replayed",
            recovered=True,
        )
    plan = None
    if status == RunStatus.COMPLETED.value:
        messages = store.load_messages(session_id)
        for message in reversed(messages):
            if message.get("role") == "assistant" and isinstance(message.get("content"), str):
                plan = message["content"].strip()[:2500] or None
                break
    return CTFPlannerOutcome(
        plan=plan, status=status, turns=_nonnegative_int(saved.get("turns")),
        request_attempts=_nonnegative_int(saved.get("request_attempts")),
        input_tokens=_optional_nonnegative_int(saved.get("input_tokens")),
        output_tokens=_optional_nonnegative_int(saved.get("output_tokens")),
        usage_complete=saved.get("usage_complete") is True,
        error=str(saved.get("error") or ""), recovered=True,
    )


def _nonnegative_int(value: Any) -> int:
    return value if type(value) is int and value >= 0 else 0


def _optional_nonnegative_int(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None
