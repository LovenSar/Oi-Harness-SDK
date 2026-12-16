#!/usr/bin/env python3
"""CTF-Cortex 执行层（L1）——DESIGN_fusion.md §9 契约执行器 + §3.3/§18.2 UCT。

契约（§9）：输入 context_seed.json + task.json + 凭据 env；
输出 result.json(schema 3) + blackboard.json（含 trials 统计）。
可独立部署（CTFY-0001 平台托管）；种子是图的只读投影（无图依赖）。

制度要点：
- P-23 根因固化：LLM_MAX_TOKENS 默认 65536（对齐设置图的单次输出上限）
- §18.2 [TRIAL] 行：模型只声明试验，reward 由 signal() 确定性判定（不信自评）
- §3.3 UCT：未试 technique 优先；已试按 conf + C·sqrt(lnN/n)
- §24 R1：assigned=uct|model 落进 trials（收割时区分因果/相关证据）
"""
from __future__ import annotations
from contextvars import ContextVar
import codecs, http.client, json, locale, math, os, re, shlex, shutil, signal as signals, socket, sqlite3, stat, subprocess, sys, tempfile, time, uuid
import threading
import hashlib
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse

_AGENT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = (_AGENT_DIR.parents[3] if _AGENT_DIR.parts[-4:] == ("harness", "src", "adapters", "ctf")
              else _AGENT_DIR)
_SOURCE_ROOT = _REPO_ROOT / "harness" / "src"
if _SOURCE_ROOT.is_dir() and str(_SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(_SOURCE_ROOT))

_CHAMPION_TO_OI_ENV = (
    ("CHAMPION_BUDGET_WARN_THRESHOLDS", "OI_BUDGET_WARN_THRESHOLDS"),
    ("CHAMPION_CONTEXT_WINDOW_WARNING_RATIO", "OI_CONTEXT_WINDOW_WARNING_RATIO"),
    ("CHAMPION_CONTEXT_WINDOW_BLOCKING_RATIO", "OI_CONTEXT_WINDOW_BLOCKING_RATIO"),
    ("CHAMPION_CONTEXT_WINDOW_DANGER_RATIO", "OI_CONTEXT_WINDOW_DANGER_RATIO"),
    ("CHAMPION_CONTEXT_WINDOW_TOKENS", "OI_CONTEXT_WINDOW_TOKENS"),
    ("CHAMPION_MICRO_COMPACT_MIN_CHARS", "OI_MICRO_COMPACT_MIN_CHARS"),
    ("CHAMPION_MICRO_COMPACT_KEEP_RECENT", "OI_MICRO_COMPACT_KEEP_RECENT"),
    ("CHAMPION_MICRO_COMPACT_IDLE_SECS", "OI_MICRO_COMPACT_IDLE_SECS"),
    ("CHAMPION_ANOMALY_ALERTS", "OI_ANOMALY_ALERTS"),
    ("CHAMPION_PLAN_MODE", "OI_PLAN_MODE"),
    ("CHAMPION_PLAN_SKIP", "OI_PLAN_SKIP"),
    ("CHAMPION_PLAN_AUTO_APPROVE", "OI_PLAN_AUTO_APPROVE"),
    ("CHAMPION_PERMISSION_MODE", "OI_PERMISSION_MODE"),
    ("CHAMPION_AUTO_GATE_OPEN", "OI_AUTO_GATE_OPEN"),
    ("CTF_REPLAN_MAX", "OI_REPLAN_MAX"),
    ("CTF_REPLAN_MIN_GAP", "OI_REPLAN_MIN_GAP"),
    ("CTF_REPLAN_STAGNATION_TURNS", "OI_REPLAN_STAGNATION_TURNS"),
    ("CTF_REPLAN_FAILURE_COUNT", "OI_REPLAN_FAILURE_COUNT"),
)


def _forward_champion_oi_env() -> None:
    """Forward legacy CTF/CHAMPION_* env knobs to domain-neutral OI_* keys."""
    os.environ.setdefault("OI_LEGACY_APP_DIR", "TPCTF-Agent")
    for src, dst in _CHAMPION_TO_OI_ENV:
        if src in os.environ and dst not in os.environ:
            os.environ[dst] = os.environ[src]


_forward_champion_oi_env()

from oi_core.storage.atomic import (atomic_json, parse_env_file, read_artifact,
                             redact as _base_redact, resolve_env_path,
                             trial_records)
from adapters.ctf.http_support import HTTP_TIMING, current_timing, request_json


def _current_platform_token() -> str:
    token_env = str(os.environ.get("CTF_PLATFORM_TOKEN_ENV") or
                    "BENCHMARK_TOKEN").strip()
    return os.environ.get(token_env, "")


def redact(value: Any, secrets=()) -> Any:
    """Redact general secrets plus the token selected for this platform run."""
    extra = ([secrets] if isinstance(secrets, str)
             else list(secrets or ()))
    token = _current_platform_token()
    if token:
        extra.append(token)
    return _base_redact(value, extra)

try:
    from oi_core.process_lifetime import WINDOWS_SHELL_GATE, WindowsProcessJob
except ImportError:
    WINDOWS_SHELL_GATE = WindowsProcessJob = None

try:
    from oi_core.resources.spill import spill_output
    from oi_core.budget import (BudgetCheckpointError, CheckpointedRequestBudget,
                                      RequestAttemptBudget, estimate_request_tokens)
    from oi_core.context import compact_messages
    from oi_core.contracts import RunStatus, SessionSpec, ToolResult
    from oi_core.gateway_headers import gateway_session_headers
    from oi_core.errors import ModelRequestError
    from oi_core.file_versions import FileVersionManager, resolve_workspace_path
    from adapters.ctf.provider import CTFModelAdapter, CTFToolExecutor
    from adapters.ctf.ctf_submission import SubmissionState
    from adapters.ctf.ctf_run_adapter import CTFRunAdapter
    from adapters.ctf.ctf_blackboard import Blackboard
    from adapters.ctf.ctf_context import (
        CTFToolContext, DomainServices, RunLimits)
    from adapters.ctf.ctf_tools import ToolBinding
    from adapters.ctf.ctf_tools import registry as _ctf_tools_registry
    from adapters.ctf.ctf_tools import _support as _ctf_tools_support
    from adapters.ctf.ctf_tools import files as _ctf_tools_files
    from adapters.ctf.ctf_tools import shell as _ctf_tools_shell
    from adapters.ctf.ctf_tools import browser as _ctf_tools_browser
    from adapters.ctf.ctf_tools import knowledge as _ctf_tools_knowledge
    from adapters.ctf.ctf_platform import (
        MessageBudget, available_platform_tools,
        case_card_tags as _platform_case_card_tags,
        is_reverse_challenge as _platform_is_reverse_challenge,
        read_task as _platform_read_task,
        render_fleet_status as _platform_fleet_status,
        send_agent_message as _platform_send_message,
        task_with_tags as _platform_task_with_tags)
    from oi_core.task_driver import TaskDriver
    from adapters.ctf.ctf_journal import (CTFJournalError, CTFRunJournal,
                                                   CTFWorkspaceLease)
    from adapters.ctf.ctf_runtime import (
        DEFAULT_CTF_RUN_TIMEOUT_SECONDS, RuntimeDeadlineUnknownError,
        ctf_task_fingerprint, ctf_task_fully_solved,
        prepare_ctf_run_deadline, run_timeout_limit,
    )
    from adapters.ctf.ctf_config import (
        build_run_limits as _config_build_limits,
        context_window_limit as _config_context_window_limit,
        model_token_limit as _config_model_token_limit,
        turn_limit as _config_turn_limit,
    )
    from adapters.ctf import ctf_prompt as _ctf_prompt  # noqa: F401
    from adapters.ctf import ctf_result as _ctf_result  # noqa: F401
    from adapters.ctf import ctf_usage as _ctf_usage
    from adapters.ctf import ctf_tool_calls as _ctf_tool_calls
    from adapters.ctf import ctf_model_client as _ctf_model_client
    from adapters.ctf.ctf_strategy import (
        DEFAULT_EXPLORATION, pick_technique,
    )
    from adapters.ctf.ctf_strategy import record_trial as strategy_record_trial
    from adapters.ctf.ctf_planner import (
        ctf_planner_message, has_ctf_planner_message, run_ctf_planner,
    )
    from oi_core.deadlines import schedule_deadline_cancellation
    from oi_core.engine import AgentRuntime
    from oi_core.model_limits import (FALLBACK_CONTEXT_WINDOW_TOKENS,
                                           resolve_context_window)
    from oi_core.note_memory import (append_tool_line, ensure_original_prompt,
                                           read_note_summary)
    from adapters.ctf.verifier import prompt_snapshot
    from oi_core.orchestration import (
        MAX_MESSAGE_CHARS, MESSAGE_KINDS,
        send_message as deliver_agent_message,
    )
    from oi_core.policy import CapabilityPolicy
    from oi_core.planner import format_plan, initial_plan, should_replan
    from oi_core.state import RuntimeState
    from oi_core.tools import TOOL_SPECS, read_only_tool_names
    from oi_core.tools import validate_tool_call as registry_validate
    from adapters.ctf.tools import CTF_TOOL_SPECS, validate_ctf_call
    from oi_core.verifier import answer_error as verified_answer_error
    from adapters.ctf.verifier import normalize_ctf_answer as normalize_answer, submission_value
    from adapters.ctf.verifier import is_placeholder_flag
    from oi_core.storage_common import RuntimeStoreError
    # 内核通用表叠加 CTF 域内表；域内规格由 adapter 装配点注入运行时。
    TOOL_SPECS = {**TOOL_SPECS, **CTF_TOOL_SPECS}
