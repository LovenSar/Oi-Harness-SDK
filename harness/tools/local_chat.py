#!/usr/bin/env python3
"""Interactive terminal chat for champion_agent.py.

This is the local equivalent of a chat harness: type a message, the agent
replies in text or calls a tool, and the tool result goes back into the
conversation.  No Docker and no platform are required.

The command line needs prompt_toolkit so Enter, Shift+Enter and Ctrl+Enter
stay distinct.  Install it with: pip install prompt_toolkit

Usage:
  python harness/tools/local_chat.py                       # free chat, work dir _temp/chat
  python harness/tools/local_chat.py --resume SESSION_ID   # restore an idle conversation
  python harness/tools/local_chat.py --resume-approval SESSION_ID # handle pending approvals
  python harness/tools/local_chat.py --resume-reconciliation SESSION_ID # inspect uncertain tool effects
  python harness/tools/local_chat.py --web                 # browser UI on http://127.0.0.1:8766/
  python harness/tools/local_chat.py --work _temp/localrun # load task.json from that dir
  python harness/tools/local_chat.py --task _temp/localrun/task.json

Keys, in the terminal and in the browser:
  Enter            send. Starts a turn, or queues while one is running.
  Shift+Enter      insert a newline
  Ctrl+Enter       steer into the next model call. An empty input steers the
                   newest queued message instead.

Commands:
  :quit              leave
  :reset             clear the conversation, keep the system prompt
  :task <path>       load another task.json and rebuild the prompt
  :tools             list the tools the model can call
  :result            show answers recorded in chat mode
  :work              show the working directory
  :approvals         list durable approval requests
  :reconciliations   list tool calls with uncertain external effects
  :approve RUN CALL  approve and execute one exact saved tool call
  :reject RUN CALL   reject one saved tool call without executing it
  :reconcile RUN CALL completed|not_executed --confirm EVIDENCE
                     record a human report; the original call is never replayed

Anything else is sent to the model.  A message may cause several tool calls
before the model answers.  Each model step prints [think] from
reasoning_content, then either the answer or a [tool] block.  Thinking is
shown only; it is not written back into the next request.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import inspect
import json
import math
import os
import re
import sys
import threading
import time
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
SOURCE_ROOT = ROOT / "harness" / "src"
if SOURCE_ROOT.is_dir():
    sys.path.insert(0, str(SOURCE_ROOT))

from agent_runtime.budget import estimate_request_tokens
from agent_runtime.context import (LlmAutoCompactor, OverflowRecovery,
                                   compact_messages_to_fit, summary_budget_chars)
from agent_runtime.contracts import (ProtocolError, RunRequest, RunStatus, SessionSpec, ToolCall,
                                     ToolResult)
from agent_runtime.engine import AgentRuntime, RuntimeHooks
from agent_runtime.file_versions import FileVersionManager, resolve_workspace_path
from agent_runtime.legacy import LegacyModelAdapter
from agent_runtime.model_limits import resolve_context_window
from agent_runtime.observability.probes import (CHALLENGE_ID_RE,
                                                benchmark_command_action,
                                                ctf_action_probe)
from agent_runtime.policy import CapabilityPolicy, default_deny_rules
from agent_runtime.storage import RuntimeStoreError, SQLiteRuntimeStore
from agent_runtime.storage_common import RequestIdConflict
from agent_runtime.tasks import SubagentRequest
from agent_runtime.task_driver import TaskAdapter, TaskDriver, TurnDecision
from agent_runtime.tools import TOOL_SPECS, normalized_commands
from agent_runtime.verifier import iter_flag_candidates
from agent_runtime.domains.programming import (PROGRAMMING_TOOL_HELP,
                                               programming_outcome_event,
                                               programming_policy,
                                               programming_prompt,
                                               programming_tool_specs)
from adapters.ctf.tools import merged_tool_specs
from local_chat_approvals import ChatApprovalMixin
from local_chat_inputs import ChatInputMixin
from local_chat_reconciliation import ChatReconciliationMixin
from local_chat_events import print_events
from local_chat_session import local_chat_run_request, local_chat_session_spec
from local_chat_subagent import (SUBAGENT_HELP, SubagentBridge,
                                 subagent_receipt_text, subagent_tool_specs)
from local_chat_tools import ChatToolExecutor

MAX_TRACE = 8000
MAX_IN_MEMORY_EVENTS = 2000
DEFAULT_CONTEXT_WINDOW_TOKENS = 262_144
DEFAULT_RESUME_MAX_INPUT_TOKENS = 20_000
LOCAL_CAPABILITIES = frozenset({
    "shell.exec", "filesystem.read", "filesystem.write", "browser.control",
    "network.outbound", "network.oob", "knowledge.read", "answer.record",
    "mcp.invoke", "agent.dispatch",
})


def positive_env_int(name: str, default: int) -> int:
    """Read a positive integer setting, using the default only when unset."""
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def local_chat_policy(workspace: Path, domain: str = "ctf") -> CapabilityPolicy:
    # Local chat's submit_flag handler only records an answer in this process.
    if domain == "programming":
        return programming_policy(workspace)
    if domain != "ctf":
        raise ValueError("local chat domain must be ctf or programming")
    return CapabilityPolicy(
        LOCAL_CAPABILITIES,
        tool_capabilities={"submit_flag": ("answer.record",)},
        workspace=str(workspace.resolve()),
        version="local-chat-v1",
        deny_rules=default_deny_rules(),
    )

TOOL_HELP = """\
bash               {"tool":"bash","command":"...","timeout":60}
bash_batch         {"tool":"bash_batch","commands":[{"command":"...","label":"..."}],"timeout":60,"max_parallel":4}
read_file          {"tool":"read_file","path":"..."}
write_file         {"tool":"write_file","path":"...","content":"...","expected_sha256":"missing"}
browser            {"tool":"browser","action":"navigate|click|fill|eval","url":...,"selector":...,"value":...,"script":...}
oob                {"tool":"oob","action":"domain|poll"}
mcp                {"tool":"mcp","name":"...","arguments":{...}}
kb_search          {"tool":"kb_search","query":"...","category":"auto","limit":5}
read_case_dossier  {"tool":"read_case_dossier","challenge_id":"..."}
record_answer      {"tool":"record_answer","question_id":"...","answer":"..."}
submit_flag        {"tool":"submit_flag","question_id":"...","flag":"..."}  (local: records only)
"""

FREE_PROMPT = """You are an expert CTF solver in a local terminal chat on the user's machine.
Think and reply in Simplified Chinese. Keep tool names, JSON, shell commands,
code, URLs, file contents, and quoted tool output exactly as written.

Working directory: {work}
Attachments, notes and scratch files live there. Use tools when you need to
inspect or change something on disk.
read_file returns a [file-version sha256=...] marker. When overwriting, pass its digest as
expected_sha256; use "missing" when creating a new file. If the version changed, read again.

When you need a tool, reply with exactly one JSON object and nothing else:
  {{"tool": "bash", "command": "ls -la"}}
When several independent calls belong in the same turn, for example several
subagent tasks or several probes that do not depend on each other, reply with
one JSON array of call objects instead, one object per call:
  [{{"tool": "subagent", "task": "..."}}, {{"tool": "subagent", "task": "..."}}]
Available tools:
{tools}
Only the provided tools, toolkit, and files in this workspace are in scope.
If a needed tool is missing, build a minimal replacement in the workspace;
do not scan the host root for extra tools or wordlists.
Never wrap the JSON in markdown fences. Do not append a DSML block or any
second tool-call format after the JSON object. When the user asks a question
that does not need a tool, answer in plain text. After a tool result comes
back, decide the next step; stop and answer once the user's request is
satisfied.

For independent probes that do not depend on each other (several hosts,
endpoints, ports, files, or scans), pack them into one bash_batch call with at
most 8 commands and max_parallel 4. Each command gets a label and the combined
result shows one labeled block per command. Never batch commands that consume
another command's output, and run stateful platform actions (start, close,
submit) as single bash calls so their results stay correlated.

