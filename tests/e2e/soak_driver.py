"""崩溃注入长跑的子进程 driver（soak 场景专用，仅测试侧）。

职责：
- 打开真 ``SQLiteRuntimeStore``（WAL + ``synchronous=FULL`` 由内核强制，本脚本不改 PRAGMA）；
- 装配确定性假模型、真写计数器文件的假工具；
- 每个 work unit 一个 ``AgentRuntime(max_turns=1)``，从 checkpoint 续跑同一库、同一会话；
- 在 A/B/C/D 四个崩溃边界上经 journal 包装器写标记文件，等待父进程 ``taskkill``；
  本进程不自行退出、不抛异常模拟崩溃、不 ``os._exit``，退出只能来自父进程强杀或正常跑完。

轮次 / position / tokens_used 一律从库里读（messages、checkpoints、调用账），
driver 内存计数器只用于调度假模型，不作为验收证据。

用法（通常由 soak_crash.py 拉起，也可单独跑测速）：
    python soak_driver.py --run-dir <dir> --rounds <n> --seed <int> \
        --session-id <id> [--plan <plan.json>] [--no-crash]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

# 允许直接 `python tests/e2e/soak_driver.py` 运行：把仓库根加进 sys.path。
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from oi_core.budget import RequestAttemptBudget  # noqa: E402
from oi_core.contracts import (  # noqa: E402
    ModelResponse,
    ToolCall,
    ToolResult,
)
from oi_core.engine.runtime import AgentRuntime  # noqa: E402
from oi_core.policy import AllowAllPolicy  # noqa: E402
from oi_core.storage import SQLiteRuntimeStore  # noqa: E402
from oi_core.tools import ToolEffect, ToolSpec  # noqa: E402

TOOL_NAME = "soak_probe"
FIXED_INPUT_TOKENS = 80
FIXED_OUTPUT_TOKENS = 20
# 充足的 token 上限，仅用于让预算单调累计可观测；不触顶。
MAX_MODEL_TOKENS = 10_000_000
# 标记写出后留给父进程的强杀窗口；醒来继续正常流程，不自杀。
KILL_GRACE_SECONDS = 1.5
# 假工具固定 200 字符输出。
FIXED_OUTPUT = ("soak probe result" + " ") * 12
FIXED_OUTPUT = FIXED_OUTPUT[:200]

BLOCKED_INVOCATION_STATES = ("running", "unknown", "unknown_result_committed")


# ── 计划 ──────────────────────────────────────────────────────────────────────

def load_plan(path: str | None) -> dict[str, Any]:
    if not path:
        return {"rounds": 0, "crashes": [], "seed": None}
    plan_path = Path(path)
    if not plan_path.exists():
        return {"rounds": 0, "crashes": [], "seed": None}
    return json.loads(plan_path.read_text(encoding="utf-8"))


# ── 假工具：真写计数器文件 ─────────────────────────────────────────────────────

class SoakTool:
    """每执行一次向计数器文件追加一行 call_id；返回固定 200 字符。"""

    def __init__(self, counter_path: Path) -> None:
        self._counter = counter_path

    def execute(self, call: ToolCall) -> ToolResult:
        # 副作用：追加一行并落盘（fsync），C 类崩溃时该行可能已写入。
        with self._counter.open("a", encoding="utf-8") as fh:
            fh.write(call.id + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return ToolResult(call_id=call.id, name=call.name, output=FIXED_OUTPUT)


# ── 假模型：确定性生成器式 ────────────────────────────────────────────────────

class SoakModel:
    """同输入同输出。按库内已完成轮次推断下一轮序号；末轮返回纯文本结束。"""

    output_token_limit = 256

    def __init__(self, total_rounds: int) -> None:
        self._total_rounds = total_rounds

    @staticmethod
    def _completed_rounds(messages: Sequence[Mapping[str, Any]]) -> int:
        return sum(1 for m in messages if m.get("role") == "tool")

    def _next_call(self, seq: int) -> ToolCall:
        return ToolCall(id=f"soak-call-{seq:05d}", name=TOOL_NAME, arguments={})

    def complete(self, messages: Sequence[Mapping[str, Any]]) -> ModelResponse:
        return self.complete_with_context(messages, None)

    def complete_with_context(
        self,
        messages: Sequence[Mapping[str, Any]],
        request_context: Any,
    ) -> ModelResponse:
        completed = self._completed_rounds(messages)
        seq = completed + 1
        # 前 N 轮固定 1 次工具调用；N+1 是收尾纯文本轮，用于拿 COMPLETED 终态。
        if self._total_rounds > 0 and seq > self._total_rounds:
            return ModelResponse(
                text="soak run completed",
                input_tokens=FIXED_INPUT_TOKENS,
                output_tokens=FIXED_OUTPUT_TOKENS,
                history_items=({"role": "assistant", "content": "soak run completed"},),
            )
        call = self._next_call(seq)
        return ModelResponse(
            tool_calls=(call,),
            input_tokens=FIXED_INPUT_TOKENS,
            output_tokens=FIXED_OUTPUT_TOKENS,
            history_items=({"role": "assistant", "content": f"probe turn {seq}",
                             "tool_calls": [{
                                 "id": call.id, "name": call.name,
                                 "arguments": dict(call.arguments)}]},),
        )

    def format_tool_results(
        self, results: Sequence[ToolResult]
    ) -> list[dict[str, Any]]:
        return [
            {"role": "tool", "tool_call_id": item.call_id, "content": item.output}
            for item in results
        ]

    def estimate_request_tokens(
        self, messages: Sequence[Mapping[str, Any]], output_tokens: int
    ) -> int:
        chars = sum(len(str(m.get("content") or "")) for m in messages)
        return max(1, chars // 4) + int(output_tokens)


# ── journal 委托包装器：崩溃报点，不改变落盘语义 ──────────────────────────────

class CrashMarkerJournal:
    """委托真 store，只在 A/B/C/D 边界写标记文件；其余方法原样透传。

    边界口径（对齐 engine/loop.py 锚点）：
    - A：模型响应落盘前（``commit_model_response`` 委托前）；
    - B：模型响应落盘后、工具执行前（``commit_model_response`` 返回后）；
    - C：工具执行中途，副作用可能已发生（``finish_tool_call`` 委托前）；
    - D：工具结果落盘后、下一轮请求前（``commit_tool_results`` 返回后）。
    """

    POINTS = ("A", "B", "C", "D")

    def __init__(
        self,
        store: SQLiteRuntimeStore,
        *,
        session_id: str,
        markers_dir: Path,
        plan: dict[str, Any],
        enabled: bool,
    ) -> None:
        self._store = store
        self._session_id = session_id
        self._markers_dir = markers_dir
        self._plan = plan
        self._enabled = enabled
        self._fired_path = markers_dir / "fired.json"
        self._fired: set[int] = set()
        self._load_fired()
        self._lock = threading.Lock()
        self._tx_counts: dict[str, int] = {}

    def _load_fired(self) -> None:
        """从 fired.json 恢复已触发索引；跨重启不清空触发进度。"""
        if not self._fired_path.exists():
            return
        try:
            doc = json.loads(self._fired_path.read_text(encoding="utf-8"))
            self._fired = {int(e["index"]) for e in doc.get("fired", [])}
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            self._fired = set()

    def _persist_fired(self, seq: int, planned_round: int,
                       fired_at_round: int) -> None:
        records: list[dict[str, Any]] = []
        if self._fired_path.exists():
            try:
                old = json.loads(self._fired_path.read_text(encoding="utf-8"))
                records = list(old.get("fired", []))
            except (OSError, json.JSONDecodeError, KeyError, TypeError):
                records = []
        records = [r for r in records if int(r.get("index", -1)) != seq]
        records.append({
            "index": seq,
            "planned_round": planned_round,
            "fired_at_round": fired_at_round,
        })
        records.sort(key=lambda r: int(r["index"]))
        self._fired_path.write_text(
            json.dumps({"fired": records}, ensure_ascii=False, indent=2),
            encoding="utf-8")

    # ── 透传 ──
    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    def _note_tx(self, name: str) -> None:
        self._tx_counts[name] = self._tx_counts.get(name, 0) + 1

    def tx_counts(self) -> dict[str, int]:
        return dict(self._tx_counts)

    def _durable_message_count(self) -> int:
        return self._store.message_max_ordinal(self._session_id) + 1

    def _completed_rounds(self) -> int:
        rows = self._store.load_messages(self._session_id)
        return sum(1 for m in rows if m.get("role") == "tool")

    def _pending_crash(self, point: str) -> dict[str, Any] | None:
        if not self._enabled:
            return None
        current_turn = self._completed_rounds() + 1
        for entry in self._plan.get("crashes", []):
            planned_round = int(entry.get("round", 0))
            # 首次机会触发：当前轮次已到达计划轮次，且该索引尚未触发。
            if (entry["point"] == point and entry["index"] not in self._fired
                    and current_turn >= planned_round):
                return entry
        return None

    def _write_marker(self, point: str, entry: dict[str, Any], call_id: str = "") -> None:
        seq = entry["index"]
        planned_round = int(entry.get("round", 0))
        fired_at_round = self._completed_rounds() + 1
        self._fired.add(seq)
        self._persist_fired(seq, planned_round, fired_at_round)
        marker = {
            "index": seq,
            "point": point,
            "pid": os.getpid(),
            "turn": fired_at_round,
            "planned_round": planned_round,
            "fired_at_round": fired_at_round,
            "delay_rounds": fired_at_round - planned_round,
            "reference_round": planned_round,
            "messages_count": self._durable_message_count(),
            "call_id": call_id,
            "timestamp": time.time(),
        }
        marker_path = self._markers_dir / f"marker-{seq:03d}-{point}.json"
        marker_path.write_text(json.dumps(marker, ensure_ascii=False, indent=2),
                               encoding="utf-8")
        # 等待父进程强杀；不主动退出。窗口内醒来则继续正常流程。
        time.sleep(KILL_GRACE_SECONDS)

    # ── 四个边界 ──
    def commit_model_response(self, session_id: str, run_id: str, turn_id: str,
                              response: ModelResponse) -> None:
        entry_a = self._pending_crash("A")
        if entry_a is not None:
            self._write_marker("A", entry_a)
        self._note_tx("commit_model_response")
        self._store.commit_model_response(session_id, run_id, turn_id, response)
        entry_b = self._pending_crash("B")
        if entry_b is not None:
            call_id = response.tool_calls[0].id if response.tool_calls else ""
            self._write_marker("B", entry_b, call_id)

    def start_tool_calls(self, run_id: str, calls: Sequence[ToolCall]) -> None:
        self._note_tx("start_tool_calls")
        self._store.start_tool_calls(run_id, calls)

    def finish_tool_call(self, run_id: str, result: ToolResult) -> None:
        entry_c = self._pending_crash("C")
        if entry_c is not None:
            self._write_marker("C", entry_c, result.call_id)
        self._note_tx("finish_tool_call")
        self._store.finish_tool_call(run_id, result)

    def commit_tool_results(
        self, session_id: str, run_id: str, results: Sequence[ToolResult],
        messages: Sequence[Mapping[str, Any]],
    ) -> None:
        self._note_tx("commit_tool_results")
        self._store.commit_tool_results(session_id, run_id, results, messages)
        entry_d = self._pending_crash("D")
        if entry_d is not None:
            call_id = results[0].call_id if results else ""
            self._write_marker("D", entry_d, call_id)

    def begin_run(self, session_id: str, run_id: str,
                  initial_messages: Sequence[Mapping[str, Any]] = (), *,
                  input_id: str | None = None, task_id: str = "") -> None:
        self._note_tx("begin_run")
        self._store.begin_run(session_id, run_id, initial_messages,
                               input_id=input_id, task_id=task_id)

    def finish_run(self, session_id: str, run_id: str, status: str,
                   outcome: Mapping[str, Any]) -> None:
        self._note_tx("finish_run")
        self._store.finish_run(session_id, run_id, status, outcome)


# ── 库内读数辅助 ──────────────────────────────────────────────────────────────

def _completed_rounds(store: SQLiteRuntimeStore, session_id: str) -> int:
    rows = store.load_messages(session_id)
    return sum(1 for m in rows if m.get("role") == "tool")


def _latest_checkpoint(store: SQLiteRuntimeStore, session_id: str) -> dict[str, Any]:
    latest = store.load_latest_checkpoint(session_id)
    return latest["state"] if latest is not None else {}


def _coerce_int(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number >= 0 else 0


def _library_snapshot(store: SQLiteRuntimeStore, session_id: str) -> dict[str, Any]:
    """从库内 checkpoint / sessions / messages 读恢复时刻账本快照（不拿内存计数）。"""
    state = _latest_checkpoint(store, session_id)
    session = store.get_session(session_id)
    return {
        "turn": state.get("turn"),
        "position": state.get("message_position"),
        "messages": _completed_rounds(store, session_id),
        "tokens_used": (state.get("budget") or {}).get("tokens_used"),
        "session_status": session["status"] if session else None,
    }


def _resume_budget(store: SQLiteRuntimeStore, session_id: str) -> RequestAttemptBudget:
    """从最新 checkpoint 的预算快照折算恢复计数；reserved 随崩溃清零（A4）。"""
    state = _latest_checkpoint(store, session_id)
    budget = state.get("budget") if isinstance(state.get("budget"), Mapping) else {}
    return RequestAttemptBudget(
        None, MAX_MODEL_TOKENS,
        initial_attempts=_coerce_int(budget.get("attempts_used",
                                                budget.get("request_attempts"))),
        initial_tokens_used=_coerce_int(budget.get("tokens_used")))


def _counter_index(counter_path: Path) -> dict[str, dict[str, Any]]:
    """读计数器文件，返回 call_id -> {line, snippet} 索引；不存在则空表。"""
    index: dict[str, dict[str, Any]] = {}
    if not counter_path.exists():
        return index
    for lineno, line in enumerate(
            counter_path.read_text(encoding="utf-8").splitlines(), start=1):
        call_id = line.strip()
        if call_id and call_id not in index:
            index[call_id] = {"line": lineno, "snippet": call_id[:40]}
    return index


def _reconcile_pending(
    store: SQLiteRuntimeStore,
    session_id: str,
    counter_path: Path,
) -> list[dict[str, Any]]:
    """证据驱动对账：先查计数器文件，再决定 completed / not_executed。

    不重放工具。调用账里 blocking 的 unknown/in-flight 调用：
    - call_id 已在 counter.txt 落行 → 记 ``completed``，证据写实际行号与片段，
      并补一条 tool 结果消息进历史；
    - counter.txt 无该行 → 记 ``not_executed``（未落盘，不编造副作用），
      不补结果消息，保留待重派。
    直接按调用账反查，不依赖 checkpoint 快照。返回逐条对账证据清单。
    """
    pending = store.list_pending_invocations(session_id, BLOCKED_INVOCATION_STATES)
    counter = _counter_index(counter_path)
    evidence_entries: list[dict[str, Any]] = []
    for call in pending:
        call_id = call["call_id"]
        found = call_id in counter
        if found:
            outcome = "completed"
            line_info = counter[call_id]
            evidence = (f"counter.txt line {line_info['line']}: "
                        f"{line_info['snippet']}")
            continuation: dict[str, Any] | None = {
                "role": "tool",
                "tool_call_id": call_id,
                "content": FIXED_OUTPUT,
            }
        else:
            outcome = "not_executed"
            evidence = "not recorded in counter.txt; side effect not evidenced"
            continuation = None
        store.reconcile_tool_call(
            session_id, call["run_id"], call_id, outcome, evidence,
            True, "soak-driver", continuation_message=continuation)
        evidence_entries.append({
            "run_id": call["run_id"],
            "call_id": call_id,
            "state_before": call["state"],
            "outcome": outcome,
            "evidence_found": found,
            "counter_line": counter[call_id]["line"] if found else None,
            "counter_snippet": counter[call_id]["snippet"] if found else None,
            "evidence": evidence,
        })
    return evidence_entries


def _append_reset_log(run_dir: Path, record: dict[str, Any]) -> None:
    """把一次重启后的分派结果追加到 reset_log.jsonl；跨重启累积，供编排器逐条关联。"""
    path = run_dir / "reset_log.jsonl"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _residual_states(store: SQLiteRuntimeStore, session_id: str) -> dict[str, Any]:
    """汇总会话各 run 的调用账状态分布；仅作证据记录，不作为分派判据。"""
    states: dict[str, int] = {}
    pending_not_started: list[str] = []
    for run in store.list_runs(session_id):
        for inv in store.list_tool_invocations(run["run_id"]):
            states[inv["state"]] = states.get(inv["state"], 0) + 1
            if inv["state"] == "not_started":
                pending_not_started.append(inv["call_id"])
    return {"states": states, "pending_not_started": pending_not_started}


# ── 主流程 ───────────────────────────────────────────────────────────────────

def _initial_messages() -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": "soak harness: deterministic probe run"},
        {"role": "user", "content": "run the soak probe loop"},
    ]


def run_driver(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    markers_dir = run_dir / "markers"
    markers_dir.mkdir(exist_ok=True)
    counter_path = run_dir / "counter.txt"
    db_path = run_dir / args.db_name
    plan = load_plan(args.plan)
    total_rounds = int(args.rounds)

    store = SQLiteRuntimeStore(db_path)
    journal = CrashMarkerJournal(
        store, session_id=args.session_id, markers_dir=markers_dir,
        plan=plan, enabled=not args.no_crash)

    try:
        existing = store.get_session(args.session_id)
        if existing is None:
            store.create_session(
                args.session_id,
                {"runtime": "soak-core", "seed": args.seed, "rounds": total_rounds},
                _initial_messages())
            # 初始消息已由 create_session 落库，begin_run 不再重复插入。
            start_messages = ()
            budget = RequestAttemptBudget(None, MAX_MODEL_TOKENS)
            # 就绪哨兵：首次启动同样写出，供编排器放行标记轮询；
            # 该快照仅作启动基线，不作为重启即刻快照。
            (run_dir / "resumed.json").write_text(
                json.dumps(_library_snapshot(store, args.session_id),
                           ensure_ascii=False, indent=2), encoding="utf-8")
        else:
            store.recover_interrupted(args.session_id)
            session = store.get_session(args.session_id)
            status = session["status"] if session else None

            recon_entries: list[dict[str, Any]] = []
            reset_record: dict[str, Any] = {"session_status_before": status}

            if status == "needs_reconciliation":
                # C 类：存在 unknown / in-flight 调用，走证据驱动对账（先查 counter.txt）。
                recon_entries = _reconcile_pending(store, args.session_id, counter_path)
                session = store.get_session(args.session_id)
                status = session["status"]
                reset_record = {
                    "path": "reconciliation",
                    "session_status_before": "needs_reconciliation",
                    "reconciled_entries": len(recon_entries),
                }
            elif status == "interrupted":
                # A/B/D 类：走唯一公开复位出口 interrupted -> idle；不直连 SQL 改状态。
                reset_result = store.reset_interrupted_session(args.session_id)
                residual = _residual_states(store, args.session_id)
                latest_run_id = reset_result.get("run_id") or ""
                latest_states: dict[str, int] = {}
                if latest_run_id:
                    for inv in store.list_tool_invocations(latest_run_id):
                        latest_states[inv["state"]] = \
                            latest_states.get(inv["state"], 0) + 1
                # 续跑规则（只看最近崩溃 run 的残留状态，不把历史完成轮误判为本轮残留）：
                # - A 该 run 零调用残留：本轮重跑；
                # - B 该 run not_started 残留：本轮重跑（不补派）。not_started 未派发、
                #   counter 无行、无已提交副作用；公开对账入口拒收 not_started，运行时
                #   也不支持重放指定旧 call，故复用模型按 tool 消息计数重新生成同序号
                #   call；旧 not_started 行留在旧 run、新 run 新起一行，counter 仅落
                #   一行，同一 call_id 不会被执行两次；
                # - D 该 run result_committed 残留：结果已记账，直接进下一轮，不重放。
                if reset_result.get("pending_not_started"):
                    resume_policy = "rerun_round"
                elif latest_states.get("result_committed"):
                    resume_policy = "next_round"
                else:
                    resume_policy = "rerun_round"
                reset_record = {
                    "path": "reset",
                    "session_status_before": "interrupted",
                    "ok": bool(reset_result.get("ok")),
                    "reason_code": reset_result.get("reason_code"),
                    "turn": reset_result.get("turn"),
                    "position": reset_result.get("position"),
                    "pending_not_started": reset_result.get("pending_not_started"),
                    "run_id": reset_result.get("run_id"),
                    "from_status": reset_result.get("from_status"),
                    "to_status": reset_result.get("to_status"),
                    "residual_states": residual["states"],
                    "latest_run_states": latest_states,
                    "resume_policy": resume_policy,
                }
                if not reset_result.get("ok"):
                    # 复位被拒绝：不许假装成功，原样记 reason_code 并停下，该条记 0。
                    report = {
                        "blocked": True,
                        "reason": f"reset rejected: {reset_result.get('reason_code')}",
                        "session_id": args.session_id,
                        "status": status,
                        "reset": reset_result,
                        "timestamp": time.time(),
                    }
                    (run_dir / "blocked.json").write_text(
                        json.dumps(report, ensure_ascii=False, indent=2),
                        encoding="utf-8")
                    return 3
                session = store.get_session(args.session_id)
                status = session["status"]
            elif status == "idle":
                reset_record = {"path": "already_idle",
                                "session_status_before": "idle"}
            else:
                # waiting_approval / running 等不可续跑状态：不绕过封装直连 SQL。
                report = {
                    "blocked": True,
                    "reason": f"session not resumable (status={status})",
                    "session_id": args.session_id,
                    "status": status,
                    "runs": store.list_runs(args.session_id),
                    "timestamp": time.time(),
                }
                (run_dir / "blocked.json").write_text(
                    json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                return 3

            # 对账证据跨重启累积：按 call_id 合并旧条目，避免每次覆写丢失历史。
            if recon_entries:
                recon_path = run_dir / "reconciliation_evidence.json"
                merged: dict[str, dict[str, Any]] = {}
                if recon_path.exists():
                    try:
                        old = json.loads(recon_path.read_text(encoding="utf-8"))
                        for entry in old.get("entries", []):
                            merged[entry["call_id"]] = entry
                    except (OSError, json.JSONDecodeError, KeyError):
                        merged = {}
                for entry in recon_entries:
                    merged[entry["call_id"]] = entry
                if merged:
                    recon_path.write_text(
                        json.dumps({"entries": list(merged.values())},
                                   ensure_ascii=False, indent=2), encoding="utf-8")

            reset_record["session_status_after"] = status
            reset_record["timestamp"] = time.time()
            _append_reset_log(run_dir, reset_record)

            if status != "idle":
                # 对账未清完，会话仍不可续跑；如实停下，不直连 SQL 改状态。
                report = {
                    "blocked": True,
                    "reason": f"session not resumable after dispatch (status={status})",
                    "session_id": args.session_id,
                    "status": status,
                    "reset_record": reset_record,
                    "timestamp": time.time(),
                }
                (run_dir / "blocked.json").write_text(
                    json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                return 3

            # 恢复就绪哨兵：编排器在此刻抓 after_restart_immediate 快照，
            # 早于本进程下一轮 begin_run / 工具推进。
            (run_dir / "resumed.json").write_text(
                json.dumps(_library_snapshot(store, args.session_id),
                           ensure_ascii=False, indent=2), encoding="utf-8")
            start_messages = ()
            budget = _resume_budget(store, args.session_id)

        completed = _completed_rounds(store, args.session_id)

        def _run_unit() -> tuple[AgentRuntime, Any, int]:
            messages = store.load_messages_for_resume(args.session_id)
            model = SoakModel(total_rounds)
            tool = SoakTool(counter_path)
            runtime = AgentRuntime(
                model, tool, messages,
                tool_specs={TOOL_NAME: ToolSpec(
                    TOOL_NAME, effect=ToolEffect.WRITE,
                    capabilities=("soak.probe",), max_output_chars=1000)},
                session_id=args.session_id,
                max_turns=1,
                request_budget=budget,
                policy=AllowAllPolicy(),
                journal=journal,
                start_messages=start_messages,
                workspace=str(run_dir),
            )
            result = runtime.run()
            done_rounds = _completed_rounds(store, args.session_id)
            store.save_checkpoint(
                args.session_id, runtime.run_id, {
                    "turn": done_rounds,
                    "unfinished_calls": [],
                    "pending_approvals": [],
                    "subtask_refs": [],
                    "budget": {
                        "max_attempts": budget.max_attempts,
                        "max_tokens": budget.max_tokens,
                        "attempts_used": budget.attempts_used,
                        "tokens_used": budget.tokens_used,
                    },
                })
            return runtime, result, done_rounds

        # 前 N 轮：每轮一次工具调用（work unit max_turns=1，返回 max_turns）。
        while total_rounds <= 0 or completed < total_rounds:
            _runtime, result, completed = _run_unit()
            if result.status.value not in {"max_turns", "completed"}:
                report = {
                    "blocked": True,
                    "reason": f"runtime stopped: {result.status.value}",
                    "error": result.error,
                    "turn": completed,
                    "timestamp": time.time(),
                }
                (run_dir / "blocked.json").write_text(
                    json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                return 4

        # 收尾纯文本轮：拿 COMPLETED 终态，不再产生工具调用。
        if total_rounds > 0:
            _runtime, result, completed = _run_unit()
            if result.status.value != "completed":
                report = {
                    "blocked": True,
                    "reason": f"final unit did not complete: {result.status.value}",
                    "error": result.error,
                    "turn": completed,
                    "timestamp": time.time(),
                }
                (run_dir / "blocked.json").write_text(
                    json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                return 4

        final_state = _latest_checkpoint(store, args.session_id)
        final_session = store.get_session(args.session_id)
        done = {
            "completed": True,
            "session_id": args.session_id,
            "turn": completed,
            "session_status": final_session["status"],
            "messages": _completed_rounds(store, args.session_id),
            "tokens_used": final_state.get("budget", {}).get("tokens_used"),
            "tx_counts": journal.tx_counts(),
            "timestamp": time.time(),
        }
        (run_dir / "done.json").write_text(
            json.dumps(done, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0
    finally:
        store.close()


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="soak crash-injection driver")
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--rounds", type=int, default=0)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--session-id", default="soak-session")
    parser.add_argument("--plan", default="")
    parser.add_argument("--db-name", default="soak.sqlite3")
    parser.add_argument("--no-crash", action="store_true")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    return run_driver(_parse_args(argv if argv is not None else sys.argv[1:]))


if __name__ == "__main__":
    raise SystemExit(main())