except ImportError:  # degraded image or an incomplete local install
    spill_output = compact_messages = format_plan = initial_plan = should_replan = None
    append_tool_line = None
    gateway_session_headers = None
    RuntimeState = None
    CTFJournalError = CTFRunJournal = CTFWorkspaceLease = None
    BudgetCheckpointError = CheckpointedRequestBudget = None
    RequestAttemptBudget = estimate_request_tokens = None
    AgentRuntime = CTFModelAdapter = CTFToolExecutor = None
    resolve_context_window = None
    FALLBACK_CONTEXT_WINDOW_TOKENS = 262_144
    ensure_original_prompt = prompt_snapshot = read_note_summary = None
    CTFRunAdapter = None
    Blackboard = None
    CTFToolContext = DomainServices = RunLimits = None
    ToolBinding = None
    _ctf_tools_support = _ctf_tools_files = _ctf_tools_shell = None
    _ctf_tools_browser = None
    _ctf_tools_knowledge = None
    _ctf_tools_registry = None
    MessageBudget = available_platform_tools = None
    _platform_case_card_tags = None
    _platform_is_reverse_challenge = None
    _platform_read_task = _platform_fleet_status = _platform_send_message = None
    _platform_task_with_tags = None
    read_only_tool_names = None
    TaskDriver = None
    DEFAULT_CTF_RUN_TIMEOUT_SECONDS = 7 * 60 * 60
    RuntimeDeadlineUnknownError = ValueError
    ctf_task_fingerprint = ctf_task_fully_solved = None
    ctf_planner_message = has_ctf_planner_message = run_ctf_planner = None
    pick_technique = strategy_record_trial = None
    _config_build_limits = _config_context_window_limit = None
    _config_model_token_limit = None
    _config_turn_limit = None
    _ctf_prompt = None
    _ctf_result = None
    _ctf_usage = None
    _ctf_tool_calls = None
    _ctf_model_client = None
    DEFAULT_EXPLORATION = None
    prepare_ctf_run_deadline = run_timeout_limit = None
    schedule_deadline_cancellation = None
    CapabilityPolicy = None
    RunStatus = SessionSpec = ToolResult = None
    ModelRequestError = None
    FileVersionManager = None
    resolve_workspace_path = None
    TOOL_SPECS = {}
    CTF_TOOL_SPECS = {}
    registry_validate = None
    validate_ctf_call = None
    verified_answer_error = is_placeholder_flag = normalize_answer = None
    submission_value = None
    SubmissionState = None
    MAX_MESSAGE_CHARS = 800
    MESSAGE_KINDS = frozenset({"note", "question", "answer"})
    deliver_agent_message = None


def _load_env_file(path: Path):
    """Load a minimal KEY=VALUE file without overriding the process env."""
    for key, value in parse_env_file(path).items():
        os.environ.setdefault(key, value)


def _load_local_env():
    """Make the repository-local .env available to direct local runs.

    Only the file beside this script is read.  The hosted container does not
    copy .env, and a challenge-controlled workdir must not be able to inject
    runtime variables.  Existing process variables always win.
    """
    if os.environ.get("CTF_ROUTER_MANAGED_SUBMISSION") == "1":
        return
    path = _REPO_ROOT / ".env"
    if path.is_file():
        _load_env_file(path)


class RuntimeStateRecoveryError(ValueError):
    """An existing CTF checkpoint cannot safely be resumed or replaced."""


def _resume_runtime_state(path: Path, challenge_id: str):
    if RuntimeState is None:
        return None
    try:
        state = RuntimeState.from_dict(read_artifact(path))
    except FileNotFoundError:
        return None
    except Exception:
        raise RuntimeStateRecoveryError(
            "existing runtime_state.json is unreadable or invalid") from None
    if state.stop_reason == "done":
        return None
    if state.challenge_id != challenge_id:
        raise RuntimeStateRecoveryError(
            "runtime_state.json belongs to another unfinished challenge")
    if state.stop_reason != "needs_reconciliation" and not state.pending_reconciliation:
        state.stop_reason = ""
    return state


def _unresolved_runtime_state(path: Path):
    """Return any durable CTF state that must block a fresh or resumed run."""
    try:
        value = read_artifact(path)
    except FileNotFoundError:
        return None
    except Exception:
        return {"_runtime_state_invalid": True}
    if not isinstance(value, dict):
        return {"_runtime_state_invalid": True}
    if RuntimeState is not None:
        try:
            value = RuntimeState.from_dict(value).to_dict()
        except Exception:
            return {"_runtime_state_invalid": True}
    pending = value.get("pending_reconciliation")
    if value.get("stop_reason") != "needs_reconciliation" and not pending:
        return None
    return value


def _persisted_runtime_mode(path: Path):
    """读取已存在检查点记录的运行模式，文件缺失或损坏时返回 None。

    仅用于识别来自已裁撤 v2 内核的残留检查点（E12 迁移提示）；不再据此把
    默认入口路由回任何旧模式。
    """
    try:
        value = read_artifact(path)
    except FileNotFoundError:
        return None
    except Exception:
        return None
    label = value.get("runtime")
    return label if label in {"v1", "v2", "core"} else None


_load_local_env()
_forward_champion_oi_env()


def _env_path(name: str, default: str) -> Path:
    """Resolve a configured path; relative values belong to the repo root."""
    return resolve_env_path(name, default, _REPO_ROOT)


LLM_SESSION_ID = os.environ.get("LLM_SESSION_ID") or uuid.uuid4().hex
WORK_DIR = Path(os.environ.get("CTFY_WORK_DIR", "/ctfy/work"))
RESULT_PATH = WORK_DIR / "result.json"
BLACKBOARD = WORK_DIR / "blackboard.json"
KB_DIR = (
    _ctf_tools_knowledge.kb_dir()
    if _ctf_tools_knowledge is not None
    else _env_path("CTFY_KB_DIR", "/app/knowledge")
)
# flag 形状正则归 ctf_tool_calls；这里仅再导出供 signal/harvest/提交侧复用。
FLAG_RE = (_ctf_tool_calls.FLAG_RE if _ctf_tool_calls is not None
           else re.compile(r'(?:FLAG|flag|CTF|ctf|HTB|htb)\{[^}\s{}"\']{4,200}\}'))
WORKER_FLAGS_FILE = "flags.json"
WORKER_EVIDENCE_FILE = "worker_evidence.jsonl"

# P-23 固化：推理模型 max_tokens 是"思考+输出"总预算；8000 会导致 content 恒空
LLM_MAX_TOKENS = int(os.environ.get("LLM_MAX_TOKENS", "65536"))
LLM_TIMEOUT = int(os.environ.get("LLM_TIMEOUT", "240"))
# 默认不限轮次：何时停止由模型自己判断（DONE/验证通过），调用方可用
# CHAMPION_MAX_TURNS 显式设上限。旧默认 50 会在长题中途把 worker 掐断。
MAX_TURNS = int(os.environ.get("CHAMPION_MAX_TURNS", "0"))
# 工具输出进消息窗口的预览上限；超出部分原生 spill 到 artifacts/，
# 消息里只留引用头+预览，模型用 read_file 自取全文，避免上下文撑爆。
TOOL_OUTPUT_PREVIEW_CHARS = int(
    os.environ.get("CHAMPION_TOOL_OUTPUT_PREVIEW_CHARS", "2000"))
DRY_RUN = os.environ.get("CTFY_EVAL_DRY_RUN", "") == "1"
UCT_C = DEFAULT_EXPLORATION or 1.4  # 唯一来源：ctf_strategy.DEFAULT_EXPLORATION
_tool_history: list[str] = []
_SUBMISSION_STATE = ContextVar("champion_submission_state", default=None)
_RUNTIME_TASK_CTX = ContextVar("champion_runtime_task", default=None)


class _LegacySubmissionState:
    """Degraded-image fallback; the real type lives in oi_core."""

    def __init__(self):
        self.max_rejections = 3
        self.attempt_counts = {}
        self.exhausted = set()

    def can_submit(self, question_id):
        return question_id not in self.exhausted

    def mark_exhausted(self, question_id):
        self.exhausted.add(question_id)

    def record_rejection(self, question_id):
        self.attempt_counts[question_id] = self.attempt_counts.get(question_id, 0) + 1
        if self.attempt_counts[question_id] >= self.max_rejections:
            self.exhausted.add(question_id)
            return True
        return False

    def reset(self):
        self.attempt_counts.clear()
        self.exhausted.clear()

    def restore(self, task, invocations):
        self.reset()


def _submission_state():
    state = _SUBMISSION_STATE.get()
    if state is None:
        cls = SubmissionState if SubmissionState is not None else _LegacySubmissionState
        state = cls()
        _SUBMISSION_STATE.set(state)
    return state


def _new_submission_state(task):
    if SubmissionState is not None:
        return SubmissionState.for_task(task)
    return _LegacySubmissionState()


def __getattr__(name):
    # Compatibility accessors for older tests and probes; the values live in
    # the per-context run state, not in shared module-level containers.
    if name == "_attempt_counts":
        return _submission_state().attempt_counts
    if name == "_exhausted_questions":
        return _submission_state().exhausted
    if name == "_RUNTIME_TASK":
        return _RUNTIME_TASK_CTX.get()
    if name == "last_reasoning":
        return _default_model_client().reasoning.get() if _ctf_model_client is not None else ""
    raise AttributeError(name)
MAX_AGENT_MESSAGES = 40
_AGENT_MESSAGES = {"sent": 0}
_AGENT_MESSAGES_LOCK = threading.Lock()
# 用量记账与请求级 ledger 归 ctf_usage；这里仅再导出兼容访问点。
if _ctf_usage is not None:
    CACHE_READ_FIELDS = _ctf_usage.CACHE_READ_FIELDS
    CACHE_READ_DETAIL_FIELDS = _ctf_usage.CACHE_READ_DETAIL_FIELDS
    CACHE_MISS_FIELDS = _ctf_usage.CACHE_MISS_FIELDS
    _MODEL_USAGE_ACTIVE = _ctf_usage.default_meter.active_var
else:
    CACHE_READ_FIELDS = CACHE_READ_DETAIL_FIELDS = CACHE_MISS_FIELDS = ()
    _MODEL_USAGE_ACTIVE = ContextVar("champion_model_usage_active", default=False)
# 模块级兼容状态；core 路径的 OOB/MCP 状态由 CTFToolContext
# 显式持有（ctx.oob_state / ctx.mcp_client），见 ctf_tools/browser.py。
_mcp_client = None
_oob_proc = None
_oob_raw = Path("/tmp/oob_raw.txt")