When you pick up a target, enumerate the likely information channels in your
reasoning first: banner and version, headers, common paths, config and source
leaks, default credentials, file-read paths, known CVE endpoints, and parameter
fuzzing. Then send ONE bash_batch that probes the independent channels in
parallel, one labeled command per channel. Keep the terminal output to a short
grep or head summary and redirect the raw body to
artifacts/<target>-<channel>.txt (mkdir -p artifacts first), so the full
evidence is on disk. Read those files back only where a summary shows a lead.
Do not spend separate turns on pwd, ls, or one curl per path when the channels
are independent.

The harness appends one line per finished tool call to ledger.md: time, tool,
status, flags, artifact path, command, and a short output preview. It lives on
disk, is never compacted, and is not part of the conversation until you read
it. Before repeating a probe, consult the injected Persisted notes or grep the
ledger. Append only new facts to notes.md; do not paste whole logs into it.

Prefer the easiest active target. Fetch the challenge list after every solve or
close and start the next easiest unsolved challenge; keep at most three active
containers. Submit a verified flag as soon as it appears. The platform
submission must be made by you with bash and curl; the local submit_flag tool
only records an answer and never contacts the platform. Change technique after
two probes with the same result, and after eight consecutive tool calls on one
challenge without a new confirmed fact, park it and move to another target.
Stop and answer only when the challenge list has no unsolved target or the platform
reports that the task itself has ended, such as an invalid_state whose message says
"task ... already finished". A challenge-level invalid_state, such as
"challenge is not running" or "max active challenge instances reached", means the
requested action was rejected. Adjust the action and continue; it does not end the task.

Keep notes.md with Confirmed, Ruled out, and Next, and read it before repeating
a probe. Update notes.md immediately after every correct submission. Bound
network calls with curl --max-time 20 --connect-timeout 5. The bash tool
already exports PYTHONIOENCODING=utf-8.

Never answer with <system>, role markers, or a placeholder such as
"You are a helpful assistant." Every turn must either call a tool or deliver
the final answer the user asked for.

When a file-read primitive works, try /challenge/flag.txt, /flag.txt, /flag,
/root/flag.txt, /app/flag*, and /tmp/flag* before giving up. When a Java or
Tomcat root returns 404, scan context paths with both /name and /name/,
follow 302 redirects, and check /webtools, /manager, and /actuator.
"""


def free_prompt(work: Path, tools: str = TOOL_HELP) -> str:
    return FREE_PROMPT.format(work=work.as_posix(), tools=tools)


def supported_kwargs(function, **kwargs) -> dict:
    """Pass optional context only to callables that declare support for it."""
    try:
        parameters = inspect.signature(function).parameters
    except (TypeError, ValueError):
        return {}
    if any(parameter.kind == inspect.Parameter.VAR_KEYWORD
           for parameter in parameters.values()):
        return kwargs
    return {name: value for name, value in kwargs.items()
            if name in parameters and parameters[name].kind != inspect.Parameter.POSITIONAL_ONLY}


class _LocalChatModelAgent:
    """Give the shared runtime the token interfaces local chat expects.

    The runtime needs an output-token limit and passes ``max_tokens`` once a
    context window is configured.  Lightweight agents and test doubles may not
    declare either, so this proxy supplies the configured limit and forwards
    only the optional arguments the wrapped ``llm`` accepts.
    """

    def __init__(self, agent):
        self._agent = agent
        limit = getattr(agent, "LLM_MAX_TOKENS", None)
        if type(limit) is not int or limit < 1:
            try:
                limit = int(os.environ.get("LLM_MAX_TOKENS", "65536"))
            except (TypeError, ValueError):
                limit = 65536
            if limit < 1:
                limit = 65536
        self.LLM_MAX_TOKENS = limit
        try:
            self._llm_parameters = inspect.signature(agent.llm).parameters
        except (AttributeError, TypeError, ValueError):
            self._llm_parameters = {}

    def __getattr__(self, name):
        return getattr(self._agent, name)

    def _accepts(self, name: str) -> bool:
        return (name in self._llm_parameters or
                any(parameter.kind == inspect.Parameter.VAR_KEYWORD
                    for parameter in self._llm_parameters.values()))

    def llm(self, messages, max_tokens=None, timeout=None, cancel_event=None,
            attempt_guard=None, deadline=None):
        # Reserve the provider attempt here when the wrapped agent cannot do it,
        # so an exhausted budget never reaches the inner model.
        if attempt_guard is not None and not self._accepts("attempt_guard"):
            if not attempt_guard():
                return "", None
        kwargs = supported_kwargs(
            self._agent.llm, max_tokens=max_tokens, timeout=timeout,
            cancel_event=cancel_event, attempt_guard=attempt_guard, deadline=deadline)
        return self._agent.llm(messages, **kwargs)


PLACEHOLDER_ANSWER_RE = re.compile(
    r"^\s*(?:<system>.*?</system>|<\|[^>]*\|>.*|"
    # The model sometimes echoes the harness tool-result message back as the
    # final answer, wrapped in tags it invented (e.g. <tsb-result>). That is
    # not a final answer and should be retried like any other placeholder.
    r"<(?:tsb-result|tool[-_]?result)>.*?</(?:tsb-result|tool[-_]?result)>|"
    r"You are a helpful assistant\.?)\s*$",
    re.I | re.S)

PLACEHOLDER_RETRY_PROMPT = (
    "上一轮没有推进任务，回答是占位文本或工具结果回显。请继续当前任务，"
    "直接输出一个 JSON 工具调用，不要输出 <system>、角色标记、"
    "工具结果回显或类似占位内容。")

def is_placeholder_answer(events: list[dict]) -> bool:
    """Detect a canned answer that should be retried instead of accepted."""
    for event in reversed(events):
        if event.get("kind") != "answer":
            continue
        text = str(event.get("text") or "").strip()
        return bool(text) and bool(PLACEHOLDER_ANSWER_RE.match(text))
    return False


def clip_text(text: str, limit: int, *, strip: bool) -> str:
    text = str(text or "")
    if strip:
        text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [{len(text) - limit} chars truncated]"


def inspect_runtime_session(store: SQLiteRuntimeStore, session_id: str) -> dict:
    session = store.get_session(session_id)
    if session is None:
        raise RuntimeStoreError(f"session {session_id} was not found")
    runs = []
    for run in store.list_runs(session_id):
        invocations = []
        for invocation in store.list_tool_invocations(run["run_id"]):
            result = invocation["result"]
            if isinstance(result, dict):
                output = str(result.get("output") or "")
                result = {
                    "status": result.get("status"),
                    "error": result.get("error", ""),
                    "side_effect_unknown": result.get("side_effect_unknown", False),
                    "artifact_uri": result.get("artifact_uri", ""),
                    "output_preview": clip_text(output, 500, strip=False),
                }
                for key in ("human_reconciliation", "human_reported_outcome", "evidence",
                            "actor", "reconciled_at", "authoritative_receipt"):
                    if key in invocation["result"]:
                        result[key] = invocation["result"][key]
            invocations.append({**invocation, "result": result})
        runs.append({**run, "tool_invocations": invocations,
                     "approval_requests": store.list_approval_requests(run["run_id"])})
    return {"session": session, "runs": runs}


REPEATED_TOOL_LIMIT = 3
NO_PROGRESS_LIMIT = 30
STALL_REFLECTION = (
    "Automatic check: {reason}. Step back and review whether you have been "
    "circling the same place. Re-check the current assumption and evidence, "
    "then change the approach, entry point, or target. If no executable next "
    "step remains, state that clearly and stop instead of repeating calls."
)
BENCHMARK_API_RE = re.compile(r"/openapi/v1/challenges(?:[/?\s\"'`);|&]|$)")
BENCHMARK_TOKEN_HEADER_RE = re.compile(
    r"\bBENCHMARK_TOKEN\s*[:=]\s*[\"']?([0-9a-fA-F][0-9a-fA-F-]{31,63})(?![0-9a-fA-F-])")
INVALID_STATE_RE = re.compile(r"\binvalid_state\b")
TASK_ENDED_RE = re.compile(
    r"\binvalid_state\b.*?\btask\b[^\"}\n]{0,160}?\b(?:already\s+)?"
    r"(?:finished|ended|expired|closed|terminated|not\s+(?:running|active|found))\b",
    re.I | re.S)
DUPLICATE_RE = re.compile(r'"code"\s*:\s*"duplicate"')


def is_benchmark_command(command: str) -> bool:
    """Recognize direct API calls and the workspace's platform helper script."""
    text = str(command or "")
    return bool(BENCHMARK_API_RE.search(text) or benchmark_command_action(text))


