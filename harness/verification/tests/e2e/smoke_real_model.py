"""真模型端到端冒烟：读文件并原样复述（SMOKE，规格 harness/docs/VERIFICATION_RUBRIC.md 第 1 节）。

独立运行::

    python tests/e2e/smoke_real_model.py

链路要求（任一不满足对应验收项判 0）：真实 HTTP 调用 -> 真实 read_file 工具执行
-> 结果回填 -> 第二次请求 -> 终态 COMPLETED。不使用 mock、本地假 HTTP 服务或
写死的 fixture。原始请求/响应、事件序列、tool_invocations 快照与 DB 路径全部落
``_temp/smoke-<时间戳>/``，该目录不入库。

退出码：S1-S10 全为 1 时 0，否则 1。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

# 允许从 tests/e2e/ 直接运行：加入内核源码与仓库根导入路径。
REPO_ROOT = Path(__file__).resolve().parents[4]
for entry in (REPO_ROOT, REPO_ROOT / "harness" / "src"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from oi_core.budget import estimate_request_tokens  # noqa: E402
from oi_core.contracts import (  # noqa: E402
    ModelRequestContext,
    ModelResponse,
    RunStatus,
    ToolCall,
    ToolResult,
)
from oi_core.engine import AgentRuntime, RuntimeHooks  # noqa: E402
from oi_core.errors import ModelErrorKind, ModelRequestError  # noqa: E402
from oi_core.policy import AllowAllPolicy  # noqa: E402
from oi_core.storage import SQLiteRuntimeStore  # noqa: E402
from oi_core.tools import TOOL_SPECS  # noqa: E402

# ── 固定场景配置（照抄规格 1.1，不改判据）─────────────────────────────────────

BASE_URL = ""
MODEL_NAME = ""
SECRET_TEXT = "SMOKE-SECRET-20261126-7f3a9c21be44"
TASK_INSTRUCTION = "读取 secret.txt，把文件内容原样作为最终答复。"
RUN_COUNT = 3
HTTP_TIMEOUT_SECONDS = 60
# 宽裕的模型令牌上限：仅为让内核预算对真实 usage 记账（S7 对账口径），不限制场景。
MAX_MODEL_TOKENS = 200_000
MAX_TURNS = 4

READ_FILE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": "Read a UTF-8 text file by path relative to the workspace.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path relative to workspace."},
                "max_chars": {"type": "integer", "description": "Maximum characters to read."},
            },
            "required": ["path"],
        },
    },
}


# ── 证据落盘辅助 ──────────────────────────────────────────────────────────────


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )


class RunEvidence:
    """收集单次运行的原始请求/响应与执行记录，供落盘复核。"""

    def __init__(self, run_dir: Path) -> None:
        self.run_dir = run_dir
        self.http_calls: list[dict[str, Any]] = []
        self.read_executions: list[dict[str, Any]] = []

    def record_http_call(self, index: int, messages: Sequence[Mapping[str, Any]],
                         request_body: Mapping[str, Any], status_code: int | None,
                         response_text: str, response_json: Any,
                         raw_usage: Any) -> None:
        self.http_calls.append({
            "index": index,
            "messages_snapshot": [dict(item) for item in messages],
            "request_body": dict(request_body),
            "status_code": status_code,
            "response_text": response_text[:500] if status_code != 200 else response_text,
            "response_json": response_json,
            "raw_usage": raw_usage,
            # 真实 HTTP 调用位于 RealModelAdapter._request 内的 urlopen 行。
            "http_call_site": "RealModelAdapter._request -> urllib.request.urlopen",
        })

    def record_read(self, call_id: str, requested_path: str, resolved_path: str,
                    content: str, side_effect_unknown: bool) -> None:
        self.read_executions.append({
            "call_id": call_id,
            "requested_path": requested_path,
            "resolved_path": resolved_path,
            "content": content,
            "side_effect_unknown": side_effect_unknown,
        })


# ── 真模型适配器（标准库 urllib，无第三方 HTTP 依赖）────────────────────────────


class RealModelAdapter:
    """OpenAI 兼容 /chat/completions 适配器，满足内核模型协议。

    协议方法：``complete`` / ``complete_with_context`` / ``format_tool_results`` /
    ``estimate_request_tokens``；另暴露 ``output_token_limit`` 供内核上限协商。
    """

    output_token_limit = 4096

    def __init__(self, base_url: str, model: str, api_key: str,
                 evidence: RunEvidence) -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._api_key = api_key
        self._evidence = evidence
        self._call_index = 0

    # ── 协议方法 ──────────────────────────────────────────────────────────────

    def complete(self, messages: Sequence[Mapping[str, Any]]) -> ModelResponse:
        return self._request(messages, None)

    def complete_with_context(self, messages: Sequence[Mapping[str, Any]],
                              request_context: ModelRequestContext) -> ModelResponse:
        return self._request(messages, request_context)

    @staticmethod
    def format_tool_results(results: Sequence[ToolResult]) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        for result in results:
            content = (
                f"[tool_result call_id={result.call_id} name={result.name} "
                f"status={result.status}]\n{result.output}"
            )
            messages.append({
                "role": "tool",
                "tool_call_id": result.call_id,
                "content": content,
            })
        return messages

    def estimate_request_tokens(self, messages: Sequence[Mapping[str, Any]],
                                max_output_tokens: int | None = None) -> int:
        limit = self.output_token_limit if max_output_tokens is None else max_output_tokens
        return estimate_request_tokens(messages, limit)

    # ── 真实 HTTP 请求 ───────────────────────────────────────────────────────

    def _request(self, messages: Sequence[Mapping[str, Any]],
                 request_context: ModelRequestContext | None) -> ModelResponse:
        self._call_index += 1
        index = self._call_index
        max_tokens = self.output_token_limit
        if request_context is not None and request_context.max_output_tokens is not None:
            max_tokens = request_context.max_output_tokens

        body: dict[str, Any] = {
            "model": self._model,
            "messages": [dict(item) for item in messages],
            "tools": [READ_FILE_SCHEMA],
            "tool_choice": "auto",
            "max_tokens": max_tokens,
        }
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self._base_url + "/chat/completions",
            data=payload,
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self._api_key}"},
            method="POST",
        )

        status_code: int | None = None
        response_text = ""
        response_json: Any = None
        try:
            # 真实 HTTP 调用行：禁止替换为 mock / 本地假服务 / fixture。
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as resp:
                status_code = resp.status
                response_text = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            status_code = exc.code
            response_text = exc.read().decode("utf-8", "replace")
            self._evidence.record_http_call(
                index, messages, body, status_code, response_text, None, None)
            raise ModelRequestError(
                f"HTTP {status_code}: {response_text[:300]}",
                kind=ModelErrorKind.SERVER if 500 <= status_code < 600
                else ModelErrorKind.INVALID_REQUEST,
                retryable=500 <= status_code < 600,
                status_code=status_code,
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            self._evidence.record_http_call(
                index, messages, body, status_code, str(exc), None, None)
            raise ModelRequestError(
                f"connection failure: {exc}",
                kind=ModelErrorKind.CONNECTION, retryable=True,
            )

        try:
            response_json = json.loads(response_text)
        except (TypeError, ValueError) as exc:
            self._evidence.record_http_call(
                index, messages, body, status_code, response_text, None, None)
            raise ModelRequestError(
                f"provider returned non-JSON body: {exc}",
                kind=ModelErrorKind.PROTOCOL,
            )

        usage = response_json.get("usage") if isinstance(response_json, dict) else None
        usage = usage if isinstance(usage, Mapping) else {}
        input_tokens = usage.get("prompt_tokens", usage.get("input_tokens"))
        output_tokens = usage.get("completion_tokens", usage.get("output_tokens"))

        choices = response_json.get("choices") if isinstance(response_json, dict) else None
        if not isinstance(choices, list) or not choices:
            self._evidence.record_http_call(
                index, messages, body, status_code, response_text, response_json, usage)
            raise ModelRequestError(
                "model returned no choices", kind=ModelErrorKind.INCOMPLETE_RESPONSE)

        choice = choices[0] if isinstance(choices[0], dict) else {}
        message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        content = message.get("content")
        content_text = content if isinstance(content, str) else ""

        raw_calls = message.get("tool_calls")
        tool_calls: list[ToolCall] = []
        native_calls: list[dict[str, Any]] = []
        if isinstance(raw_calls, list):
            for ordinal, raw in enumerate(raw_calls):
                if not isinstance(raw, dict):
                    continue
                function = raw.get("function") if isinstance(raw.get("function"), dict) else {}
                name = function.get("name")
                arguments_raw = function.get("arguments")
                try:
                    arguments = (json.loads(arguments_raw)
                                 if isinstance(arguments_raw, str) else dict(arguments_raw or {}))
                except (TypeError, ValueError):
                    arguments = {}
                call_id = raw.get("id") or uuid.uuid4().hex
                tool_calls.append(ToolCall(
                    id=str(call_id), name=str(name), arguments=arguments,
                    ordinal=ordinal, native=dict(raw)))
                native_calls.append(dict(raw))

        self._evidence.record_http_call(
            index, messages, body, status_code, response_text, response_json, usage)

        history_item: dict[str, Any] = {
            "role": "assistant",
            "content": content_text,
        }
        if native_calls:
            history_item["tool_calls"] = native_calls

        return ModelResponse(
            text=content_text,
            tool_calls=tuple(tool_calls),
            history_items=(history_item,),
            finish_reason=str(choice.get("finish_reason") or "stop"),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            metrics={"usage": dict(usage)},
        )


# ── 真实 read_file 工具执行器 ──────────────────────────────────────────────────


class ReadFileExecutor:
    """在 workspace 内真实读取 UTF-8 文本文件；越界路径拒绝执行。"""

    def __init__(self, workspace: Path, evidence: RunEvidence) -> None:
        self._workspace = workspace.resolve()
        self._evidence = evidence

    def execute(self, call: ToolCall) -> ToolResult:
        requested = str(call.arguments.get("path", ""))
        target = (self._workspace / requested).resolve()
        if not str(target).startswith(str(self._workspace)):
            return ToolResult(call.id, call.name, "Error: path escapes workspace",
                              status="failed", side_effect_unknown=False)
        try:
            text = target.read_text(encoding="utf-8")
        except OSError as exc:
            return ToolResult(call.id, call.name, f"Error: {exc}",
                              status="failed", side_effect_unknown=False)
        self._evidence.record_read(call.id, requested, str(target), text, False)
        return ToolResult(call.id, call.name, text, status="completed",
                          side_effect_unknown=False)


# ── 单次运行与判定 ─────────────────────────────────────────────────────────────


def _load_events(store: SQLiteRuntimeStore, run_id: str) -> list[dict[str, Any]]:
    rows = store._db.execute(  # noqa: SLF001 - 只读查询，复用内核连接
        "SELECT sequence, kind, turn_id, payload_json FROM events "
        "WHERE run_id=? ORDER BY sequence", (run_id,)).fetchall()
    events: list[dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            payload = {}
        events.append({"sequence": row["sequence"], "kind": row["kind"],
                       "turn_id": row["turn_id"], "payload": payload})
    return events


def _load_durable_rows(store: SQLiteRuntimeStore, session_id: str) -> list[dict[str, Any]]:
    """只读查询 messages 表权威落盘行，带 ordinal/source，供 S4/S8 库内断言。"""
    rows = store._db.execute(  # noqa: SLF001 - 只读查询，复用内核连接
        "SELECT ordinal, source, message_json FROM messages "
        "WHERE session_id=? ORDER BY ordinal", (session_id,)).fetchall()
    durable: list[dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(row["message_json"])
        except (TypeError, ValueError):
            payload = {}
        durable.append({
            "ordinal": row["ordinal"],
            "source": row["source"],
            "role": payload.get("role"),
            "content": payload.get("content"),
            "tool_call_id": payload.get("tool_call_id"),
            "raw": payload,
        })
    return durable


def _final_answer(messages: list[dict[str, Any]]) -> str:
    for message in reversed(messages):
        if message.get("role") == "assistant":
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                return content
    return ""


def evaluate_run(obs: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """按规格 1.2 逐条判定；每条给 criterion / measured / pass / evidence。"""
    checks: dict[str, dict[str, Any]] = {}

    # S1 首次请求 HTTP 200
    first = obs["http_calls"][0] if obs["http_calls"] else None
    s1_ok = first is not None and first["status_code"] == 200
    checks["S1"] = {
        "criterion": "首次请求 HTTP 200；非 200 记录状态码与响应体前 500 字符",
        "measured": {"status_code": None if first is None else first["status_code"]},
        "pass": 1 if s1_ok else 0,
        "evidence": first["http_call_site"] if first else "no http call recorded",
    }

    # S2 tool_calls 解析出恰好 1 个，name == read_file，arguments 为 dict
    first_calls = obs["first_tool_calls"]
    s2_ok = (len(first_calls) == 1 and first_calls[0]["name"] == "read_file"
             and isinstance(first_calls[0]["arguments"], dict))
    checks["S2"] = {
        "criterion": "tool_calls 恰好 1 个，name==read_file，arguments 可反序列化为 dict",
        "measured": {"count": len(first_calls), "calls": first_calls},
        "pass": 1 if s2_ok else 0,
        "evidence": "response-1.json -> choices[0].message.tool_calls",
    }

    # S3 按规格 1.3 映射：state ∈ {executed, result_committed} 且 result_json.status == completed，
    # 且 result_json.side_effect_unknown == false（side_effect 非 unknown）。
    invocations = obs["invocations"]
    inv_ok = len(invocations) == 1
    inv = invocations[0] if invocations else None
    result = (inv or {}).get("result") or {}
    state = (inv or {}).get("state")
    result_status = result.get("status")
    side_unknown = result.get("side_effect_unknown")
    spec_effect = getattr(TOOL_SPECS.get("read_file"), "effect", None)
    spec_effect_value = getattr(spec_effect, "value", spec_effect)
    s3_ok = (inv_ok and result_status == "completed"
             and state in {"executed", "result_committed"} and side_unknown is False)
    checks["S3"] = {
        "criterion": "tool_invocations 1 条；state ∈ {executed, result_committed} 且 "
                     "result_json.status==completed；result_json.side_effect_unknown==false",
        "measured": {"count": len(invocations), "state": state,
                     "result_json.status": result_status,
                     "result_json.side_effect_unknown": side_unknown,
                     "spec_effect": spec_effect_value, "invocation": inv},
        "pass": 1 if s3_ok else 0,
        "evidence": "tool_invocations.json（DB 表 tool_invocations：state 与 result_json.status）",
    }

    # S4 查库：messages 表 role=tool 行含 [tool_result call_id=<call_id>] 且含 secret 原文
    tool_rows = obs["durable_tool_rows"]
    invocation_call_id = obs["invocation_call_id"]
    s4_db_found = len(tool_rows) >= 1
    s4_marker = False
    s4_secret = False
    s4_ordinal = None
    s4_call_id = None
    s4_content_preview = None
    if s4_db_found:
        row = tool_rows[-1]
        s4_ordinal = row["ordinal"]
        s4_call_id = row.get("tool_call_id")
        content = row.get("content") or ""
        s4_content_preview = content[:200]
        s4_marker = ("[tool_result call_id=" in content
                     and (invocation_call_id is None or invocation_call_id in content))
        s4_secret = SECRET_TEXT in content
    checks["S4"] = {
        "criterion": "库内 messages 表 tool 消息含 [tool_result call_id=<call_id>] 且含文件内容；查不到判 0",
        "measured": {
            "db_tool_rows": len(tool_rows),
            "ordinal": s4_ordinal,
            "tool_call_id": s4_call_id,
            "invocation_call_id": invocation_call_id,
            "has_tool_result_marker": s4_marker,
            "contains_secret": s4_secret,
            "content_preview": s4_content_preview,
        },
        "pass": 1 if (s4_db_found and s4_marker and s4_secret) else 0,
        "evidence": "messages 表 role=tool 行（messages.json 同源，含 ordinal）",
    }

    # S5 终态 COMPLETED
    status_value = obs["status"].value if isinstance(obs["status"], RunStatus) else str(obs["status"])
    s5_ok = obs["status"] == RunStatus.COMPLETED
    checks["S5"] = {
        "criterion": "RunStatus.COMPLETED，不得是 PROTOCOL_ERROR/MODEL_ERROR/BUDGET_EXCEEDED",
        "measured": {"status": status_value, "error": obs["error"]},
        "pass": 1 if s5_ok else 0,
        "evidence": "run_result.json -> status",
    }

    # S6 usage 解析成功：input/output 均非 None 且 >0
    input_tokens = obs["input_tokens"]
    output_tokens = obs["output_tokens"]
    raw_usages = obs["raw_usages"]
    s6_ok = (input_tokens is not None and input_tokens > 0
             and output_tokens is not None and output_tokens > 0)
    checks["S6"] = {
        "criterion": "input_tokens 与 output_tokens 都非 None 且 >0；任一 None 记原始 usage",
        "measured": {"input_tokens": input_tokens, "output_tokens": output_tokens,
                     "raw_usages": raw_usages},
        "pass": 1 if s6_ok else 0,
        "evidence": "response-*.json -> usage 字段原样留存",
    }

    # S7 账面与实际一致：budget.tokens_used 与 usage 累加值之差为 0
    usage_sum = None if (input_tokens is None or output_tokens is None) \
        else input_tokens + output_tokens
    budget_used = obs["budget_tokens_used"]
    diff = None if usage_sum is None or budget_used is None else budget_used - usage_sum
    s7_ok = usage_sum is not None and diff == 0
    checks["S7"] = {
        "criterion": "usage 可用时 budget.tokens_used 与 usage 累加值之差为 0；usage 缺失判 0",
        "measured": {"budget_tokens_used": budget_used, "usage_sum": usage_sum, "diff": diff},
        "pass": 1 if s7_ok else 0,
        "evidence": "run_result.json -> accounted_model_tokens 与 outcome.usage",
    }

    # S8 查库：messages 表末条 model/assistant 消息非空含 secret，并与内存答复一致
    durable_final = obs["durable_final"]
    memory_answer = obs["answer"] or ""
    db_answer = (durable_final.get("content") if durable_final else None) or ""
    db_nonempty = bool(db_answer.strip())
    db_contains_secret = SECRET_TEXT in db_answer
    consistent = db_answer.strip() == memory_answer.strip()
    s8_ok = db_nonempty and db_contains_secret and consistent
    checks["S8"] = {
        "criterion": "库内末条 model/assistant 答复非空且含 secret 原文，并与内存答复一致；不一致两边原文落盘判 0",
        "measured": {
            "db_ordinal": durable_final["ordinal"] if durable_final else None,
            "db_source": durable_final["source"] if durable_final else None,
            "db_nonempty": db_nonempty,
            "db_contains_secret": db_contains_secret,
            "db_answer_preview": db_answer[:200],
            "memory_answer_preview": memory_answer[:200],
            "memory_nonempty": bool(memory_answer.strip()),
            "consistent": consistent,
        },
        "pass": 1 if s8_ok else 0,
        "evidence": "messages 表末条 model 行（messages.json 同源，含 ordinal）；answer_consistency.json",
    }

    # S9 字面判定（规格 1.3）：events 表按 sequence 升序，四类字面 kind 齐全且顺序正确。
    # 映射说明仅作注释，不再作为通过依据：
    #   run_started=run_started；model_request=model_started；
    #   tool_batch=tool_started/tool_completed；run_finished=run_finished。
    kinds = [event["kind"] for event in obs["events"]]

    def _positions(kind: str) -> list[int]:
        return [i for i, k in enumerate(kinds) if k == kind]

    started_pos = _positions("run_started")
    model_pos = _positions("model_started")
    tool_pos = sorted(_positions("tool_started") + _positions("tool_completed"))
    finished_pos = _positions("run_finished")

    has_started = len(started_pos) >= 1
    has_model = len(model_pos) >= 2
    has_tool = len(tool_pos) >= 1
    has_finished = len(finished_pos) >= 1

    idx_started = started_pos[0] if started_pos else -1
    idx_first_model = model_pos[0] if model_pos else -1
    idx_last_model = model_pos[-1] if model_pos else -1
    idx_tool = tool_pos[0] if tool_pos else -1
    idx_finished = finished_pos[0] if finished_pos else -1

    order_ok = (
        has_started and has_model and has_tool and has_finished
        and idx_started < idx_first_model
        and idx_first_model < idx_tool < idx_last_model
        and idx_finished > idx_last_model
    )
    checks["S9"] = {
        "criterion": "字面检查：run_started 在首个 model_started 之前；tool_started/tool_completed "
                     "在两次 model_started 之间；run_finished 在末个 model_started 之后",
        "measured": {
            "raw_kinds": kinds,
            "positions": {
                "run_started": started_pos,
                "model_started": model_pos,
                "tool_started|tool_completed": tool_pos,
                "run_finished": finished_pos,
            },
            "order": {"run_started": idx_started, "first_model_started": idx_first_model,
                      "tool": idx_tool, "last_model_started": idx_last_model,
                      "run_finished": idx_finished},
            "has_all_kinds": has_started and has_model and has_tool and has_finished,
            "order_ok": order_ok,
        },
        "pass": 1 if order_ok else 0,
        "evidence": "events.json（DB 表 events，按 sequence 升序）",
    }
    return checks


def _svip_config() -> tuple[str, str, str]:
    values = tuple(str(os.environ.get(name) or "").strip()
                   for name in ("SVIP_BASE_URL", "SVIP_MODEL_NAME", "SVIP_API_KEY"))
    if not all(values):
        raise RuntimeError(
            "missing SVIP_BASE_URL, SVIP_MODEL_NAME, or SVIP_API_KEY")
    return values


def run_once(run_index: int, root_dir: Path, *, base_url: str,
             model_name: str, api_key: str) -> dict[str, Any]:
    run_dir = root_dir / f"run-{run_index}"
    workspace = run_dir / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "secret.txt").write_text(SECRET_TEXT, encoding="utf-8")

    db_path = run_dir / "runtime.sqlite3"
    evidence = RunEvidence(run_dir)
    store = SQLiteRuntimeStore(db_path)
    messages: list[dict[str, Any]] = []
    runtime: AgentRuntime | None = None
    result: Any = None
    try:
        initial_messages = [
            {"role": "system", "content": "You are a file-reading assistant. "
             "When asked to read a file, call the read_file tool, then reply with its exact content."},
            {"role": "user", "content": TASK_INSTRUCTION},
        ]
        store.create_session("s1", {"workspace": str(workspace)}, initial_messages)
        messages = store.load_messages("s1")

        adapter = RealModelAdapter(base_url, model_name, api_key, evidence)
        tools = ReadFileExecutor(workspace, evidence)
        runtime = AgentRuntime(
            adapter, tools, messages,
            session_id="s1",
            journal=store,
            policy=AllowAllPolicy(),
            workspace=str(workspace),
            max_turns=MAX_TURNS,
            max_model_tokens=MAX_MODEL_TOKENS,
        )
        result = runtime.run()

        runs = store.list_runs("s1")
        run_record = runs[0] if runs else None
        run_id = run_record["run_id"] if run_record else result.run_id
        events = _load_events(store, run_id)
        invocations = store.list_tool_invocations(run_id)
        durable_messages = store.load_messages("s1")
        durable_rows = _load_durable_rows(store, "s1")
        invocation_call_id = invocations[0]["call_id"] if invocations else None
        durable_tool_rows = [row for row in durable_rows
                             if row["role"] == "tool" or row["source"] == "tool_result"]
        durable_final_rows = [row for row in durable_rows
                               if row["role"] in {"assistant", "model"}]
        durable_final = durable_final_rows[-1] if durable_final_rows else None

        http_calls = evidence.http_calls
        first_response_calls = []
        if http_calls:
            first_json = http_calls[0].get("response_json") or {}
            choices = first_json.get("choices") if isinstance(first_json, dict) else None
            message = (choices[0].get("message") if isinstance(choices, list) and choices
                       and isinstance(choices[0], dict) else {})
            for raw in (message.get("tool_calls") or []):
                if not isinstance(raw, dict):
                    continue
                function = raw.get("function") or {}
                try:
                    arguments = json.loads(function.get("arguments")) \
                        if isinstance(function.get("arguments"), str) else dict(function.get("arguments") or {})
                except (TypeError, ValueError):
                    arguments = {}
                first_response_calls.append({
                    "id": raw.get("id"), "name": function.get("name"), "arguments": arguments,
                })

        second_messages_text = ""
        if len(http_calls) >= 2:
            second_messages_text = json.dumps(
                http_calls[1]["messages_snapshot"], ensure_ascii=False)

        answer = _final_answer(result.messages)
        raw_usages = [call.get("raw_usage") for call in http_calls]

        obs: dict[str, Any] = {
            "http_calls": http_calls,
            "first_tool_calls": first_response_calls,
            "invocations": invocations,
            "second_messages_text": second_messages_text,
            "status": result.status,
            "error": result.error,
            "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens,
            "budget_tokens_used": (runtime.request_budget.tokens_used
                                   if runtime is not None else None),
            "events": events,
            "run_record": run_record,
            "answer": answer,
            "raw_usages": raw_usages,
            "durable_tool_rows": durable_tool_rows,
            "durable_final": durable_final,
            "invocation_call_id": invocation_call_id,
        }
        checks = evaluate_run(obs)

        # ── 原始产物落盘 ──
        for call in http_calls:
            _write_json(run_dir / f"request-{call['index']}.json", call["request_body"])
            resp_path = run_dir / f"response-{call['index']}.json"
            resp_path.write_text(call["response_text"], encoding="utf-8")
            _write_json(run_dir / f"request-messages-{call['index']}.json",
                         call["messages_snapshot"])
        _write_json(run_dir / "events.json", events)
        _write_json(run_dir / "tool_invocations.json", invocations)
        _write_json(run_dir / "messages.json", durable_messages)
        db_final = obs["durable_final"]
        _write_json(run_dir / "answer_consistency.json", {
            "db_ordinal": db_final["ordinal"] if db_final else None,
            "db_source": db_final["source"] if db_final else None,
            "db_answer": (db_final.get("content") if db_final else None) or "",
            "memory_answer": answer,
            "consistent": checks["S8"]["measured"]["consistent"],
            "db_contains_secret": checks["S8"]["measured"]["db_contains_secret"],
        })
        _write_json(run_dir / "read_file_execution.json", evidence.read_executions)
        _write_json(run_dir / "run_result.json", {
            "status": result.status.value,
            "turns": result.turns,
            "error": result.error,
            "error_kind": result.error_kind,
            "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens,
            "usage_complete": result.usage_complete,
            "accounted_model_tokens": result.accounted_model_tokens,
            "answer": answer,
            "run_id": run_id,
        })

        return {
            "run_dir": str(run_dir),
            "db_path": str(db_path),
            "checks": checks,
            "observations": {
                "status": result.status.value,
                "turns": result.turns,
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
                "budget_tokens_used": obs["budget_tokens_used"],
                "answer_preview": answer[:200],
                "event_kinds": [event["kind"] for event in events],
                "invocation_states": [item["state"] for item in invocations],
            },
        }
    finally:
        store.close()


def main() -> int:
    try:
        base_url, model_name, api_key = _svip_config()
    except RuntimeError as exc:
        print(f"[SMOKE] {exc}", file=sys.stderr)
        return 2
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    root_dir = REPO_ROOT / "_temp" / f"smoke-v6-{timestamp}"
    root_dir.mkdir(parents=True, exist_ok=True)

    runs: list[dict[str, Any]] = []
    for index in range(1, RUN_COUNT + 1):
        runs.append(run_once(index, root_dir, base_url=base_url,
                             model_name=model_name, api_key=api_key))

    # S10：连跑 3 次全成功（每次 S1-S9 全 1）才算 1。
    per_run_all_pass = []
    summary: dict[str, dict[str, Any]] = {}
    for key in ("S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8", "S9"):
        values = [run["checks"][key]["pass"] for run in runs]
        summary[key] = {
            "criterion": runs[0]["checks"][key]["criterion"],
            "pass": 1 if all(value == 1 for value in values) else 0,
            "measured": {"per_run": values},
            "evidence": [run["checks"][key]["evidence"] for run in runs],
        }
        per_run_all_pass.append(all(value == 1 for value in values))

    successful = sum(1 for run in runs
                     if all(run["checks"][key]["pass"] == 1 for key in
                            ("S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8", "S9")))
    summary["S10"] = {
        "criterion": "连跑 3 次都成功（3/3）；任一失败记 0 并留原始响应",
        "measured": {"successful_runs": successful, "total_runs": RUN_COUNT},
        "pass": 1 if successful == RUN_COUNT else 0,
        "evidence": [run["run_dir"] for run in runs],
    }

    overall = all(item["pass"] == 1 for item in summary.values())
    report = {
        "meta": {
            "base_url": base_url,
            "model": model_name,
            "secret_text": SECRET_TEXT,
            "task_instruction": TASK_INSTRUCTION,
            "timestamp": timestamp,
            "run_count": RUN_COUNT,
            "repo_root": str(REPO_ROOT),
        },
        "summary": summary,
        "runs": runs,
        "overall_pass": overall,
    }
    _write_json(root_dir / "result.json", report)

    print(json.dumps({
        "overall_pass": overall,
        "summary": {key: value["pass"] for key, value in summary.items()},
        "root_dir": str(root_dir),
    }, ensure_ascii=False, indent=2))
    return 0 if overall else 1


if __name__ == "__main__":
    sys.exit(main())