def start_oob():
    """§9 工具面：interactsh 带外检测（盲 SSRF/SQLi/XSS）。不可用则优雅降级。"""
    global _oob_proc, _oob_raw
    if _ctf_tools_browser is None:
        return
    state = _ctf_tools_browser.OobState(proc=_oob_proc, raw_path=_oob_raw)
    _ctf_tools_browser.start_oob_state(state, environ=os.environ,
                                       raw_path=_oob_raw)
    _oob_proc = state.proc
    _oob_raw = state.raw_path


def oob_tool(action):
    if _ctf_tools_browser is None:
        return ("OOB unavailable (no interactsh or outbound blocked). "
                "Use time-based detection.")
    state = _ctf_tools_browser.OobState(proc=_oob_proc, raw_path=_oob_raw)
    return _ctf_tools_browser.oob_on_state(state, action)


def mcp_call(name, arguments=None):
    """Call a tool on the platform's Streamable HTTP MCP endpoint."""
    global _mcp_client
    if _ctf_tools_browser is None:
        return "Error: MCP unavailable (runtime tools are unavailable)"
    text, client = _ctf_tools_browser.mcp_invoke(
        name, arguments, task=read_task(), worker=worker_mode(),
        redact=redact, client=_mcp_client, environ=os.environ)
    _mcp_client = client
    return text


def log(msg):
    msg = redact(str(msg))
    try:
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)
    except UnicodeEncodeError:
        print(f"[{time.strftime('%H:%M:%S')}] "
              f"{str(msg).encode('ascii', 'replace').decode()}", flush=True)


# ── 黑板（含 trials——收割的数据源）────────────────────────────────────────
def load_bb() -> dict:
    """从显式黑板对象读回归一化数据；保留模块级签名供 core 装配与既有测试使用。"""
    if Blackboard is None:
        return {"findings": [], "credentials": [], "failed_paths": [],
                "hints": [], "trials": {}}
    return Blackboard.load(
        BLACKBOARD, redact=redact, atomic_json=atomic_json,
        read_artifact=read_artifact, trial_records=trial_records).as_dict()


def save_bb(bb):
    """截断并落盘黑板；归一化与截断规则由 Blackboard 统一持有。"""
    if Blackboard is None:
        return
    Blackboard(BLACKBOARD, bb, redact=redact, atomic_json=atomic_json,
               read_artifact=read_artifact,
               trial_records=trial_records).save()


def _case_card_tags(challenge_id) -> list[str]:
    """The platform task carries no tags; the case card records them."""
    if _platform_case_card_tags is None:
        return []
    return _platform_case_card_tags(str(challenge_id), load_case_card=load_case_card)


def _task_with_tags(task) -> dict:
    """Fill an empty tag list from the case card for every prompt consumer."""
    if _platform_task_with_tags is None:
        return task if isinstance(task, dict) else {}
    return _platform_task_with_tags(task, tags_fn=_case_card_tags)


def set_runtime_task(task):
    """Use the task passed to run_agent instead of re-reading task.json.

    The router worker keeps the router envelope in task.json, so a worker-mode
    submit_flag would otherwise validate against an empty question list.
    """
    _RUNTIME_TASK_CTX.set(dict(task) if isinstance(task, dict) else None)


def worker_mode() -> bool:
    return os.environ.get("CTFY_WORKER_MODE", "") == "1"


def read_task():
    if _platform_read_task is None:
        runtime_task = _RUNTIME_TASK_CTX.get()
        if runtime_task is not None:
            return _task_with_tags(runtime_task)
        try:
            return _task_with_tags(read_artifact(WORK_DIR / "task.json"))
        except Exception:
            return {}
    return _platform_read_task(
        runtime_task=_RUNTIME_TASK_CTX.get(), read_artifact=read_artifact,
        work_dir=WORK_DIR, tags_fn=_case_card_tags)


def enrich_task(task):
    """平台题目状态补齐已下沉到模型：底座不再代为拉取平台实例字段。

    平台字段（choices、作答次数、解锁状态）属于具体平台的运行时契约，模型
    按任务书给出的平台文档与凭据自行获取并自适应。此函数保留为透传垫片，
    使既有调用点无需改动。
    """
    return task


# ── signal()：确定性进展评估（§3.3——不信 LLM 自评）────────────────────────
def signal(prev_bb: dict, new_output: str, tool: str) -> float:
    """0=无果 / 0.5=有进展 / 1=flag 或可利用链命中。纯代码判定。"""
    candidates = FLAG_RE.findall(new_output or "")
    if candidates:
        if is_placeholder_flag is None or any(not is_placeholder_flag(item)
                                              for item in candidates):
            return 1.0
        new_output = FLAG_RE.sub("", new_output)
    if tool == "submit_flag" and ("✅" in (new_output or "")):
        return 1.0
    bb = load_bb()
    grew = (len(bb["findings"]) > len(prev_bb.get("findings", []))
            or len(bb["credentials"]) > len(prev_bb.get("credentials", [])))
    if grew:
        return 0.5
    interesting = re.search(r"(?:200 OK|30[12]|sql|syntax|error|unauthorized|admin|"
                            r"root:|uid=|shadow|私钥|BEGIN (?:RSA )?PRIVATE KEY|"
                            r"flag\{)", (new_output or ""), re.I)
    return 0.5 if interesting else 0.0


def _spill_tool_output(text, root, tool, turn):
    """adapter 封装：复用原生 spill，仅把预览阈值接成可配置。"""
    return spill_output(text, root, tool, turn, limit=TOOL_OUTPUT_PREVIEW_CHARS)


def harvest_output(bb: dict, output: str):
    output = redact(output)
    # 收紧：值须为紧凑 token（4-48 位受限字符集）——杜绝把 minified JS 碎片当凭据
    for pattern in (r"\b(?:password|passwd|pwd|apikey|secret)\b[=:\s]+[\"']?([A-Za-z0-9_@!#$%^&+=-]{4,48})",
                    r"\b(?:user|username|login)\b[=:\s]+[\"']?([A-Za-z0-9_.@-]{3,32})"):
        for m in re.findall(pattern, output, re.IGNORECASE):
            if m and not re.search(r"[{}\\\"';]|\bHTTP\b", m):
                e = {"value": m[:50], "source": "tool_output"}
                if e not in bb["credentials"]:
                    bb["credentials"].append(e)
    for line in output.split("\n"):
        if "/tcp" in line and "open" in line:
            port = line.split("/")[0].strip()
            svc = line.split()[2] if len(line.split()) > 2 else "unknown"
            e = {"type": "port", "host": "", "port": port, "service": svc}
            if e not in bb["findings"]:
                bb["findings"].append(e)
    for url in re.findall(r'https?://[^\s<>"\']{5,200}', output):
        e = {"type": "url", "value": url[:200]}
        if e not in bb["findings"]:
            bb["findings"].append(e)
    # 通用文件线索：剔除 URL 后抽带目录的路径与常见扩展名裸文件名（题型无关）。
    cleaned = re.sub(r"https?://[^\s<>\"']+", " ", output)
    file_paths = set()
    for m in re.findall(r"(?:[A-Za-z0-9_.-]+/){1,8}[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,6}", cleaned):
        file_paths.add(m[:160])
    for m in re.findall(r"\b[A-Za-z0-9_-]+\.(?:txt|php|phtml|conf|config|bak|old|env|key|pem|db|sqlite|sql|ini|log|json|xml|yml|yaml)\b", cleaned):
        file_paths.add(m[:160])
    for path in sorted(file_paths):
        # 剔除版本号（Apache/2.4.54）、本地 artifact 路径等非目标线索噪声。
        if re.match(r"^[A-Za-z][A-Za-z-]*/\d+(?:\.\d+)*$", path):
            continue
        if re.match(r"^(?:application|text|image|audio|video|multipart|message|font)/", path):
            continue
        if "artifacts/" in path or "app/cases/" in path:
            continue
        if re.search(r"\d+-bash-[0-9a-f]+\.txt$", path):
            continue
        e = {"type": "file", "value": path}
        if e not in bb["findings"]:
            bb["findings"].append(e)
    for f in FLAG_RE.findall(output):
        e = {"type": "flag_candidate", "value": f}
        if e not in bb["hints"]:
            bb["hints"].append(e)


def publish_worker_candidate(question_id: str, value: Any,
                             evidence: str = "",
                             allow_text: bool = False) -> bool:
    """Publish a safe local candidate for Router polling, not platform acceptance.

    Candidate values that contain secrets or change under redaction are refused.
    Evidence and existing flag records are redacted before they are written.
    """
    if not worker_mode() or not isinstance(value, str):
        return False
    candidate = value.strip()
    if not candidate:
        return False
    token = _current_platform_token()
    if token and token in candidate:
        return False
    try:
        safe_candidate = redact(candidate)
    except Exception:
        return False
    if not isinstance(safe_candidate, str) or safe_candidate != candidate:
        return False
    if not allow_text and not FLAG_RE.search(candidate):
        return False
    if is_placeholder_flag is not None and is_placeholder_flag(candidate):
        return False

    question_id = str(question_id or "").strip()
    try:
        safe_question_id = redact(question_id)
        raw_excerpt = str(evidence or candidate)
        excerpt = redact(raw_excerpt)
        if not isinstance(safe_question_id, str) or not isinstance(excerpt, str):
            return False
        if token:
            excerpt = excerpt.replace(token, "[REDACTED]")
    except Exception:
        return False
    excerpt = excerpt[:4000]

    path = WORK_DIR / WORKER_FLAGS_FILE
    existing: list[dict[str, str]] = []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw = raw.get("flags")
        for item in raw if isinstance(raw, list) else []:
            if isinstance(item, str):
                item = {"value": item}
            if not isinstance(item, dict):
                continue
            try:
                item = redact(item)
            except Exception:
                return False
            if not isinstance(item, dict):
                return False
            item_value = str(item.get("value") or item.get("flag") or "").strip()
            if not item_value:
                continue
            existing.append({
                "value": item_value,
                "question_id": str(item.get("question_id") or ""),
                "evidence_ref": str(item.get("evidence_ref") or ""),
            })
    except (OSError, ValueError):
        existing = []

    if not any(item["value"] == candidate
               and item["question_id"] == safe_question_id
               for item in existing):
        existing.append({"value": candidate, "question_id": safe_question_id,
                         "evidence_ref": WORKER_EVIDENCE_FILE})
    try:
        with (WORK_DIR / WORKER_EVIDENCE_FILE).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({
                "question_id": safe_question_id, "value": candidate,
                "evidence": excerpt}, ensure_ascii=False) + "\n")
        atomic_json(path, {"flags": existing})
    except OSError:
        return False
    if append_tool_line is not None:
        append_tool_line(
            WORK_DIR, tool="flag_candidate", status="claimed",
            output=excerpt, values=[candidate])
    return True