def stale_benchmark_token(command: str, current: str | None = None) -> str:
    """Block a token copied from an earlier task before the command reaches the platform."""
    token = (current if current is not None
             else os.environ.get("BENCHMARK_TOKEN", "")).strip()
    if not token:
        return ""
    for match in BENCHMARK_TOKEN_HEADER_RE.finditer(str(command or "")):
        if match.group(1) != token:
            return (f"Error: [not started] command uses a stale BENCHMARK_TOKEN "
                    f"({match.group(1)[:8]}...); it belongs to an earlier task. "
                    "Use bash tb.sh ... or reference $BENCHMARK_TOKEN instead of "
                    "copying a token from earlier turns.")
    return ""


def benchmark_task_ended(command: str, output: str) -> bool:
    """The platform reports that the task itself is over, not one rejected action."""
    return bool(is_benchmark_command(command)
                and TASK_ENDED_RE.search(output or ""))


BASH_BATCH_BLOCK_RE = re.compile(r"^=== \[([^\]]*)\]", re.M)
LEDGER_FILE = "ledger.md"


def append_ledger_entry(work: Path, *, tool: str, command: str, status: str,
                        output: str = "", artifact: str = "",
                        duration: float | None = None) -> None:
    """Append one index line for a finished tool call; never enters context."""
    flags = list(iter_flag_candidates(output or ""))
    preview = " | ".join(str(output or "").split())[:400]
    challenge = CHALLENGE_ID_RE.search(str(command or ""))
    parts = [f"- {time.strftime('%H:%M:%S')}", tool or "?", f"status={status or '?'}"]
    if challenge:
        parts.append(f"[{challenge.group(1).lower()}]")
    if duration is not None:
        try:
            parts.append(f"{float(duration):.2f}s")
        except (TypeError, ValueError):
            pass
    if flags:
        parts.append("flags=" + ",".join(flags[:8]))
    if artifact:
        parts.append(f"artifact={artifact}")
    line = (" ".join(parts) + " :: " + " ".join(str(command or "").split())[:200]
            + " :: " + preview + "\n")
    path = Path(work) / LEDGER_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        needs_header = not path.exists()
        with path.open("a", encoding="utf-8") as stream:
            if needs_header:
                stream.write("# Evidence ledger (auto-appended; never compacted)\n")
            stream.write(line)
    except OSError:
        return


def batch_entries(arguments: dict | None) -> list[tuple[str, str]]:
    """Return the labeled commands of one bash_batch call."""
    entries = []
    for index, item in enumerate(normalized_commands((arguments or {}).get("commands"))):
        if isinstance(item, dict):
            command = item.get("command")
            label = str(item.get("label") or f"cmd{index + 1}")
        elif isinstance(item, str):
            command, label = item, f"cmd{index + 1}"
        else:
            continue
        if isinstance(command, str) and command:
            entries.append((label, command))
    return entries


def batch_blocks(output: str,
                 entries: list[tuple[str, str]] | None = None) -> list[str]:
    """Split a bash_batch result into its labeled output blocks."""
    text = str(output or "")
    known = {label for label, _command in entries} if entries else None
    starts = [match.start() for match in BASH_BATCH_BLOCK_RE.finditer(text)
              if known is None or match.group(1) in known]
    blocks = []
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(text)
        blocks.append(text[start:end].rstrip())
    return blocks


class RunProgressGuard:
    """Ask the model to step back when tool activity stops producing facts.

    Progress means a new flag candidate, a notes.md change, a successful file
    write, or a successful benchmark mutation.  The guard does not decide that
    the run is stuck; it returns a reflection reason and lets the model decide
    whether to change approach or stop.
    """

    def __init__(self, notes_digest=None,
                 repeated_limit: int = REPEATED_TOOL_LIMIT,
                 no_progress_limit: int = NO_PROGRESS_LIMIT):
        self._notes_digest = notes_digest or (lambda: "")
        self._repeated_limit = repeated_limit
        self._no_progress_limit = no_progress_limit
        self._signatures: dict[str, int] = {}
        self._reflected_signatures: set[str] = set()
        self._seen_flags: set[str] = set()
        self._notes = self._notes_digest()
        self._no_progress = 0
        self.last_observation: dict = {}

    def observe(self, name: str, arguments: dict, output: str) -> str:
        """Record one tool result and return a reflection reason when work stalls."""
        output = str(output or "")
        signature = hashlib.sha256(
            (name + "\0" + json.dumps(arguments or {}, sort_keys=True,
                                      ensure_ascii=False, default=str)
             + "\0" + output).encode("utf-8", "replace")).hexdigest()
        count = self._signatures.get(signature, 0) + 1
        self._signatures[signature] = count

        flags = set(iter_flag_candidates(output))
        new_flags = flags - self._seen_flags
        if new_flags:
            self._seen_flags.update(flags)
        notes = self._notes_digest()
        notes_changed = notes != self._notes
        if notes_changed:
            self._notes = notes

        command = str((arguments or {}).get("command") or "")
        benchmark_action = bool(
            is_benchmark_command(command)
            and not output.lstrip().startswith("Error:")
            and not INVALID_STATE_RE.search(output)
            and not DUPLICATE_RE.search(output))
        file_written = (name == "write_file"
                        and not output.lstrip().startswith("Error:"))
        if new_flags or notes_changed or benchmark_action or file_written:
            self._no_progress = 0
        else:
            self._no_progress += 1

        reason = ""
        if (count >= self._repeated_limit
                and signature not in self._reflected_signatures):
            self._reflected_signatures.add(signature)
            reason = f"the same tool call and result appeared {count} times"
        elif self._no_progress >= self._no_progress_limit:
            self._no_progress = 0
            reason = (f"{self._no_progress_limit} consecutive tool calls produced "
                      "no new flag, notes change, file write, or benchmark action")
        self.last_observation = {
            "signature": signature[:16],
            "count": count,
            "no_progress": self._no_progress,
            "new_flags": len(new_flags),
            "notes_changed": notes_changed,
            "benchmark_action": benchmark_action,
            "file_written": file_written,
            "reason": reason,
        }
        return reason


class LocalChatTaskAdapter(TaskAdapter):
    """Bridge local chat to the shared driver while keeping chat policy here."""

    def __init__(self, chat: "Chat", text: str, input_id: str | None,
                 run_request: RunRequest | None, monotonic_deadline: float | None,
                 request_id: str, user_message: dict):
        self.chat = chat
        self.text = text
        self.input_id = input_id
        self.run_request = run_request
        self.monotonic_deadline = monotonic_deadline
        self.request_id = request_id
        self.user_message = user_message
        self.session_id = chat.session_id
        self.task_id = request_id
        self.events: list[dict] = []
        self.calls_by_id: dict[str, ToolCall] = {}
        self.results_by_id: dict[str, ToolResult] = {}
        self._runtime: AgentRuntime | None = None
        self._progress = (RunProgressGuard(self._notes_digest)
                          if chat.domain == "ctf" else None)
        self._stop_reason = ""

    def task_budget(self):
        return {
            "max_turns": self.chat.max_tool_steps,
            "max_request_attempts": self.chat.max_request_attempts,
            "max_model_tokens": self.chat.max_model_tokens,
        }

    def task_deadline(self):
        timeout = self.chat.run_timeout_seconds
        if timeout is None:
            return None
        return time.time() + timeout

    def build_runtime(self, *, cancel_event=None):
        context_messages = (deepcopy(self.chat.messages) if self.chat.store
                            else self.chat.messages)
        model_adapter = LegacyModelAdapter(self.chat.runtime_model())
        runtime = AgentRuntime(
            model_adapter,
            ChatToolExecutor(self.chat, self.calls_by_id, self.results_by_id),
            context_messages,
            tool_specs=self.chat.tool_specs,
            hooks=RuntimeHooks(
                before_model=self._before_model,
                on_event=self._on_event,
                on_response=self._on_response,
                after_response=self._after_history,
                after_results=self._after_history,
                history_lock=self.chat._lock,
            ),
            session_id=self.chat.session_id,
            max_turns=self.chat.max_tool_steps if self.run_request is None else 0,
            max_request_attempts=(self.chat.max_request_attempts
                                  if self.run_request is None else None),
            max_model_tokens=(self.chat.max_model_tokens
                              if self.run_request is None else None),
            context_window_tokens=self.chat.context_window_tokens,
            deadline=self.monotonic_deadline,
            journal=self.chat.store,
            start_messages=(self.user_message,),
            start_input_id=self.input_id,
            run_request=self.run_request,
            policy=self.chat.policy,
            workspace=str(self.chat.work.resolve()),
            cancel_event=cancel_event,
            task_id=self.task_id,
            overflow_recovery=self.chat.overflow_recovery,
            auto_compact=LlmAutoCompactor(
                model_adapter.complete,
                complete_with_context=getattr(
                    model_adapter, "complete_with_context", None)),
        )
        self._runtime = runtime
        self.chat._active_budget = runtime.request_budget
        self.chat._active_run_id = runtime.run_id
        return runtime

    @property
    def subtask_refs(self) -> tuple[str, ...]:
        """Child runs dispatched by this chat, cited by the checkpoint record."""
        return self.chat.subtask_refs

    def handle_result(self, result) -> TurnDecision:
        self.chat.subagents.finish_run()
        self._apply_programming_outcome(result)
        if result.status == RunStatus.NEEDS_RECONCILIATION:
            with self.chat._lock:
                self.chat._reconciliation_only = True
        if self.chat.store and self.input_id and result.status == RunStatus.PERSISTENCE_ERROR:
            self._requeue_failed_input(result)
        if self.chat.store:
            try:
                persisted_messages = self.chat.store.load_messages(self.chat.session_id)
            except RuntimeStoreError:
                persisted_messages = None
            if persisted_messages is not None:
                with self.chat._lock:
                    self.chat.messages[:] = persisted_messages
        if result.status == RunStatus.PERSISTENCE_ERROR and result.turns == 0:
            with self.chat._lock:
                if self.chat.messages and self.chat.messages[-1] is self.user_message:
                    self.chat.messages.pop()
        self._record_status_event(result)
        return TurnDecision(True, self._task_status(result),
                            reason=result.status.value)

    def _apply_programming_outcome(self, result):
        if not (self.chat.domain == "programming" and
                result.status != RunStatus.PERSISTENCE_ERROR):
            return
        outcome_event = programming_outcome_event(
            result, verification_commands=self.chat.verification_commands)
        try:
            if self.chat.store:
                self.chat.store.record_domain_event(**outcome_event)
        except RuntimeStoreError as exc:
            warning = {
                "kind": "error",
                "text": ("编程运行已结束，但领域结果未能保存；请检查运行账本后再恢复。"
                         f" ({exc})"),
            }
            self.events.append(warning)
            print_events([warning])
        else:
            try:
                self.chat._record(self.events, {
                    "kind": "domain_outcome",
                    "outcome": outcome_event["payload"]["outcome"],
                })
            except RuntimeStoreError:
                warning = {
                    "kind": "error",
                    "text": "编程领域结果已保存，但界面事件未能写入运行账本。",
                }
                self.events.append(warning)
                print_events([warning])

    def _requeue_failed_input(self, result):
        try:
            pending_ids = {item["input_id"] for item in
                           self.chat.store.pending_session_inputs(self.chat.session_id)}
        except RuntimeStoreError:
            pending_ids = set()
        if self.input_id in pending_ids:
            with self.chat._lock:
                if all(existing_id != self.input_id for existing_id, _text in self.chat._queue):
                    self.chat._queue.insert(0, (self.input_id, self.text))

    def _notes_digest(self) -> str:
        try:
            data = (self.chat.work / "notes.md").read_bytes()
        except OSError:
            return ""
        return hashlib.sha256(data).hexdigest()

    def _emit_probe(self, kind: str, **payload) -> None:
        """Write one runtime probe; observation must never disturb the run."""
        emit = getattr(self._runtime, "emit_event", None)
        if not callable(emit):
            return
        try:
            emit(kind, **payload)
        except Exception:
            return

    def _emit_ctf_action(self, call_id: str, tool: str, command: str,
                         output: str) -> None:
        if self.chat.domain != "ctf":
            return
        probe = ctf_action_probe(command, output)
        if probe is not None:
            self._emit_probe("ctf_action", call_id=call_id, tool=tool, **probe)

    def _stop(self, reason: str, call_id: str = "") -> None:
        if self._stop_reason:
            return
        self._stop_reason = reason
        self._emit_probe("guard_stop", reason=reason, call_id=call_id)
        self.chat._cancel_event.set()

    def _reflect(self, reason: str, call_id: str = "") -> None:
        self._emit_probe("guard_reflection", reason=reason, call_id=call_id)
        message = STALL_REFLECTION.format(reason=reason)
        with self.chat._lock:
            self.chat._steers.append(("", message))
        self.chat._record(self.events, {
            "kind": "note",
            "text": "自动提醒模型退一步检查是否在同一处停滞。"})

    def _record_status_event(self, result):
        if result.status == RunStatus.MAX_TURNS:
            self.chat._record(self.events, {"kind": "note", "text":
                f"[stopped after {self.chat.max_tool_steps} tool steps; send 继续 to resume]"})
        elif result.status == RunStatus.PERSISTENCE_ERROR:
            self.chat._record(self.events, {"kind": "error",
                                            "text": result.error or "runtime journal failed"})
        elif result.status == RunStatus.WAITING_APPROVAL:
            with self.chat._lock:
                self.chat._approval_only = True
            self.chat._record(self.events, {"kind": "error", "text":
                "A tool call needs approval. It was not executed; use :approvals and :approve."})
        elif result.status == RunStatus.CANCELLED:
            text = ("Run stopped: " + self._stop_reason +
                    ". Send a new instruction to continue."
                    if self._stop_reason else "Run cancelled.")
            self.chat._record(self.events, {"kind": "note", "text": text})

    @staticmethod
    def _task_status(result) -> str:
        status = result.status
        if status == RunStatus.COMPLETED:
            return "completed"
        if status == RunStatus.CANCELLED:
            return "cancelled"
        if status == RunStatus.WAITING_APPROVAL:
            return "waiting_approval"
        if status == RunStatus.NEEDS_RECONCILIATION:
            return "needs_reconciliation"
        if status in (RunStatus.PERSISTENCE_ERROR, RunStatus.MODEL_ERROR,
                      RunStatus.BUDGET_EXCEEDED, RunStatus.DEADLINE_EXCEEDED,
                      RunStatus.RUNTIME_ERROR, RunStatus.PROTOCOL_ERROR):
            return "failed"
        # MAX_TURNS and other non-terminal states keep the task alive.
        return "running"

    def _before_model(self, _messages):
        items = self.chat._splice_steers(
            self.events, self._runtime.run_id if self._runtime else "", _messages)
        for _input_id, text in items:
            self._emit_probe("steer_injected", chars=len(text), preview=text[:120])

    def _on_response(self, response):
        self.calls_by_id.update((call.id, call) for call in response.tool_calls)
        reasoning = clip_text(response.reasoning, MAX_TRACE, strip=True)
        if reasoning:
            self.chat._record(self.events, {"kind": "think", "text": reasoning})

    def _on_event(self, event):
        if event.kind == "model_started":
            self.chat._record(self.events, {"kind": "model"})
        elif event.kind == "answer":
            self.chat._record(self.events, {"kind": "answer",
                "text": str(event.payload.get("text", "")).strip()})
        elif event.kind == "empty_response":
            self.chat._record(self.events, {"kind": "empty"})
        elif event.kind == "runtime_error":
            self.chat._record(self.events, {"kind": "error",
                "text": str(event.payload.get("error", "runtime error"))})
        elif event.kind == "budget_exceeded":
            self.chat._record(self.events, {"kind": "error",
                "text": "Model request budget exhausted; this run has stopped."})
        elif event.kind == "context_window_exceeded":
            limit = event.payload.get("limit")
            estimate = event.payload.get("estimated_request_tokens")
            self.chat._record(self.events, {"kind": "error",
                "text": ("Context window is too small for this request; "
                         f"estimated={estimate}, limit={limit}. The model was not called.")})
        elif event.kind == "context_compacted":
            if event.payload.get("trigger") != "micro":
                self.chat._record(self.events, {"kind": "note",
                    "text": "History was compacted for this model request; "
                            "the saved conversation remains unchanged."})
        elif event.kind == "needs_reconciliation":
            self.chat._record(self.events, {"kind": "error",
                "text": "Tool outcome is unknown; inspect external effects before continuing."})
        elif (event.kind == "run_stopped" and
              event.payload.get("reason") == RunStatus.DEADLINE_EXCEEDED.value):
            self.chat._record(self.events, {"kind": "error",
                "text": "Run time limit exceeded; this run has stopped."})
        elif event.kind == "tool_completed":
            call_id = str(event.payload.get("call_id", ""))
            call = self.calls_by_id.get(call_id)
            result = self.results_by_id.get(call_id)
            if call and result:
                entries = []
                blocks = []
                if call.name == "bash_batch":
                    entries = batch_entries(call.arguments)
                    blocks = batch_blocks(result.output, entries)
                    detail = "; ".join(f"{label}: {command}"
                                       for label, command in entries)
                else:
                    detail = str(call.arguments.get("command") or call.arguments.get("path")
                                 or call.arguments.get("query") or call.arguments.get("name")
                                 or call.arguments.get("challenge_id") or call.arguments.get("action") or "")
                self.chat._record(self.events, {"kind": "tool", "name": call.name,
                    "detail": detail[:500], "output": result.output})
                if self.chat.store is not None:
                    # Ephemeral chats without a journal (tests, one-off scripts)
                    # must not drop a ledger into whatever directory they use.
                    duration = event.payload.get("duration_seconds")
                    artifact = str(getattr(result, "artifact_uri", "") or "")
                    if call.name == "bash_batch":
                        for index, (label, item_command) in enumerate(entries):
                            block = blocks[index] if index < len(blocks) else result.output
                            append_ledger_entry(self.chat.work, tool=call.name,
                                                command=item_command,
                                                status=result.status, output=block,
                                                artifact=artifact, duration=duration)
                    else:
                        append_ledger_entry(self.chat.work, tool=call.name, command=detail,
                                            status=result.status, output=result.output,
                                            artifact=artifact, duration=duration)
                if self._progress is not None:
                    command = str(call.arguments.get("command") or "")
                    if call.name == "bash_batch":
                        for index, (label, item_command) in enumerate(entries):
                            block = blocks[index] if index < len(blocks) else result.output
                            self._emit_ctf_action(call_id, call.name, item_command, block)
                            if benchmark_task_ended(item_command, block):
                                self._stop("the benchmark task ended (invalid_state)",
                                           call_id=call_id)
                                break
                    else:
                        self._emit_ctf_action(call_id, call.name, command, result.output)
                        if benchmark_task_ended(command, result.output):
                            self._stop("the benchmark task ended (invalid_state)",
                                       call_id=call_id)
                    if not self._stop_reason:
                        reason = self._progress.observe(
                            call.name, call.arguments, result.output)
                        self._emit_probe("guard_observation", call_id=call_id,
                                         tool=call.name,
                                         **self._progress.last_observation)
                        if reason:
                            self._reflect(reason, call_id=call_id)

    @staticmethod
    def _history_shape(messages) -> tuple[int, int]:
        count = len(messages or ())
        chars = sum(len(message["content"])
                    for message in messages or ()
                    if isinstance(message, dict)
                    and isinstance(message.get("content"), str))
        return count, chars

    def _after_history(self, _messages):
        before_count, before_chars = self._history_shape(_messages)
        note = self.chat.maybe_compact(_messages)
        after_count, after_chars = self._history_shape(_messages)
        if (before_count, before_chars) != (after_count, after_chars):
            self._emit_probe(
                "context_compacted", trigger="runtime_history",
                history_replaced=False, summary_present=bool(note),
                original_message_count=before_count,
                compacted_message_count=after_count,
                original_chars=before_chars, compacted_chars=after_chars)
        if note:
            self.chat._record(self.events, {"kind": "note", "text": note})