# ── UCT（§3.3/§18.2；策略实现已迁至 ctf_strategy）─────────────────────────
def record_trial(bb: dict, pattern: str, assigned: str, reward: float, worked: str = ""):
    if strategy_record_trial is None:
        bb["trials"].setdefault(pattern, {"n": 0, "reward": 0.0,
                                          "assigned": assigned, "worked": worked[:200]})
        return
    strategy_record_trial(bb, pattern, assigned, reward, worked, save=save_bb)


# ── LLM 客户端（实现归 ctf_model_client；此处为兼容薄包装）─────────────────
# P-23：max_tokens 是"思考+输出"总预算；D2：刻意不传 tools 参数（文本协议工具调用）。
# 传输/脱敏/日志/时间/计时/配置在每次调用时从本模块当前取值，保留既有
# patch.object(agent, ...) 注入点；core 装配经 DomainServices 注入客户端。
def _positive_environment_int(name: str, default: int) -> int:
    """Read a positive integer setting; malformed values use the safe default."""
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default
    return max(1, value)


LLM_RETRIES = max(1, int(os.environ.get("LLM_RETRIES", "3")))
LLM_MAX_RETRY_DELAY = 60
# 备用模型：主模型连接/超时连续失败达阈值后切换。默认指向本机 auto-balance
# 网关；部署时可用 LLM_FALLBACK_BASE_URL / LLM_FALLBACK_MODEL 覆盖。
LLM_FALLBACK_BASE_URL = os.environ.get(
    "LLM_FALLBACK_BASE_URL", "http://127.0.0.1:3425").strip()
LLM_FALLBACK_MODEL = os.environ.get(
    "LLM_FALLBACK_MODEL", "group/auto-balance").strip()
LLM_FALLBACK_API_KEY = os.environ.get("LLM_FALLBACK_API_KEY", "").strip()
LLM_FALLBACK_THRESHOLD = _positive_environment_int(
    "LLM_FALLBACK_THRESHOLD", 3)
_FALLBACK_MODEL_CLIENT = None

if _ctf_model_client is not None:
    _MODEL_EVENT_HOOK = _ctf_model_client.ModelEventHook()
    _MODEL_CLIENT = _ctf_model_client.ModelClient(
        meter=_ctf_usage.default_meter,
        transport=request_json,
        session_headers=gateway_session_headers,
        redact=redact,
        log=log,
        environ=os.environ,
        session_id=LLM_SESSION_ID,
        event_hook=_MODEL_EVENT_HOOK,
        timing_var=HTTP_TIMING,
        current_timing=current_timing,
        time_module=time,
        max_tokens=LLM_MAX_TOKENS,
        timeout=LLM_TIMEOUT,
        retries=LLM_RETRIES,
        max_retry_delay=LLM_MAX_RETRY_DELAY,
    )
else:
    _MODEL_EVENT_HOOK = None
    _MODEL_CLIENT = None


def _default_model_client():
    """刷新默认客户端上被 patch 的模块级依赖，并返回实例。"""
    if _MODEL_CLIENT is None:
        raise RuntimeError("model client is unavailable")
    client = _MODEL_CLIENT
    client._transport = request_json
    client._session_headers = gateway_session_headers
    client._redact = redact
    client._log = log
    client._time = time
    client._current_timing = current_timing
    client.retries = LLM_RETRIES
    client.timeout = LLM_TIMEOUT
    client.max_tokens = LLM_MAX_TOKENS
    client.max_retry_delay = LLM_MAX_RETRY_DELAY
    return client


def _fallback_environ():
    """Environment overlay that points the model client at the fallback gateway.

    The broker entries are removed on purpose: a fallback must go straight to
    its own endpoint instead of reusing the primary broker session.
    """
    environ = dict(os.environ)
    for name in ("CORTEX_AGENT_URL", "CORTEX_AGENT_TOKEN"):
        environ.pop(name, None)
    environ["LLM_BASE_URL"] = LLM_FALLBACK_BASE_URL
    environ["LLM_MODEL"] = LLM_FALLBACK_MODEL
    # Local gateways ignore the token, but ModelClient refuses an empty key.
    environ["LLM_API_KEY"] = LLM_FALLBACK_API_KEY or "local"
    return environ


def _fallback_model_client():
    """Lazily build and refresh the fallback model client."""
    global _FALLBACK_MODEL_CLIENT
    if _ctf_model_client is None:
        raise RuntimeError("model client is unavailable")
    if _FALLBACK_MODEL_CLIENT is None:
        _FALLBACK_MODEL_CLIENT = _ctf_model_client.ModelClient(
            meter=_ctf_usage.default_meter,
            transport=request_json,
            session_headers=gateway_session_headers,
            redact=redact,
            log=log,
            environ=_fallback_environ(),
            session_id=LLM_SESSION_ID,
            event_hook=_MODEL_EVENT_HOOK,
            timing_var=HTTP_TIMING,
            current_timing=current_timing,
            time_module=time,
            max_tokens=LLM_MAX_TOKENS,
            timeout=LLM_TIMEOUT,
            retries=LLM_RETRIES,
            max_retry_delay=LLM_MAX_RETRY_DELAY,
        )
    client = _FALLBACK_MODEL_CLIENT
    client._transport = request_json
    client._session_headers = gateway_session_headers
    client._redact = redact
    client._log = log
    client._time = time
    client._current_timing = current_timing
    client.retries = LLM_RETRIES
    client.timeout = LLM_TIMEOUT
    client.max_tokens = LLM_MAX_TOKENS
    client.max_retry_delay = LLM_MAX_RETRY_DELAY
    return client


def _llm_fallback_once(messages, max_tokens, timeout, *, reasoning_effort=None):
    client = _fallback_model_client()
    if reasoning_effort is None:
        return client.once(messages, max_tokens, timeout)
    return client.once(messages, max_tokens, timeout,
                       reasoning_effort=reasoning_effort)


def llm_fallback(messages, max_tokens=None, timeout=None, cancel_event=None,
                 attempt_guard=None, deadline=None, reasoning_effort=None):
    """Call the fallback model through the same retry/transport contract."""
    request_options = {
        "max_tokens": max_tokens, "timeout": timeout,
        "cancel_event": cancel_event, "attempt_guard": attempt_guard,
        "deadline": deadline, "once_fn": _llm_fallback_once,
    }
    if reasoning_effort is not None:
        request_options["reasoning_effort"] = reasoning_effort
    return _fallback_model_client().complete(messages, **request_options)


def set_model_event_hook(hook):
    """Let an interactive harness show provider attempts and retries."""
    _MODEL_EVENT_HOOK.set(hook)


def _model_event(kind, **payload):
    _MODEL_EVENT_HOOK.emit(kind, **payload)


if _ctf_model_client is not None:
    LLMFailure = _ctf_model_client.LLMFailure
    _retry_after_seconds = _ctf_model_client.retry_after_seconds
    _llm_failure_from_message = _ctf_model_client.failure_from_message
    _retryable_llm_error = _ctf_model_client.retryable_llm_error
else:
    LLMFailure = str
    _retry_after_seconds = lambda value: None
    _llm_failure_from_message = lambda error: error
    _retryable_llm_error = lambda error: False


def _llm_failure_from_exception(error):
    if _ctf_model_client is None:
        return LLMFailure(str(error))
    return _ctf_model_client.failure_from_exception(error, redact=redact)


def _remember_reasoning(message):
    _default_model_client().reasoning.remember(message)


def _usage_count(usage, fields):
    return _ctf_usage.usage_count(usage, fields)


def _usage_cache_read(usage):
    return _ctf_usage.usage_cache_read(usage)


def _cache_hit_rate(read_tokens, miss_tokens, input_tokens):
    return _ctf_usage.cache_hit_rate(read_tokens, miss_tokens, input_tokens)


def _record_usage(data):
    _ctf_usage.record_usage(data)


def begin_model_usage():
    _ctf_usage.begin_model_usage()


def end_model_usage():
    _ctf_usage.end_model_usage()


def model_usage_snapshot():
    return _ctf_usage.model_usage_snapshot()


def _begin_usage_attempt():
    _ctf_usage.begin_usage_attempt()


def _finish_usage_attempt():
    _ctf_usage.finish_usage_attempt()


def _usage_totals():
    return _ctf_usage.usage_totals()


def _usage_summary():
    return _ctf_usage.usage_summary()


def _reset_usage_totals():
    _ctf_usage.reset_usage_totals()
    with _AGENT_MESSAGES_LOCK:
        _AGENT_MESSAGES["sent"] = 0


def _tag_model_timing(**fields):
    timing = current_timing()
    if isinstance(timing, dict):
        timing.update(fields)


def _llm_once(messages, max_tokens, timeout, *, reasoning_effort=None):
    client = _default_model_client()
    if reasoning_effort is None:
        return client.once(messages, max_tokens, timeout)
    return client.once(messages, max_tokens, timeout,
                       reasoning_effort=reasoning_effort)


def _merge_model_timing(timing):
    _ctf_usage.merge_model_timing(timing)


def llm(messages, max_tokens=None, timeout=None, cancel_event=None, attempt_guard=None,
        deadline=None, reasoning_effort=None):
    request_options = {
        "max_tokens": max_tokens, "timeout": timeout,
        "cancel_event": cancel_event, "attempt_guard": attempt_guard,
        "deadline": deadline, "once_fn": _llm_once,
    }
    if reasoning_effort is not None:
        request_options["reasoning_effort"] = reasoning_effort
    return _default_model_client().complete(messages, **request_options)