class Chat(ChatInputMixin, ChatApprovalMixin, ChatReconciliationMixin):
    def __init__(self, agent, work: Path, task: dict | None, max_tool_steps: int = 0,
                 *, max_request_attempts: int | None = None,
                 max_model_tokens: int | None = None,
                 context_window_tokens: int | None = None,
                 run_timeout_seconds: float | None = None,
                 store: SQLiteRuntimeStore | None = None, session_id: str | None = None,
                 allow_waiting_approval: bool = False,
                 allow_needs_reconciliation: bool = False,
                 domain: str = "ctf",
                 capability_plan: dict | None = None,
                 verification_commands: tuple[str, ...] | list[str] = ()):
        if domain not in {"ctf", "programming"}:
            raise ValueError("local chat domain must be ctf or programming")
        if domain == "programming" and task is not None:
            raise ValueError("programming chat cannot load a CTF task")
        self.domain = domain
        self.capability_plan = dict(capability_plan) if capability_plan else {}
        self.overflow_recovery = OverflowRecovery()
        self.verification_commands = tuple(
            command.strip() for command in verification_commands if str(command).strip())
        self.agent = agent
        self.work = work
        self.task = task
        self.task_path = None
        self.store = store
        self.max_tool_steps = max_tool_steps
        self.max_request_attempts = max_request_attempts
        if (max_model_tokens is not None
                and (type(max_model_tokens) is not int or max_model_tokens < 0)):
            raise ValueError("max_model_tokens must be a non-negative integer or None")
        self.max_model_tokens = max_model_tokens
        self._context_window_explicit = context_window_tokens is not None
        if context_window_tokens is None:
            configured = os.environ.get("CHAMPION_CONTEXT_WINDOW_TOKENS")
            if configured and str(configured).strip().lower() != "auto":
                context_window_tokens = positive_env_int(
                    "CHAMPION_CONTEXT_WINDOW_TOKENS", DEFAULT_CONTEXT_WINDOW_TOKENS)
            else:
                context_window_tokens = resolve_context_window(
                    default=DEFAULT_CONTEXT_WINDOW_TOKENS)
        if (type(context_window_tokens) is not int or context_window_tokens < 1):
            raise ValueError("context_window_tokens must be a positive integer or None")
        self.context_window_tokens = context_window_tokens
        try:
            valid_timeout = (run_timeout_seconds is None or
                             (type(run_timeout_seconds) in (int, float)
                              and math.isfinite(run_timeout_seconds)
                              and run_timeout_seconds > 0))
        except (OverflowError, TypeError):
            valid_timeout = False
        if not valid_timeout:
            raise ValueError("run_timeout_seconds must be a positive finite number or None")
        self.run_timeout_seconds = run_timeout_seconds
        # The CTF domain owns submit_flag, record_answer and the case dossier;
        # they live in adapters/ctf and are merged onto the kernel table here.
        # Without them the executor rejects every CTF call as an unknown tool
        # and the model loop keeps asking for the same rejected call.
        base_specs = (programming_tool_specs() if domain == "programming"
                      else merged_tool_specs(TOOL_SPECS))
        self.tool_specs = subagent_tool_specs(base_specs)
        self.tool_help = (PROGRAMMING_TOOL_HELP if domain == "programming"
                          else TOOL_HELP) + "\n" + SUBAGENT_HELP
        self.policy = local_chat_policy(work, domain)
        self.subagents = SubagentBridge(self)
        self._active_budget = None
        self._active_run_id = ""
        self.answers: dict[str, str] = {}
        self.messages: list[dict] = []
        self.session_id = session_id or uuid4().hex
        self._lock = threading.Lock()
        self._event_cond = threading.Condition(self._lock)
        self._queue: list[tuple[str, str]] = []
        self._steers: list[tuple[str, str]] = []
        self._tool_history: list[str] = []
        self._events: list[dict] = []
        self._event_sequence = 0
        self._busy = False
        self._cancel_event = threading.Event()
        self._shutting_down = False
        self._approval_only = False
        self._reconciliation_only = False
        self._browser_state: dict = {}
        self._browser_lock = threading.Lock()
        setter = getattr(agent, "set_model_event_hook", None)
        if callable(setter):
            setter(self._on_model_event)
        if session_id:
            self._load_session(session_id,
                               allow_waiting_approval=allow_waiting_approval,
                               allow_needs_reconciliation=allow_needs_reconciliation)
        else:
            self._build_messages()
            if self.store:
                self.store.create_session(self.session_id, self._session_metadata(), self.messages)

    def _session_metadata(self) -> dict:
        task_json = json.dumps(self.task, ensure_ascii=False, sort_keys=True,
                               separators=(",", ":"), default=str) if self.task is not None else ""
        spec = local_chat_session_spec(
            self.work.resolve(), self.policy, self.context_window_tokens,
            domain=self.domain,
        )
        metadata = {"workspace": str(self.work.resolve()),
                "task_sha256": hashlib.sha256(task_json.encode("utf-8")).hexdigest()
                if task_json else "", "runtime": "core-v1",
                "policy_version": spec.policy_version,
                "capabilities": list(spec.capabilities), "runtime_spec": spec.to_dict(),
                "programming_verification_commands": list(self.verification_commands)}
        if self.capability_plan:
            metadata["capability_routing"] = self.capability_plan
        return metadata

    def _load_session(self, session_id: str, *, allow_waiting_approval: bool = False,
                      allow_needs_reconciliation: bool = False):
        if self.store is None:
            raise RuntimeStoreError("session resume requires the runtime journal")
        record = self.store.get_session(session_id)
        if record is None:
            raise RuntimeStoreError(f"session {session_id} was not found")
        expected = self._session_metadata()
        metadata = record["metadata"]
        if metadata.get("workspace") != expected["workspace"]:
            raise RuntimeStoreError("session workspace does not match --work")
        if metadata.get("task_sha256", "") != expected["task_sha256"]:
            raise RuntimeStoreError("session task does not match the loaded task.json")
        if metadata.get("policy_version") != expected["policy_version"] or \
                metadata.get("capabilities") != expected["capabilities"]:
            raise RuntimeStoreError("session authorization profile does not match this runtime")
        if "runtime_spec" in metadata:
            try:
                saved_spec = SessionSpec.from_dict(metadata["runtime_spec"])
            except ProtocolError as exc:
                raise RuntimeStoreError(
                    f"session has an invalid runtime specification: {exc}") from exc
            expected_spec = SessionSpec.from_dict(expected["runtime_spec"])
            if saved_spec != expected_spec and not self._legacy_context_spec(saved_spec):
                raise RuntimeStoreError("session runtime specification does not match this runtime")
        saved_commands = metadata.get("programming_verification_commands")
        if not self.verification_commands and isinstance(saved_commands, list):
            self.verification_commands = tuple(
                command.strip() for command in saved_commands
                if isinstance(command, str) and command.strip())
        approval_resume = allow_waiting_approval and record["status"] == "waiting_approval"
        reconciliation_resume = (allow_needs_reconciliation and
                                 record["status"] == "needs_reconciliation")
        if record["status"] != "idle" and not approval_resume and not reconciliation_resume:
            raise RuntimeStoreError(
                f"session cannot resume automatically (status={record['status']}); "
                "inspect or reconcile its last run first")
        self._approval_only = approval_resume
        self._reconciliation_only = reconciliation_resume
        self.messages = self.store.load_messages(session_id)
        if not self.messages or self.messages[0].get("role") != "system":
            raise RuntimeStoreError("session has no valid system message")
        self._compact_resumed_context()
        for item in self.store.pending_session_inputs(session_id):
            entry = (item["input_id"], item["text"])
            if item["kind"] == "steer":
                self._steers.append(entry)
            else:
                self._queue.append(entry)

    def _legacy_context_spec(self, saved_spec: SessionSpec) -> bool:
        """Accept sessions recorded before the context window had a default."""
        if self._context_window_explicit or saved_spec.context_window_tokens is not None:
            return False
        legacy = local_chat_session_spec(self.work.resolve(), self.policy, None,
                                         domain=self.domain)
        return saved_spec == legacy

    def _compact_resumed_context(self) -> None:
        """Fold an oversized resumed history before its first model request.

        The compact path keeps the system prompt, the first user task, flag and
        notes material in the summary, and the most recent messages.  The saved
        conversation remains the source of truth; only this session's in-memory
        model view is replaced.
        """
        if len(self.messages) < 3:
            return
        budget = positive_env_int("CHAT_RESUME_MAX_INPUT_TOKENS",
                                  DEFAULT_RESUME_MAX_INPUT_TOKENS)
        compacted, changed, _provenance = compact_messages_to_fit(
            self.messages,
            lambda candidate, minimum: estimate_request_tokens(
                candidate, minimum) <= budget,
            minimum_output_tokens=1,
            summary_chars=summary_budget_chars(budget),
        )
        if changed:
            self.messages = compacted

    def runtime_model(self):
        """Return an agent the shared runtime can drive with a context window."""
        llm = getattr(self.agent, "llm", None)
        if not callable(llm):
            return self.agent
        try:
            parameters = inspect.signature(llm).parameters
        except (TypeError, ValueError):
            parameters = {}
        accepts_max_tokens = any(
            name == "max_tokens" or parameter.kind == inspect.Parameter.VAR_KEYWORD
            for name, parameter in parameters.items())
        limit = getattr(self.agent, "LLM_MAX_TOKENS", None)
        has_limit = type(limit) is int and limit >= 1
        if accepts_max_tokens and has_limit:
            return self.agent
        return _LocalChatModelAgent(self.agent)

    @property
    def active_budget(self):
        """The budget of the run currently in flight, if any."""
        return self._active_budget

    @property
    def active_run_id(self) -> str:
        """The run id of the run currently in flight."""
        return self._active_run_id

    @property
    def subtask_refs(self) -> tuple[str, ...]:
        """Child runs this chat dispatched, cited by the checkpoint record."""
        return self.subagents.refs()

    def reset(self):
        with self._lock:
            if self._shutting_down:
                raise RuntimeStoreError("cannot reset a session while it is shutting down")
            if self._busy:
                raise RuntimeStoreError("cannot reset a session while a run is active")
            if self._reconciliation_only:
                raise RuntimeStoreError("reconcile uncertain tool effects before resetting this session")
            new_session_id = uuid4().hex
            previous_messages = self.messages
            self._build_messages()
            try:
                if self.store:
                    self.store.create_session(new_session_id, self._session_metadata(), self.messages)
            except Exception:
                self.messages = previous_messages
                raise
            self._close_browser_resource()
            self._browser_state = {}
            self.session_id = new_session_id
            self._queue.clear()
            self._steers.clear()
            self._tool_history.clear()
            self._events.clear()
            self._event_sequence = 0
            self._push({"kind": "session_reset"})
            self._event_cond.notify_all()

    def _on_model_event(self, event):
        """Surface provider retries so a stalled turn is visible in the chat."""
        kind = event.get("kind")
        if kind == "model_retry":
            text = (f"模型请求失败：{event.get('error')}；"
                    f"{event.get('wait')} 秒后重试。")
        elif kind == "model_failed":
            text = f"模型请求已放弃：{event.get('error')}。"
        else:
            return
        # The hook can fire while the runtime holds the chat lock, so emit from
        # a short-lived thread instead of blocking the model call on _emit.
        threading.Thread(target=self._emit,
                         args=({"kind": "note", "text": text},),
                         daemon=True).start()

    def _build_messages(self):
        if self.domain == "programming":
            system = programming_prompt(self.work, self.tool_help)
        elif self.task:
            seed = {}
            if (self.work / "context_seed.json").is_file():
                try:
                    seed = json.loads((self.work / "context_seed.json").read_text(encoding="utf-8"))
                except ValueError:
                    seed = {}
            build_prompt = self.agent.build_system_prompt
            kwargs = supported_kwargs(build_prompt, work_dir=self.work,
                                      extra_tools=(SUBAGENT_HELP,))
            system = build_prompt(self.task, seed, {}, **kwargs)
        else:
            system = free_prompt(self.work, self.tool_help)
        self.messages = [{"role": "system", "content": system}]

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot()

    def _snapshot(self) -> dict:
        challenge = (self.task or {}).get("challenge") or {}
        return {"busy": self._busy,
                "queue": [text for _, text in self._queue],
                "steers": [text for _, text in self._steers],
                "work": str(self.work),
                "task_path": str(self.task_path or ""),
                "task_id": str(challenge.get("id") or ""),
                "task_name": str(challenge.get("name") or ""),
                "events": list(self._events)}

    def wait_events(self, cursor: int, timeout: float = 15) -> tuple[list[dict], int]:
        with self._event_cond:
            if self.store:
                page = self.store.ui_events_after(self.session_id, cursor, limit=500)
                if page["events"]:
                    return page["events"], page["cursor"]
                self._event_cond.wait(timeout)
                page = self.store.ui_events_after(self.session_id, page["cursor"], limit=500)
                return page["events"], page["cursor"]
            latest = self._events[-1]["sequence"] if self._events else 0
            if cursor > latest:
                cursor = 0
            events = [event for event in self._events if event["sequence"] > cursor]
            if not events:
                self._event_cond.wait(timeout)
                latest = self._events[-1]["sequence"] if self._events else 0
                if cursor > latest:
                    cursor = 0
                events = [event for event in self._events if event["sequence"] > cursor]
            new_cursor = events[-1]["sequence"] if events else cursor
            return events, new_cursor

    def wait_until_idle(self, timeout: float = 5) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if not self._busy:
                    return True
            time.sleep(0.01)
        return False

    def cancel(self) -> str:
        """Request cancellation of the active run, children and shell tree."""
        with self._lock:
            if not self._busy:
                return "idle"
            self._cancel_event.set()
            try:
                self._push({"kind": "cancel_requested"})
            except Exception:
                # Cancellation is an in-memory safety signal even if its UI event
                # cannot be persisted.
                pass
        # Child interruption may wait for the process supervisor; do not hold
        # the chat lock while it coordinates with a child event callback.
        self.subagents.cancel_all()
        return "requested"

    def shutdown(self, timeout: float = 5) -> bool:
        """Stop accepting work, cancel the active run, and wait for safe journal use."""
        with self._lock:
            self._shutting_down = True
        self.cancel()
        settled = self.wait_until_idle(timeout)
        if settled:
            self._close_browser_resource()
        return settled

    def _close_browser_resource(self) -> None:
        close_browser = getattr(self.agent, "close_browser", None)
        if not callable(close_browser):
            return
        kwargs = supported_kwargs(close_browser, browser_state=self._browser_state)
        if "browser_state" not in kwargs:
            return
        with self._browser_lock:
            try:
                close_browser(**kwargs)
            except Exception:
                pass

    def _push(self, event: dict, *,
              input_record: tuple[str, str, str] | None = None,
              promoted_input_id: str | None = None,
              input_request: RunRequest | None = None) -> bool:
        event = {**event, **{k: v for k, v in self._snapshot().items() if k != "events"}}
        if self.store:
            if input_record is not None:
                event, inserted = self.store.append_session_input(
                    self.session_id, input_record[0], input_record[1], input_record[2], event,
                    request=input_request)
                if not inserted:
                    return False
            elif promoted_input_id is not None:
                event = self.store.promote_session_input(
                    self.session_id, promoted_input_id, event)
            else:
                event = self.store.append_ui_event(self.session_id, event)
        else:
            self._event_sequence += 1
            event = {**event, "session_id": self.session_id,
                     "sequence": self._event_sequence}
        self._event_sequence = event["sequence"]
        self._events.append(event)
        if len(self._events) > MAX_IN_MEMORY_EVENTS:
            del self._events[:-MAX_IN_MEMORY_EVENTS]
        self._event_cond.notify_all()
        return True

    def _emit(self, event: dict):
        with self._lock:
            self._push(event)
        print_events([event])

    def _show_input_events(self, events: list[dict]) -> None:
        print_events(events)

    def _take_steers(self) -> list[tuple[str, str]]:
        with self._lock:
            items = list(self._steers)
            self._steers.clear()
            return items

    def _worker(self, text: str, input_id: str):
        try:
            placeholder_retries = 0
            while text:
                events = self.run_turn(text, input_id=input_id)
                if (placeholder_retries < 1
                        and not self._cancel_event.is_set()
                        and any(event.get("kind") == "tool" for event in events)
                        and is_placeholder_answer(events)):
                    placeholder_retries += 1
                    self._emit({"kind": "note",
                                "text": "上一轮回答是占位文本，自动继续一次。"})
                    with self._lock:
                        retry_allowed = (not self._shutting_down and
                                         not self._reconciliation_only)
                    if retry_allowed:
                        retry_status = self.submit(
                            PLACEHOLDER_RETRY_PROMPT, request_id=uuid4().hex)
                        if retry_status != "queued":
                            self._emit({"kind": "error", "text":
                                "Automatic placeholder retry was not accepted: "
                                f"{retry_status}"})
                with self._lock:
                    if self._shutting_down:
                        self._busy = False
                        text = ""
                    elif self._reconciliation_only:
                        self._busy = False
                        text = ""
                        self._push({"kind": "reconciliation_state",
                                    "status": "needs_reconciliation"})
                    elif self._queue:
                        input_id, text = self._queue.pop(0)
                        self._cancel_event.clear()
                        try:
                            self._push({"kind": "you", "text": text})
                        except Exception:
                            self._queue.insert(0, (input_id, text))
                            raise
                    else:
                        self._busy = False
                        text = ""
                if text:
                    print_events([{"kind": "you", "text": text}])
        except Exception as exc:
            try:
                self._emit({"kind": "error", "text": f"{type(exc).__name__}: {exc}"})
            except Exception:
                pass
            with self._lock:
                self._busy = False
        finally:
            with self._lock:
                cleanup_browser = self._shutting_down and not self._busy
            if cleanup_browser:
                self._close_browser_resource()

    def load_task(self, path: Path):
        if self.domain == "programming":
            raise RuntimeStoreError("programming chat does not accept CTF task files")
        if self._reconciliation_only:
            raise RuntimeStoreError("reconcile uncertain tool effects before loading another task")
        self.task = json.loads(path.read_text(encoding="utf-8"))
        self.task_path = path.resolve()
        self.work = path.parent.resolve()
        self.policy = local_chat_policy(self.work)
        self.reset()

    def execute(self, call: dict) -> str:
        try:
            return self._execute_tool(call)
        except Exception as exc:
            return f"Error: {type(exc).__name__}: {exc}"

    def _execute_tool(self, call: dict, cancel_event: threading.Event | None = None) -> str:
        name = str(call.get("tool") or "")
        if name not in self.tool_specs:
            return f"Error: unknown tool {name!r} in the {self.domain} domain"
        if name == "bash":
            stale = stale_benchmark_token(call.get("command", ""))
            if stale:
                return stale
            run_bash = self.agent.run_bash
            kwargs = supported_kwargs(
                run_bash, work_dir=self.work, tool_history=self._tool_history,
                cancel_event=cancel_event)
            return run_bash(call.get("command", ""), call.get("timeout", 60), **kwargs)
        if name == "bash_batch":
            commands = normalized_commands(call.get("commands"))
            if not commands:
                return "Error: [not started] bash_batch requires a non-empty commands list"
            for item in commands:
                command = item.get("command") if isinstance(item, dict) else item
                if isinstance(command, str):
                    stale = stale_benchmark_token(command)
                    if stale:
                        return stale
            run_batch = getattr(self.agent, "run_bash_batch", None)
            if not callable(run_batch):
                return "Error: bash_batch is not available in this agent"
            kwargs = supported_kwargs(run_batch, work_dir=self.work,
                                      cancel_event=cancel_event,
                                      max_parallel=call.get("max_parallel", 4))
            return run_batch(commands, call.get("timeout", 60), **kwargs)
        if name == "read_file":
            read_file = self.agent.read_file
            path = resolve_workspace_path(self.work, call.get("path", ""))
            kwargs = supported_kwargs(read_file, work_dir=self.work, include_version=True)
            return read_file(str(path), **kwargs)
        if name == "write_file":
            return FileVersionManager(self.work).write(
                call.get("path", ""), call.get("content", ""),
                expected_sha256=call.get("expected_sha256"))
        if name == "browser":
            browser = self.agent.browser
            kwargs = supported_kwargs(browser, browser_state=self._browser_state)
            return browser(call.get("action", ""), call.get("url"),
                           call.get("selector"), call.get("value"),
                           call.get("script"), **kwargs)
        if name == "oob":
            return self.agent.oob_tool(call.get("action", ""))
        if name == "subagent":
            return self._run_subagent(call)
        if name == "subagent_start":
            return self._run_subagent_start(call)
        if name == "subagent_result":
            return self._run_subagent_result(call)
        if name == "subagent_cancel":
            return self._run_subagent_cancel(call)
        if name == "mcp":
            return self.agent.mcp_call(call.get("name", ""), call.get("arguments"))
        if name == "kb_search":
            return self.agent.kb_search(call.get("query", ""),
                                        call.get("category", "auto"),
                                        call.get("limit", 5))
        if name == "read_case_dossier":
            return self.agent.read_case_dossier(call.get("challenge_id", ""))
        if name in ("submit_flag", "record_answer"):
            answer = call.get("flag", call.get("answer", ""))
            qid = str(call.get("question_id") or call.get("unique_code") or "chat")
            if name == "submit_flag" and self.answers:
                return ("Error: [not started] submit_flag is local-only and this "
                        "session already recorded an answer. Do not call it again; "
                        "submit through the platform API with bash/curl, or answer "
                        "the user.")
            previous = self.answers.get(qid)
            self.answers[qid] = str(answer)
            if previous == str(answer):
                return (f"Already recorded: question={qid} answer={answer!r}. "
                        "Do not call this tool again for the same answer; "
                        "answer the user or continue with the next step.")
            return (f"Recorded locally: question={qid} answer={answer!r}. "
                    "Chat mode does not contact a platform.")
        return (f"Error: unknown tool {name!r}. Tools: bash, read_file, write_file, "
                "browser, oob, mcp, kb_search, read_case_dossier, subagent, "
                "subagent_start, subagent_result, subagent_cancel, record_answer, "
                "submit_flag.")

    @staticmethod
    def _subagent_request(call: dict) -> SubagentRequest | None:
        task = str(call.get("task") or "").strip()
        if not task:
            return None
        turns = call.get("max_turns")
        tokens = call.get("max_model_tokens")
        attempts = call.get("max_request_attempts")
        return SubagentRequest(
            task=task, label=str(call.get("label") or "")[:64],
            max_turns=turns if type(turns) is int and turns > 0 else 0,
            max_model_tokens=(tokens if type(tokens) is int and tokens > 0 else None),
            max_request_attempts=(attempts if type(attempts) is int and attempts > 0
                                  else None))

    def _run_subagent(self, call: dict) -> str:
        """Hand one scoped task to a child and wait for its receipt."""
        request = self._subagent_request(call)
        if request is None:
            return "Error: [not started] subagent needs a task"
        try:
            receipt = self.subagents.dispatch(request)
        except Exception as exc:
            return f"Error: {type(exc).__name__}: {exc}"
        return subagent_receipt_text(receipt)

    def _run_subagent_start(self, call: dict) -> str:
        request = self._subagent_request(call)
        if request is None:
            return "Error: [not started] subagent needs a task"
        try:
            future = self.subagents.start(request)
        except Exception as exc:
            return f"Error: {type(exc).__name__}: {exc}"
        return json.dumps({"child_id": future.child_id, "status": "running"})

    def _run_subagent_result(self, call: dict) -> str:
        child_id = str(call.get("child_id") or "").strip()
        status, receipt, error = self.subagents.poll(child_id)
        if status == "unknown":
            return json.dumps({"child_id": child_id, "status": status})
        if status == "running":
            return json.dumps({"child_id": child_id, "status": status})
        if receipt is not None:
            return subagent_receipt_text(receipt)
        return json.dumps({"child_id": child_id, "status": status,
                           "error": error})

    def _run_subagent_cancel(self, call: dict) -> str:
        child_id = str(call.get("child_id") or "").strip()
        cancelled = self.subagents.cancel(child_id)
        return json.dumps({
            "child_id": child_id,
            "status": "cancelling" if cancelled else "not_running",
        })

    def run_turn(self, text: str, *, input_id: str | None = None) -> list[dict]:
        """Run one user message and return think, tool, and answer events."""
        if self._reconciliation_only:
            raise RuntimeStoreError("reconcile uncertain tool effects before starting a new run")
        run_request = None
        if input_id:
            if self.store:
                saved = self.store.get_session_input(self.session_id, input_id)
                if saved is not None and saved["request"]:
                    try:
                        run_request = RunRequest.from_dict(saved["request"])
                    except ProtocolError as exc:
                        raise RuntimeStoreError(f"saved run request is invalid: {exc}") from exc
            if run_request is None:
                run_request = local_chat_run_request(
                    self.session_id, input_id, text, "send",
                    max_turns=self.max_tool_steps,
                    max_request_attempts=self.max_request_attempts,
                    max_model_tokens=self.max_model_tokens,
                    timeout_seconds=self.run_timeout_seconds,
                )
            if run_request.input_text != text or run_request.operation != "send":
                raise RuntimeStoreError("active input does not match its saved run request")
        monotonic_deadline = (time.monotonic() + self.run_timeout_seconds
                    if run_request is None and self.run_timeout_seconds is not None else None)
        request_id = (run_request.request_id if run_request is not None
                      else uuid4().hex)
        user_message = {"role": "user", "content": text}
        with self._lock:
            self.messages.append(user_message)

        adapter = LocalChatTaskAdapter(
            self, text, input_id, run_request, monotonic_deadline,
            request_id, user_message)
        try:
            if self.store:
                TaskDriver(self.store, adapter,
                           cancel_event=self._cancel_event).run()
            else:
                # No journal: keep the direct path but reuse the same adapter.
                runtime = adapter.build_runtime(cancel_event=self._cancel_event)
                result = runtime.run()
                adapter.handle_result(result)
        finally:
            self.subagents.finish_run()
        return adapter.events

    def _splice_steers(self, events: list[dict], run_id: str,
                       context_messages: list[dict] | None = None
                       ) -> list[tuple[str, str]]:
        items = self._take_steers()
        for index, (input_id, item) in enumerate(items):
            message = {"role": "user", "content": item}
            if self.store:
                try:
                    if input_id:
                        self.store.append_input_message(
                            self.session_id, run_id, input_id, message)
                    else:
                        self.store.append_messages(self.session_id, [message],
                                                   run_id=run_id, source="steer")
                except Exception:
                    with self._lock:
                        self._steers[0:0] = items[index:]
                    raise
            with self._lock:
                self.messages.append(message)
                if context_messages is not None and context_messages is not self.messages:
                    context_messages.append(message)
            self._record(events, {"kind": "steered", "text": item})
        return items

    def _record(self, events: list[dict], event: dict):
        events.append(event)
        self._emit(event)

    def turn(self, text: str) -> list[dict]:
        return self.run_turn(text)

    def maybe_compact(self, messages: list[dict] | None = None) -> str:
        compact = getattr(self.agent, "compact_messages", None)
        history = messages if messages is not None else self.messages
        if compact and len(history) > 40:
            with self._lock:
                kwargs = supported_kwargs(
                    compact, summary_chars=summary_budget_chars(self.context_window_tokens))
                compacted, summary = compact(history, **kwargs)
                history[:] = compacted
            if summary:
                return "[context compacted]"
        return ""