# ── 平台 API ─────────────────────────────────────────────────────────────
def platform_configured():
    """True when a platform endpoint and credentials are present."""
    base_env = str(os.environ.get("CTF_PLATFORM_BASE_ENV") or
                   "BENCHMARK_BASE_URL").strip()
    token_env = str(os.environ.get("CTF_PLATFORM_TOKEN_ENV") or
                    "BENCHMARK_TOKEN").strip()
    return bool((os.environ.get(base_env) and os.environ.get(token_env)) or
                os.environ.get("CORTEX_AGENT_URL") or
                (os.environ.get("CTFY_PLATFORM_URL")
                 and os.environ.get("CTFY_TOKEN")))


def cancellation_stop_reason():
    """Local runs have no platform queue to reconcile after a cancel."""
    if worker_mode() or platform_configured():
        return "needs_reconciliation"
    return "cancelled"


def ctfy_api(method, path, body=None, timeout=30):
    """底座不再代为请求平台接口；模型用 bash(curl) 自行调用。"""
    return {"error": "no_platform", "not_started": True}


def list_submissions(challenge_id, *, limit=100, offset=0):
    """平台提交历史属于平台运行时契约，底座不再代为读取。"""
    return {"error": "no_platform", "not_started": True}



# ── 工具 ─────────────────────────────────────────────────────────────────
# ── 工具 ─────────────────────────────────────────────────────────────────
# shell/files 实现已迁入 adapters.ctf.ctf_tools；这里保留旧签名
# 薄包装，供 core 装配、既有测试与 local_chat 调用。

def _bash_executable():
    return _ctf_tools_shell.bash_executable()


def _decode_tool_output(raw, final=True):
    return _ctf_tools_shell.decode_tool_output(raw, final=final)


def _decode_file_text(data):
    return _ctf_tools_files.decode_file_text(data)


def _normalize_file_content(path: Path, content: str) -> str:
    return _ctf_tools_files.normalize_file_content(path, content)


def _worker_command_boundary(command: str, work_root: Path) -> str:
    return _ctf_tools_shell.worker_command_boundary(
        command, Path(work_root), is_worker=worker_mode())


def _worker_command_guard(command: str, work_root: Path) -> str:
    return _ctf_tools_shell.worker_command_guard(
        command, Path(work_root), is_worker=worker_mode())


def _normalize_shell_command(command: str, work_root: Path) -> str:
    return _ctf_tools_shell.normalize_shell_command(command, Path(work_root))


def _is_recursive_search(command: str) -> bool:
    return _ctf_tools_shell.is_recursive_search(command)


def _work_root(work_dir=None) -> Path:
    return _ctf_tools_support.resolve_work_dir(work_dir, WORK_DIR)


def _workspace_root(work_dir=None) -> Path:
    return _ctf_tools_support.state_work_dir(work_dir, WORK_DIR)


def run_bash(command, timeout=60, cancel_event=None, work_dir=None, tool_history=None):
    return _ctf_tools_shell.run_bash(
        command, timeout=timeout, cancel_event=cancel_event, work_dir=work_dir,
        tool_history=tool_history if tool_history is not None else _tool_history,
        default_work_dir=WORK_DIR, is_worker=worker_mode(),
        logger=log, redact_fn=redact)


def _resolve_workspace_file(path, work_dir):
    return _ctf_tools_files.resolve_workspace_file(path, work_dir)


def _write_tool_artifact(work_root: Path, name: str, text: str) -> Path:
    return _ctf_tools_support.write_tool_artifact(Path(work_root), name, text)


def run_bash_batch(commands, timeout=60, cancel_event=None, work_dir=None,
                   max_parallel=4):
    return _ctf_tools_shell.run_bash_batch(
        commands, timeout=timeout, cancel_event=cancel_event, work_dir=work_dir,
        max_parallel=max_parallel, default_work_dir=WORK_DIR,
        is_worker=worker_mode(), logger=log, redact_fn=redact,
        tool_history=_tool_history)


def read_files(paths, work_dir=None, max_chars=12000):
    return _ctf_tools_files.read_files(
        paths, work_dir=work_dir, max_chars=max_chars,
        default_work_dir=WORK_DIR, redact_fn=redact)


def read_file(path, work_dir=None, include_version=False):
    return _ctf_tools_files.read_file(
        path, work_dir=work_dir, include_version=include_version,
        default_work_dir=WORK_DIR, redact_fn=redact)


def write_file(path, content, work_dir=None, expected_sha256=None):
    return _ctf_tools_files.write_file(
        path, content, work_dir=work_dir, expected_sha256=expected_sha256,
        default_work_dir=WORK_DIR)




def submission_text(call):
    """Accept the answer under any of the names the model tends to use."""
    return submission_value(call) if submission_value is not None else ""


def answer_shape_error(task, qid, answer):
    if verified_answer_error is None:
        return ("Error: answer validation is unavailable because the agent "
                "runtime is not installed.")
    return verified_answer_error(
        task, qid, answer,
        placeholder_check=is_placeholder_flag,
        placeholder_message="Error: placeholder flag rejected; "
                            "obtain the target's real flag.")


def submit_flag(flag, question_id="", *, cancel_event=None, deadline=None):
    """拒绝 Worker 侧提交；答案只能作为候选交给 Router 或本地验证器。"""
    task = read_task()
    error = answer_shape_error(task, question_id or "flag", flag)
    if error:
        return error
    if os.environ.get("CTF_ROUTER_MANAGED_SUBMISSION") == "1":
        return (
            "Error: [not started] this Router-managed Worker cannot submit flags. "
            "Record the evidence-supported candidate with record_answer; the Router "
            "owns submission and reports platform acceptance.")
    return (
        "Error: [not started] Worker submission is disabled. Record the "
        "evidence-supported answer with record_answer for local verification."
    )


def close_browser(browser_state=None):
    if _ctf_tools_browser is None:
        return
    if browser_state is None:
        state = globals().pop("_pw_state", {})
    else:
        state = dict(browser_state)
        browser_state.clear()
        browser_state["page"] = False
    _ctf_tools_browser.close_browser_state(state)


def browser(action, url=None, selector=None, value=None, script=None, *, browser_state=None):
    if _ctf_tools_browser is None:
        return "Browser unavailable. Use curl/ffuf."
    st = globals().setdefault("_pw_state", {}) if browser_state is None else browser_state
    return _ctf_tools_browser.browser_on_state(
        st, action, url=url, selector=selector, value=value, script=script)


# ── 工具调用解析（嵌套 JSON + 换行修复 + 回退链）──────────────────────────
# 工具调用解析族实现归 ctf_tool_calls；这里再导出兼容名（含既有 patch/探针引用点）。
if _ctf_tool_calls is not None:
    _native_tool_call = _ctf_tool_calls.native_tool_call
    _repair_json_newlines = _ctf_tool_calls.repair_json_newlines
    _repair_json_escapes = _ctf_tool_calls.repair_json_escapes
    _infer_tool_call = _ctf_tool_calls.infer_tool_call
    _scan_tool_json = _ctf_tool_calls.scan_tool_json
    DSML_INVOKE_RE = _ctf_tool_calls.DSML_INVOKE_RE
    DSML_INVOKE_OPEN_RE = _ctf_tool_calls.DSML_INVOKE_OPEN_RE
    DSML_MARKER_RE = _ctf_tool_calls.DSML_MARKER_RE
    DSML_PARAM_NAME_RE = _ctf_tool_calls.DSML_PARAM_NAME_RE
    DSML_PARAM_RE = _ctf_tool_calls.DSML_PARAM_RE
    _parse_dsml_tool_call = _ctf_tool_calls._parse_dsml_tool_call
    parse_tool_call = _ctf_tool_calls.parse_tool_call
    _parse_dsml_parameter_calls = _ctf_tool_calls._parse_dsml_parameter_calls
    KNOWN_TOOL_NAMES = _ctf_tool_calls.KNOWN_TOOL_NAMES
    _MARKDOWN_FENCE_RE = _ctf_tool_calls._MARKDOWN_FENCE_RE
    last_parse_report = _ctf_tool_calls.last_parse_report
    _json_tool_calls = _ctf_tool_calls._json_tool_calls
    _embedded_tool_call = _ctf_tool_calls._embedded_tool_call
    _dsml_calls = _ctf_tool_calls._dsml_calls
    _parse_mode = _ctf_tool_calls._parse_mode
    _parse_tool_calls_inner = _ctf_tool_calls._parse_tool_calls_inner
    parse_tool_calls = _ctf_tool_calls.parse_tool_calls
    _incomplete_tool_response = _ctf_tool_calls.incomplete_tool_response
else:
    _native_tool_call = lambda message: None
    _repair_json_newlines = lambda s: s
    _repair_json_escapes = lambda s: s
    _infer_tool_call = lambda obj: None
    _scan_tool_json = lambda text: None
    DSML_INVOKE_RE = DSML_INVOKE_OPEN_RE = DSML_MARKER_RE = None
    DSML_PARAM_NAME_RE = DSML_PARAM_RE = None
    _parse_dsml_tool_call = lambda text: None
    parse_tool_call = lambda response: None
    _parse_dsml_parameter_calls = lambda text: []
    KNOWN_TOOL_NAMES = frozenset()
    _MARKDOWN_FENCE_RE = None
    last_parse_report = {}
    _json_tool_calls = lambda text: None
    _embedded_tool_call = lambda text: None
    _dsml_calls = lambda text: []
    _parse_mode = lambda text, calls: "none"
    _parse_tool_calls_inner = lambda response: []
    parse_tool_calls = lambda response: []
    _incomplete_tool_response = lambda text: False


# The read-only set decides whether a multi-call batch is allowed. TOOL_SPECS
# already carries the CTF domain tools, so kb_search and read_case_dossier
# belong here: otherwise a batch of two read-only calls is rejected as a
# mixed write batch.
READ_ONLY_TOOLS = (read_only_tool_names(TOOL_SPECS)
                   if read_only_tool_names else frozenset())


def tool_call_error(call):
    # 内核通用工具走内核校验；未命中的域内工具转交 CTF 适配器校验。
    error = registry_validate(call)
    if error and "unknown tool" in error and validate_ctf_call is not None:
        error = validate_ctf_call(call)
    return error


TRIAL_RE = re.compile(r'\[TRIAL\]\s+(\S+)\s+assigned=(uct|model)\s+reward=([012](?:\.5)?)')
FORMAT_REMINDER = ('Output exactly one complete tool call now. Use either '
                   '{"tool":"bash","command":"curl -sS -k <in-scope URL>/"} '
                   'or one full DSML invoke block with its parameter inside. No prose.')
FORMAT_REMINDER_HARD = ('Stop describing. Emit one complete tool call: '
                        '{"tool":"bash","command":"..."} or a full DSML invoke block.')


# ── 系统提示词（§18.2：试验场格式 + 种子投影 + 知识卡）────────────────────
# 知识库/案卷实现已迁入 adapters.ctf.ctf_tools.knowledge；这里只保留
# 同签名薄包装，供 prompt 装配、core 工具绑定与既有测试使用。

KNOWLEDGE_CHARS = (_ctf_tools_knowledge.KNOWLEDGE_CHARS
                   if _ctf_tools_knowledge is not None else 5200)
CARD_ALIASES = (_ctf_tools_knowledge.CARD_ALIASES
                if _ctf_tools_knowledge is not None else {})


def load_seed() -> dict:
    if _ctf_tools_knowledge is None:
        return {}
    return _ctf_tools_knowledge.load_seed(WORK_DIR, read_artifact_fn=read_artifact)


def _kb_key(value) -> str:
    return _ctf_tools_knowledge._kb_key(value)


def _resolve_card(key: str, cards: dict) -> str | None:
    return _ctf_tools_knowledge._resolve_card(key, cards)


def _kb_cards() -> dict:
    return _ctf_tools_knowledge._kb_cards(KB_DIR)


def load_relevant_knowledge(tags, description, category) -> str:
    if _ctf_tools_knowledge is None:
        return ""
    return _ctf_tools_knowledge.load_relevant_knowledge(
        tags, description, category, kb_root=KB_DIR)


def load_case_card(challenge_id) -> str:
    if _ctf_tools_knowledge is None:
        return ""
    return _ctf_tools_knowledge.load_case_card(challenge_id, kb_root=KB_DIR)


def load_playbook() -> str:
    if _ctf_tools_knowledge is None:
        return ""
    return _ctf_tools_knowledge.load_playbook(kb_root=KB_DIR)


def _kb_index_path() -> Path:
    return _ctf_tools_knowledge.kb_index_path()


def log_kb_status():
    if _ctf_tools_knowledge is None:
        return
    _ctf_tools_knowledge.log_kb_status(log=log, redact_fn=redact)


def _kb_terms(query: str) -> str:
    return _ctf_tools_knowledge._kb_terms(query)


def kb_search(query, category="auto", limit=5) -> str:
    if _ctf_tools_knowledge is None:
        return "Knowledge base unavailable in this runtime."
    return _ctf_tools_knowledge.kb_search(query, category, limit, redact_fn=redact)


def _dossier_row(con, challenge_id):
    return _ctf_tools_knowledge._dossier_row(con, challenge_id)


def read_case_dossier(challenge_id) -> str:
    if _ctf_tools_knowledge is None:
        return "Dossier unavailable in this runtime."
    current = str(read_task().get("challenge", {}).get("id") or "")
    return _ctf_tools_knowledge.read_case_dossier(
        challenge_id, current_task_id=current, redact_fn=redact)


def _message_budget():
    return MessageBudget(max_messages=MAX_AGENT_MESSAGES,
                         counter=_AGENT_MESSAGES, lock=_AGENT_MESSAGES_LOCK)


def send_agent_message(arguments) -> str:
    """Send a bounded note to the Router or a peer worker through the mailbox."""
    if _platform_send_message is None:
        return "Error: the agent mailbox is unavailable in this runtime."
    return _platform_send_message(
        arguments, deliver=deliver_agent_message,
        mailbox_db=os.environ.get("CTF_MAILBOX_DB", "").strip(),
        sender=os.environ.get("CTF_MAILBOX_ID", "").strip(),
        worker_id=os.environ.get("CTF_WORKER_ID", ""),
        max_chars=MAX_MESSAGE_CHARS, kinds=MESSAGE_KINDS,
        budget=_message_budget())


def fleet_status() -> str:
    """Return the router's current fleet state for the local commander."""
    if _platform_fleet_status is None:
        return "Error: router status is unavailable in this runtime."
    return _platform_fleet_status(
        status_path=os.environ.get("CTF_ROUTER_STATUS", "").strip() or None,
        router_db=os.environ.get("CTF_ROUTER_DB", "").strip())


def configure_platform(tool_call) -> str:
    """平台配置已下沉：竞赛端点与凭据由任务书/环境提供，模型自行适配。"""
    return ("Error: platform configuration is not a harness concern. "
            "Read the platform doc and use the credentials provided in the "
            "environment; drive the platform yourself.")


def _question_line(question) -> str:
    return _ctf_prompt._question_line(question)


REVERSE_PLAYBOOK = _ctf_prompt.REVERSE_PLAYBOOK if _ctf_prompt is not None else ""


def _is_reverse_challenge(ch: Mapping[str, Any]) -> bool:
    if _platform_is_reverse_challenge is None:
        return False
    return _platform_is_reverse_challenge(ch)


def build_system_prompt(task, seed, trials, work_dir=None, extra_tools=()) -> str:
    if _ctf_prompt is None:
        return ("You are an expert CTF solver. Think and report in "
                "Simplified Chinese.")
    deps = _ctf_prompt.PromptDeps(
        worker=worker_mode(),
        task_with_tags=_task_with_tags,
        workspace_root=_workspace_root,
        ensure_original_prompt=ensure_original_prompt,
        prompt_snapshot=prompt_snapshot,
        read_note_summary=read_note_summary,
        load_case_card=load_case_card,
        is_reverse_challenge=_is_reverse_challenge,
        load_playbook=load_playbook,
        load_relevant_knowledge=load_relevant_knowledge,
        knowledge_chars=KNOWLEDGE_CHARS,
        os_name=os.name,
        extra_tool_lines=tuple(extra_tools or ()),
    )
    return _ctf_prompt.build_system_prompt(
        task, seed, trials, work_dir=work_dir, deps=deps)


def _core_initial_plan_enabled(task) -> bool:
    """core 初始计划段开关：任务字段优先，环境变量兜底，默认关闭。"""
    flag = task.get("initial_plan") if isinstance(task, dict) else None
    if flag is None:
        flag = os.environ.get("CHAMPION_INITIAL_PLAN")
    return str(flag or "").strip().lower() in {"1", "on", "true", "yes"}


def _core_initial_plan(task):
    """按显式开关生成 core 初始计划；未开启或 planner 不可用时返回 None。"""
    if initial_plan is None or not _core_initial_plan_enabled(task):
        return None
    try:
        return initial_plan(task)
    except Exception:
        return None


# ── 主循环（UCT 题内搜索 + 收割试验统计）──────────────────────────────────
def turn_limit(task) -> int:
    # Zero means the caller disabled the turn cap (an unattended router run).
    if _config_turn_limit is None:
        return MAX_TURNS
    return _config_turn_limit(task, max_turns=MAX_TURNS)


def model_token_limit(task) -> int | None:
    """Resolve the optional CTF run token budget, with process config taking precedence."""
    if _config_model_token_limit is None:
        return None
    return _config_model_token_limit(task)


def _ctf_resolve_context_window(**kwargs):
    if resolve_context_window is None:
        return None
    try:
        return resolve_context_window(
            env_names=("OI_CONTEXT_WINDOW_TOKENS", "CHAMPION_CONTEXT_WINDOW_TOKENS"),
            **kwargs)
    except TypeError:
        return resolve_context_window(**kwargs)


def context_window_limit(task) -> int | None:
    """Resolve the request context limit from the upstream model catalog."""
    if _config_context_window_limit is None:
        return None
    return _config_context_window_limit(
        task, resolve_context_window=_ctf_resolve_context_window,
        fallback_tokens=FALLBACK_CONTEXT_WINDOW_TOKENS)


def _ctf_core_result(stop_reason: str, started: float,
                     run_timeout_seconds: float | None) -> dict:
    return _ctf_result.core_result(stop_reason, started, run_timeout_seconds)


def _retired_runtime_result(stop_reason: str, started: float, message: str) -> dict:
    """已裁撤运行模式的终态结果：给出明确迁移说明，不静默降级到 core。"""
    result = _ctf_core_result(stop_reason, started, None)
    result["reason"] = message
    return result


def _ctf_journal_error_result(exc, state, started, run_timeout_seconds,
                              max_request_attempts, max_model_tokens):
    """把 journal 装配阶段的 CTFJournalError 转成可恢复的结果 dict。"""
    return _ctf_result.journal_error_result(
        exc, state, started, run_timeout_seconds,
        max_request_attempts, max_model_tokens,
        redact=redact, log=log, state_path=WORK_DIR / "runtime_state.json")


def _ctf_endpoint_identity(value: str) -> str:
    return _ctf_result.endpoint_identity(value)


def _ctf_core_session_metadata(task: Mapping[str, Any]) -> dict[str, Any]:
    """Build a secret-free, versioned identity for a resumable CTF core session."""
    return _ctf_result.build_session_metadata(
        task,
        tool_specs=TOOL_SPECS,
        llm_max_tokens=LLM_MAX_TOKENS,
        llm_retries=LLM_RETRIES,
        llm_timeout=LLM_TIMEOUT,
        context_window_tokens=context_window_limit(task),
        workspace=WORK_DIR,
        session_spec_cls=SessionSpec,
        task_fingerprint=ctf_task_fingerprint,
    )


def _restore_ctf_submission_attempts(task: Mapping[str, Any],
                                    invocations: list[Mapping[str, Any]]) -> None:
    """Rebuild per-question rejection caps from the durable tool ledger."""
    _ctf_result.restore_submission_attempts(_submission_state(), task, invocations)


def _ctf_workspace_lock_result(stop_reason: str, started: float,
                               runtime_mode: str) -> dict:
    return _ctf_result.workspace_lock_result(stop_reason, started, runtime_mode)


def _acquire_ctf_workspace_lease(started: float):
    return _ctf_result.acquire_workspace_lease(
        WORK_DIR, started, lease_cls=CTFWorkspaceLease, log=log,
        runtime_mode=os.environ.get("CHAMPION_RUNTIME", "core"))


_CTF_FAILED_TASK_REASONS = (_ctf_result.FAILED_TASK_REASONS
                             if _ctf_result is not None else frozenset())


def _ctf_task_status(stop_reason: str) -> str:
    return _ctf_result.task_status(stop_reason)


# ── 工具注册表适配层（阶段 D：实现函数体仍在本模块，仅做参数适配）────────────
# 适配函数体内以模块全局名调用实现，既有 patch.object(agent, ...) 注入的
# 替身仍能在运行时拦截；工具实现搬迁由后续 D2-D6 阶段完成。


def _tool_bash(_ctx, call, *, cancel_event=None, deadline=None):
    return run_bash(call.get("command", ""), call.get("timeout", 60),
                    cancel_event=cancel_event)


def _tool_bash_batch(_ctx, call, *, cancel_event=None, deadline=None):
    return run_bash_batch(
        call.get("commands") or [], call.get("timeout", 60),
        cancel_event=cancel_event,
        max_parallel=call.get("max_parallel", 4))


def _tool_read_files(_ctx, call, *, cancel_event=None, deadline=None):
    return read_files(call.get("paths") or [],
                      max_chars=call.get("max_chars", 12000))


def _tool_read_file(_ctx, call, *, cancel_event=None, deadline=None):
    return read_file(call.get("path", ""), include_version=True)


def _tool_write_file(_ctx, call, *, cancel_event=None, deadline=None):
    return write_file(call.get("path", ""), call.get("content", ""),
                      expected_sha256=call.get("expected_sha256"))


def _tool_browser(ctx, call, *, cancel_event=None, deadline=None):
    if _ctf_tools_browser is not None:
        return _ctf_tools_browser.browser_tool(
            ctx, call, cancel_event=cancel_event, deadline=deadline)
    return browser(call.get("action", "navigate"), url=call.get("url"),
                   selector=call.get("selector"), value=call.get("value"),
                   script=call.get("script"), browser_state=ctx.browser_state)


def _tool_oob(ctx, call, *, cancel_event=None, deadline=None):
    if _ctf_tools_browser is not None:
        return _ctf_tools_browser.oob_tool(
            ctx, call, cancel_event=cancel_event, deadline=deadline)
    return oob_tool(call.get("action", "poll"))


def _tool_mcp(ctx, call, *, cancel_event=None, deadline=None):
    if _ctf_tools_browser is not None:
        return _ctf_tools_browser.mcp_tool(
            ctx, call, cancel_event=cancel_event, deadline=deadline)
    return mcp_call(call.get("name", ""), call.get("arguments") or {})


def _tool_kb_search(ctx, call, *, cancel_event=None, deadline=None):
    if _ctf_tools_knowledge is not None:
        return _ctf_tools_knowledge.kb_search_tool(
            ctx, call, cancel_event=cancel_event, deadline=deadline)
    return kb_search(call.get("query", ""), call.get("category", "auto"),
                     call.get("limit", 5))


def _tool_read_case_dossier(ctx, call, *, cancel_event=None, deadline=None):
    if _ctf_tools_knowledge is not None:
        return _ctf_tools_knowledge.read_case_dossier_tool(
            ctx, call, cancel_event=cancel_event, deadline=deadline)
    return read_case_dossier(call.get("challenge_id", ""))


def _tool_send_message(_ctx, call, *, cancel_event=None, deadline=None):
    return send_agent_message(call)


def _tool_fleet_status(_ctx, call, *, cancel_event=None, deadline=None):
    return fleet_status()


_TOOL_HANDLERS = {
    "bash": _tool_bash,
    "bash_batch": _tool_bash_batch,
    "read_files": _tool_read_files,
    "read_file": _tool_read_file,
    "write_file": _tool_write_file,
    "browser": _tool_browser,
    "oob": _tool_oob,
    "mcp": _tool_mcp,
    "kb_search": _tool_kb_search,
    "read_case_dossier": _tool_read_case_dossier,
    "send_message": _tool_send_message,
    "fleet_status": _tool_fleet_status,
}

# 这些工具依赖平台/邮箱/路由状态；按运行环境条件注册（D40/D49）。
_PLATFORM_TOOL_NAMES = frozenset({"send_message", "fleet_status"})


def _build_tool_registry() -> dict:
    # shell/files/browser 实现已在 ctf_tools 模块内直接绑定；其余工具由装配
    # 闭包注入；叠加绑定时保留默认绑定上的 classify 分类钩子。平台工具只
    # 在对应通道/凭据就绪时进入注册表，无平台环境不加载任何平台工具。
    bindings = _ctf_tools_registry.default_bindings() if _ctf_tools_registry else {}
    available = (available_platform_tools(os.environ, worker=worker_mode())
                 if available_platform_tools is not None else frozenset())
    for name, handler in _TOOL_HANDLERS.items():
        if name in _PLATFORM_TOOL_NAMES and name not in available:
            continue
        previous = bindings.get(name)
        classify = getattr(previous, "classify", None)
        bindings[name] = ToolBinding(
            spec=TOOL_SPECS.get(name), run=handler, classify=classify)
    return bindings


def build_ctf_run_adapter(task, state, messages, started, cancel_event=None,
                          browser_state=None, run_lease=None):
    """构造由 TaskDriver 驱动的 CTF 运行级 adapter，服务与工具经显式 ctx 注入。

    目的：把任务身份、代次租约交给 driver，领域循环逻辑收进 adapter。
    """
    if CTFRunAdapter is None:
        raise RuntimeError("agent runtime CTF adapter is unavailable")
    _forward_champion_oi_env()
    seed = load_seed()
    limit = turn_limit(task)
    base_turn = state.turn
    base_model_calls = state.model_calls
    try:
        run_timeout_seconds, deadline_epoch = prepare_ctf_run_deadline(
            task, state, WORK_DIR / "runtime_state.json", started_monotonic=started)
    except BudgetCheckpointError as exc:
        log(f"[!] refusing CTF resume: {exc}")
        raise
    except RuntimeDeadlineUnknownError as exc:
        log(f"[!] refusing CTF resume: {exc}")
        raise
    except ValueError as exc:
        log(f"[!] invalid CTF run deadline: {exc}")
        raise
    except OSError as exc:
        log(f"[!] could not persist CTF run deadline: {exc}")
        raise

    cancel_event = cancel_event or threading.Event()
    timer = None
    if run_timeout_seconds and run_timeout_seconds > 0:
        remaining = deadline_epoch - time.time()
        if remaining <= 0:
            state.stop_reason = "deadline_exceeded"
            state.write(WORK_DIR / "runtime_state.json")
        deadline = time.monotonic() + max(0.0, remaining)
        if schedule_deadline_cancellation is None:
            raise RuntimeError("deadline scheduler is unavailable")
        timer = schedule_deadline_cancellation(cancel_event, deadline)
        adapter_timeout = run_timeout_seconds
        adapter_deadline = deadline_epoch
    else:
        # 不限时：不设取消定时器，停止时机由模型与外部平台窗口决定。
        deadline = None
        adapter_timeout = None
        adapter_deadline = None

    blackboard = Blackboard.load(
        BLACKBOARD, redact=redact, atomic_json=atomic_json,
        read_artifact=read_artifact, trial_records=trial_records)
    if _config_build_limits is not None:
        limits = _config_build_limits(
            task, max_turns=MAX_TURNS, llm_max_tokens=LLM_MAX_TOKENS,
            llm_retries=LLM_RETRIES,
            resolve_context_window=_ctf_resolve_context_window,
            fallback_tokens=FALLBACK_CONTEXT_WINDOW_TOKENS)
    else:
        limits = RunLimits(
            max_turns=limit,
            model_token_limit=model_token_limit(task),
            context_window_limit=context_window_limit(task),
            llm_max_tokens=LLM_MAX_TOKENS,
            llm_retries=LLM_RETRIES,
        )
    fallback_model = None
    if LLM_FALLBACK_MODEL and CTFModelAdapter is not None:
        try:
            _fallback_model_client()
        except Exception as exc:
            log(f"[!] fallback model unavailable: {exc}")
        else:
            fallback_model = CTFModelAdapter(
                lambda history, attempt_guard=None, cancel_event=None,
                       deadline=None, max_tokens=None: llm_fallback(
                    list(history), cancel_event=cancel_event,
                    attempt_guard=attempt_guard, deadline=deadline,
                    max_tokens=max_tokens),
                parse_tool_calls,
                read_only_tools=READ_ONLY_TOOLS,
                max_output_tokens=LLM_MAX_TOKENS,
                reasoning=lambda: _fallback_model_client().reasoning.get(),
                begin_usage=begin_model_usage,
                usage_snapshot=model_usage_snapshot,
            )
    services = DomainServices(
        log=log,
        redact=redact,
        llm=llm,
        parse_tool_calls=parse_tool_calls,
        last_reasoning=lambda: _default_model_client().reasoning.get(),
        begin_model_usage=begin_model_usage,
        end_model_usage=end_model_usage,
        usage_snapshot=model_usage_snapshot,
        retryable_llm_error=_retryable_llm_error,
        should_replan=should_replan,
        run_planner=run_ctf_planner,
        pick_technique=pick_technique,
        record_trial=record_trial,
        signal=signal,
        harvest=harvest_output,
        restore_submissions=_restore_ctf_submission_attempts,
        publish_candidate=publish_worker_candidate,
        submission_text=submission_text,
        submit_flag=submit_flag,
        model_adapter_cls=CTFModelAdapter,
        fallback_model=fallback_model,
        fallback_threshold=LLM_FALLBACK_THRESHOLD,
        runtime_cls=AgentRuntime,
        policy_cls=CapabilityPolicy,
        journal_cls=CTFRunJournal,
        journal_error=CTFJournalError,
        session_metadata=_ctf_core_session_metadata,
        task_status=_ctf_task_status,
        compact_messages=compact_messages,
        planner_message=ctf_planner_message,
        has_planner_message=has_ctf_planner_message,
        estimate_tokens=estimate_request_tokens,
        spill_output=(_spill_tool_output if spill_output is not None else None),
        format_reminder=FORMAT_REMINDER,
        format_reminder_hard=FORMAT_REMINDER_HARD,
        trial_re=TRIAL_RE,
        worker_mode=worker_mode,
    )
    oob_state = None
    if _ctf_tools_browser is not None:
        oob_state = _ctf_tools_browser.OobState()
        _ctf_tools_browser.start_oob_state(oob_state, environ=os.environ)
    ctx = CTFToolContext(
        work_dir=WORK_DIR,
        task=task,
        blackboard=blackboard,
        browser_state=browser_state,
        cancel_event=cancel_event,
        deadline=deadline,
        lease=run_lease,
        limits=limits,
        services=services,
        tool_specs=TOOL_SPECS,
        read_only_tools=READ_ONLY_TOOLS,
        registry=_build_tool_registry(),
        tool_history=_tool_history,
        oob_state=oob_state,
        mcp_client=None,
    )
    return CTFRunAdapter(
        ctx, seed=seed, state=state, messages=messages,
        started=started, limit=limit, base_turn=base_turn,
        base_model_calls=base_model_calls,
        run_timeout_seconds=adapter_timeout, deadline_epoch=adapter_deadline,
        on_close=(timer.cancel if timer is not None else None))


def _run_agent_core(task, seed, bb, state, messages, started, limit,
                    base_turn, base_model_calls, cancel_event=None,
                    browser_state=None, run_lease=None) -> dict:
    """薄编排：构造 adapter，driver 负责任务身份与代次，收尾返回结果。"""
    max_request_attempts = limit * LLM_RETRIES
    max_model_tokens = model_token_limit(task)
    try:
        adapter = build_ctf_run_adapter(
            task, state, messages, started, cancel_event=cancel_event,
            browser_state=browser_state, run_lease=run_lease)
    except BudgetCheckpointError:
        return _ctf_core_result("budget_state_unknown", started, None)
    except RuntimeDeadlineUnknownError:
        return _ctf_core_result("runtime_deadline_unknown", started, None)
    except ValueError:
        return _ctf_core_result("invalid_run_timeout", started, None)
    except OSError:
        return _ctf_core_result("runtime_error", started, None)
    except CTFJournalError as exc:
        return _ctf_journal_error_result(
            exc, state, started, state.run_timeout_seconds,
            max_request_attempts, max_model_tokens)
    return _drive_ctf_task(adapter)


_CTF_TERMINAL_TASK_STATUSES = frozenset({"completed", "cancelled", "failed"})


def _drive_ctf_task(adapter) -> dict:
    """Run the shared driver and keep its generation outcome on the CTF result."""
    store = adapter.journal.store
    existing = store.task_by_request(adapter.session_id, adapter.request_id)
    resume = (existing is not None
              and existing.get("status") not in _CTF_TERMINAL_TASK_STATUSES)
    outcome = TaskDriver(store, adapter).run(resume=resume)
    if outcome.get("reason") == "stale_generation":
        adapter.stop_reason = str(outcome.get("status") or "needs_reconciliation")
    result = adapter.ctf_result()
    usage = _usage_summary()
    result.setdefault("cache_read_tokens", usage["cache_read_tokens"])
    result.setdefault("cache_hit_rate", usage["cache_hit_rate"])
    return result


def run_agent(task, cancel_event=None, *, workspace_lease=None) -> dict:
    """Run one CTF task with browser resources scoped to this invocation."""
    previous_task = _RUNTIME_TASK_CTX.get()
    previous_submission = _SUBMISSION_STATE.set(_new_submission_state(task))
    set_runtime_task(task)
    browser_state: dict = {}
    started = time.monotonic()
    owns_workspace_lease = workspace_lease is None
    run_lease = workspace_lease
    try:
        if owns_workspace_lease:
            run_lease, failure = _acquire_ctf_workspace_lease(started)
            if failure is not None:
                return failure
        return _run_agent(task, cancel_event=cancel_event,
                          browser_state=browser_state, run_lease=run_lease)
    finally:
        try:
            close_browser(browser_state)
        finally:
            set_runtime_task(previous_task)
            _SUBMISSION_STATE.reset(previous_submission)
            if owns_workspace_lease and run_lease is not None:
                run_lease.close()


def _run_agent(task, cancel_event=None, browser_state=None, run_lease=None) -> dict:
    _forward_champion_oi_env()
    started = time.monotonic()
    _reset_usage_totals()
    saved_state = _unresolved_runtime_state(WORK_DIR / "runtime_state.json")
    if saved_state is not None:
        if saved_state.get("_runtime_state_invalid"):
            log("[!] refusing to replace unreadable runtime state")
            return {"answers": {}, "solved": [], "tool_calls_made": 0,
                    "stop_reason": "runtime_state_invalid", "fully_solved": False,
                    "schema_version": 3, "runtime": "core", "turns": 0,
                    "model_calls": 0, "request_attempts": 0,
                    "input_tokens": None, "output_tokens": None,
                    "cache_read_tokens": None, "cache_hit_rate": None,
                    "usage_complete": False,
                    "elapsed_seconds": round(time.monotonic() - started, 3)}
        log("[!] refusing CTF run while an external operation needs reconciliation")
        result = _ctf_core_result(
            "needs_reconciliation", started, saved_state.get("run_timeout_seconds"))
        saved_label = str(saved_state.get("runtime") or "core")
        result["runtime"] = saved_label if saved_label == "core" else "core"
        pending = saved_state.get("pending_reconciliation")
        result["pending_reconciliation"] = (
            [dict(item) for item in pending if isinstance(item, dict)]
            if isinstance(pending, list) else [])
        return result
    seed = load_seed()
    bb = load_bb()
    trials = bb.setdefault("trials", {})
    env_runtime = os.environ.get("CHAMPION_RUNTIME")
    runtime_mode = env_runtime or "core"
    persisted_mode = _persisted_runtime_mode(WORK_DIR / "runtime_state.json")
    if runtime_mode == "v2":
        # v2 内核已裁撤：显式选择时明确报错，不静默降级到 core。
        log("[!] CHAMPION_RUNTIME=v2 is retired; rerun with the default core runtime.")
        return _retired_runtime_result(
            "runtime_v2_retired", started,
            "CHAMPION_RUNTIME=v2 已裁撤：v2 运行内核已移除，请使用默认 core 模式重跑；本次未调用模型。")
    if env_runtime is None and persisted_mode == "v2":
        # 进行中的 v2 旧检查点不得静默续跑，给出可读迁移提示。
        log("[!] runtime_state.json belongs to the retired v2 runtime; refusing to resume it.")
        return _retired_runtime_result(
            "runtime_v2_checkpoint", started,
            "工作目录的 runtime_state.json 来自已裁撤的 v2 内核，无法安全续跑；"
            "请先结项或清空该检查点后用 core 重跑。")
    if runtime_mode == "v1":
        # v1 旧循环已裁撤：显式选择时明确报错，不静默降级到 core。
        log("[!] CHAMPION_RUNTIME=v1 is retired; rerun with the default core runtime.")
        return _retired_runtime_result(
            "runtime_v1_retired", started,
            "CHAMPION_RUNTIME=v1 已裁撤：v1 旧循环已移除，请使用默认 core 模式重跑；本次未调用模型。")
    if env_runtime is None and persisted_mode == "v1":
        # 进行中的 v1 旧检查点不得静默续跑，给出可读迁移提示。
        log("[!] runtime_state.json belongs to the retired v1 runtime; refusing to resume it.")
        return _retired_runtime_result(
            "runtime_v1_retired", started,
            "工作目录的 runtime_state.json 来自已裁撤的 v1 旧循环，无法安全续跑；"
            "请先结项或清空该检查点后用 core 重跑。")
    if runtime_mode != "core":
        log(f"[!] unknown CHAMPION_RUNTIME={runtime_mode!r}; expected core")
        return _retired_runtime_result(
            "runtime_unavailable", started,
            f"未知运行模式 {runtime_mode!r}：仅支持 core（默认）。")
    if AgentRuntime is None or SessionSpec is None or CTFModelAdapter is None \
            or CTFToolExecutor is None or RequestAttemptBudget is None \
            or CheckpointedRequestBudget is None \
            or ctf_planner_message is None or has_ctf_planner_message is None \
            or run_ctf_planner is None or schedule_deadline_cancellation is None \
            or CTFRunJournal is None:
        log("[!] shared runtime unavailable; refusing core fallback")
        return {"answers": {}, "solved": [], "tool_calls_made": 0,
                "stop_reason": "runtime_unavailable", "fully_solved": False,
                "schema_version": 3, "runtime": "core", "turns": 0, "model_calls": 0,
                "request_attempts": 0, "input_tokens": 0, "output_tokens": 0,
                "cache_read_tokens": None, "cache_hit_rate": None,
                "usage_complete": True,
                "elapsed_seconds": round(time.monotonic() - started, 3)}
    challenge_id = str((task.get("challenge") or {}).get("id") or "")
    try:
        state = _resume_runtime_state(WORK_DIR / "runtime_state.json", challenge_id)
    except RuntimeStateRecoveryError as exc:
        log(f"[!] refusing to replace runtime state: {exc}")
        return {"answers": {}, "solved": [], "tool_calls_made": 0,
                "stop_reason": "runtime_state_invalid", "fully_solved": False,
                "schema_version": 3, "runtime": "core",
                "turns": 0, "model_calls": 0, "request_attempts": 0,
                "input_tokens": None, "output_tokens": None,
                "cache_read_tokens": None, "cache_hit_rate": None,
                "usage_complete": False,
                "elapsed_seconds": round(time.monotonic() - started, 3)}
    if state is None and RuntimeState is not None:
        state = RuntimeState(challenge_id=challenge_id)
    if state is not None and not state.plan and initial_plan is not None:
        state.plan = initial_plan(task)
    system_prompt = build_system_prompt(task, seed, trials)
    core_plan = _core_initial_plan(task)
    if core_plan is not None and format_plan is not None:
        system_prompt += "\n\n## Execution Plan\n" + format_plan(core_plan)
    messages = [{"role": "system", "content": system_prompt}]
    limit = turn_limit(task)

    return _run_agent_core(task, seed, bb, state, messages, started, limit,
                           0, 0, cancel_event=cancel_event,
                           browser_state=browser_state, run_lease=run_lease)
