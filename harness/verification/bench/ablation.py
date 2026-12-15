"""消融实验：测量 SDK 能力开关对有效性、高效性与鲁棒性的影响。

运行：``python -m harness.verification.bench.ablation``（默认 3 次重复）或 ``--quick``（1 次）。

实验固定一个确定性任务：三轮 ``lookup`` 工具调用、一次 ``commit`` 写入、
最后返回一个 FLAG。模型、工具与时钟都留在进程内，不访问网络。五个消融因子
分别控制：

* ``capabilities``：``DomainCapabilities`` 五个钩子的全开或全关；
* ``compaction``：上下文压缩（micro/auto/to_fit）开或关；
* ``budget``：请求尝试与模型 token 预算开或关；
* ``approval``：审批授权路径开或关；
* ``receipt``：运行回执账本（``RuntimeJournal``）开或关。

配置集只包含有意义的组合：全开、逐项关闭、全关，不做 2^5 全集。
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import product
import json
import re
import statistics
import time
from pathlib import Path
from typing import Any, Sequence

from oi_core import (
    AgentRuntime,
    ApprovalGrant,
    CapabilityPolicy,
    DomainCapabilities,
    ModelResponse,
    RequestAttemptBudget,
    RunResult,
    RunStatus,
    RuntimeHooks,
    ToolCall,
    ToolEffect,
    ToolSpec,
)
from oi_core.errors import ModelErrorKind, ModelRequestError
from oi_core.policy import AllowAllPolicy, arguments_digest


FACTORS = ("capabilities", "compaction", "budget", "approval", "receipt")

FINAL_MARKER = "FLAG{ablation_done}"
FINAL_TEXT = "All artifacts read and report committed. " + FINAL_MARKER

TASK_MESSAGES: tuple[dict[str, Any], ...] = (
    {"role": "system",
     "content": "You are a deterministic benchmark worker. Use the tools and "
                "report the final flag."},
    {"role": "user",
     "content": "Read the three artifacts with lookup, commit report.txt, "
                "then return the flag."},
)

TOOL_SPECS = {
    "lookup": ToolSpec(
        "lookup", ("step",), read_only=True, parallel_safe=True,
        effect=ToolEffect.READ, retry_safe=True,
        capabilities=("demo.read",), micro_compactable=True,
        max_output_chars=4000,
    ),
    "commit": ToolSpec(
        "commit", ("target",), effect=ToolEffect.WRITE,
        capabilities=("demo.write",),
    ),
}

COMMIT_CALL = ToolCall("commit-1", "commit", {"target": "report.txt"})
APPROVAL_POLICY_VERSION = "bench-1"

_LOOKUP_FILLER = "artifact chunk " * 90
_FLAG_PATTERN = re.compile(r"FLAG\{[^}]{1,120}\}")


def _lookup_output(step: int) -> str:
    return f"artifact-{step} " + _LOOKUP_FILLER + f" marker FLAG{{shard_{step}}}"


class BenchModel:
    """按固定次数决定响应的确定性模型，不访问网络。"""

    output_token_limit = 256

    def __init__(self) -> None:
        self.model_calls = 0
        self.requests: list[list[dict[str, Any]]] = []

    @staticmethod
    def estimate_request_tokens(messages: Sequence[Any],
                                max_output_tokens: int = 0) -> int:
        encoded = json.dumps(list(messages), ensure_ascii=False,
                             separators=(",", ":"), default=str).encode("utf-8")
        return len(encoded) + 16 + max_output_tokens

    def _reply(self, messages: Sequence[Any]) -> ModelResponse:
        self.model_calls += 1
        turn = self.model_calls
        input_tokens = self.estimate_request_tokens(messages)
        if turn <= 3:
            # 必需参数按 SDK 工具契约使用文本：数字会在执行前被拒。
            call = ToolCall(f"lookup-{turn}", "lookup", {"step": str(turn)})
            return ModelResponse(
                text=f"looking up artifact {turn}",
                tool_calls=(call,),
                history_items=({"role": "assistant",
                                "content": f"looking up artifact {turn}"},),
                input_tokens=input_tokens,
                output_tokens=24,
            )
        if turn == 4:
            return ModelResponse(
                text="committing the report",
                tool_calls=(COMMIT_CALL,),
                history_items=({"role": "assistant",
                                "content": "committing the report"},),
                input_tokens=input_tokens,
                output_tokens=24,
            )
        return ModelResponse(
            text=FINAL_TEXT,
            history_items=({"role": "assistant", "content": FINAL_TEXT},),
            input_tokens=input_tokens,
            output_tokens=32,
        )

    def complete(self, messages: Sequence[Any]) -> ModelResponse:
        self.requests.append(list(messages))
        return self._reply(messages)

    def complete_with_context(self, messages: Sequence[Any],
                              request_context: Any) -> ModelResponse:
        reserve = getattr(request_context, "reserve_attempt", None)
        if callable(reserve) and not reserve():
            raise ModelRequestError(
                "request attempt budget exhausted",
                kind=ModelErrorKind.BUDGET_EXCEEDED,
            )
        return self.complete(messages)

    @staticmethod
    def format_tool_results(results: Sequence[Any]) -> Sequence[dict[str, Any]]:
        return tuple(
            {"role": "tool", "tool_call_id": item.call_id, "name": item.name,
             "content": item.output}
            for item in results
        )


class BenchTools:
    """确定性的工具执行器：不读写真实文件系统。"""

    def __init__(self) -> None:
        self.calls: list[ToolCall] = []

    def execute(self, call: ToolCall) -> str:
        self.calls.append(call)
        if call.name == "lookup":
            step = call.arguments.get("step", 0)
            return _lookup_output(int(step))
        return "committed report.txt"


class ReceiptJournal:
    """进程内运行回执账本：记录事件序列与最终结果回执。

    只实现运行时实际消费的方法；可选的 checkpoint 与消息序号翻译方法不实现，
    运行时按既有 getattr 判空路径跳过。
    """

    def __init__(self) -> None:
        self.events: list[Any] = []
        self.tool_results: list[Any] = []
        self.model_responses = 0
        self.approval_requests = 0
        self.outcome: dict[str, Any] | None = None
        self._sequence = 0

    def begin_run(self, session_id: str, run_id: str,
                  initial_messages: Sequence[Any] = (), *,
                  input_id: str | None = None, task_id: str = "") -> None:
        self.session_id = session_id
        self.run_id = run_id
        self.initial_messages = list(initial_messages)

    def commit_model_response(self, session_id: str, run_id: str,
                              turn_id: str, response: ModelResponse) -> None:
        self.model_responses += 1

    def start_tool_calls(self, run_id: str, calls: Sequence[ToolCall]) -> None:
        self.started_calls = list(calls)

    def record_approval_request(self, session_id: str, run_id: str,
                                call: ToolCall, decision: Any) -> None:
        self.approval_requests += 1

    def finish_tool_call(self, run_id: str, result: Any) -> None:
        self.tool_results.append(result)

    def commit_tool_results(self, session_id: str, run_id: str,
                            results: Sequence[Any],
                            messages: Sequence[Any]) -> None:
        self.result_messages = list(messages)

    def append_messages(self, session_id: str, messages: Sequence[Any], *,
                        run_id: str | None = None,
                        source: str = "runtime") -> None:
        return None

    def append_event(self, event: Any) -> Any:
        self._sequence += 1
        persisted = replace(event, sequence=self._sequence)
        self.events.append(persisted)
        return persisted

    def append_events(self, events: Sequence[Any]) -> list[Any]:
        return [self.append_event(event) for event in events]

    def finish_run(self, session_id: str, run_id: str, status: str,
                   outcome: Any) -> None:
        self.outcome = {"status": status, **dict(outcome)}


class DemoRetainedValues:
    """保留 FLAG 形态的领域取值的示例策略。"""

    def extract(self, messages: Sequence[Any]) -> list[str]:
        found: list[str] = []
        for message in messages:
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if not isinstance(content, str):
                continue
            for match in _FLAG_PATTERN.findall(content):
                if match not in found:
                    found.append(match)
        return found

    def render(self, values: Sequence[str]) -> str:
        return "\n".join(f"retained value: {value}" for value in values)

    def reminder(self) -> str:
        return "Retain the verified FLAG value; never drop it during folding."


def _extract_flags(text: str) -> list[str]:
    return list(dict.fromkeys(_FLAG_PATTERN.findall(str(text))))


def bench_capabilities() -> DomainCapabilities:
    """五个钩子全开：账本权重、笔记摘要、世界状态、取值提取、跨压缩保留。"""
    return DomainCapabilities(
        ledger_weights=lambda workspace: {"artifact": 4, "report": 3},
        note_summary=lambda workspace: "[notes] artifacts 1-3 verified.",
        world_state=lambda workspace: "artifact cache ready; target report.txt",
        value_extractor=_extract_flags,
        retained_values=DemoRetainedValues(),
    )


def approval_policy() -> CapabilityPolicy:
    """审批开启：写入能力不在授予集合内，但有一张精确到调用的预授权。"""
    grant = ApprovalGrant(
        call_id=COMMIT_CALL.id,
        tool_name=COMMIT_CALL.name,
        arguments_sha256=arguments_digest(COMMIT_CALL),
        workspace="",
        policy_version=APPROVAL_POLICY_VERSION,
        approved_by="bench",
    )
    return CapabilityPolicy(
        {"demo.read"},
        approval_required={"demo.write"},
        grants=(grant,),
        workspace="",
        version=APPROVAL_POLICY_VERSION,
    )


@dataclass(frozen=True)
class BenchConfig:
    """一个消融配置：五个因子各自的开关状态。"""

    name: str
    capabilities: bool
    compaction: bool
    budget: bool
    approval: bool
    receipt: bool

    def switches(self) -> dict[str, bool]:
        return {factor: bool(getattr(self, factor)) for factor in FACTORS}


def build_configs() -> list[BenchConfig]:
    """用 product 枚举 2^5，只保留全开、逐项关闭与全关。"""
    configs: list[BenchConfig] = []
    for bits in product((True, False), repeat=len(FACTORS)):
        enabled = sum(bits)
        if enabled not in (len(FACTORS), len(FACTORS) - 1, 0):
            continue
        switches = dict(zip(FACTORS, bits))
        if enabled == len(FACTORS):
            name = "all-on"
        elif enabled == 0:
            name = "all-off"
        else:
            name = "without-" + next(factor for factor, value in switches.items()
                                     if not value)
        configs.append(BenchConfig(name=name, **switches))
    return configs


@dataclass
class _Harness:
    runtime: AgentRuntime
    model: BenchModel
    tools: BenchTools
    journal: ReceiptJournal | None


def _assemble(config: BenchConfig, events: list[Any]) -> _Harness:
    model = BenchModel()
    tools = BenchTools()
    journal = ReceiptJournal() if config.receipt else None
    policy = approval_policy() if config.approval else AllowAllPolicy()
    kwargs: dict[str, Any] = {
        "tool_specs": TOOL_SPECS,
        "policy": policy,
        "workspace": "",
        "hooks": RuntimeHooks(on_event=events.append),
        "journal": journal,
    }
    if config.capabilities:
        kwargs["capabilities"] = bench_capabilities()
    if config.compaction:
        # 物理窗口决定硬阻塞；压缩预算决定折叠触发点。两者分开设置，
        # 让 auto 折叠在固定任务的第 2 至 3 轮真实发生。
        kwargs["context_window_tokens"] = 8000
        kwargs["compact_budget_tokens"] = 2400
        kwargs["micro_compact_min_chars"] = 600
        kwargs["micro_compact_keep_recent"] = 1
    if config.budget:
        kwargs["request_budget"] = RequestAttemptBudget(5, 30_000)
    messages = [dict(message) for message in TASK_MESSAGES]
    runtime = AgentRuntime(model, tools, messages, **kwargs)
    return _Harness(runtime=runtime, model=model, tools=tools, journal=journal)


def _final_assistant_text(result: RunResult) -> str:
    for message in reversed(result.messages):
        if message.get("role") == "assistant":
            return str(message.get("content") or "")
    return ""


def _measure(config: BenchConfig) -> dict[str, Any]:
    events: list[Any] = []
    harness = _assemble(config, events)
    started = time.perf_counter()
    result = harness.runtime.run()
    wall_seconds = time.perf_counter() - started
    final_text = _final_assistant_text(result)
    tool_results = tuple(result.tool_results)
    success = (
        result.status is RunStatus.COMPLETED
        and FINAL_MARKER in final_text
        and len(tool_results) == 4
        and all(item.status == "completed" for item in tool_results)
    )
    return {
        "success": success,
        "status": result.status.value,
        "error_kind": result.error_kind,
        "wall_seconds": wall_seconds,
        "turns": result.turns,
        "model_calls": harness.model.model_calls,
        "input_tokens": int(result.input_tokens or 0),
        "output_tokens": int(result.output_tokens or 0),
        "tool_calls": len(tool_results),
        "tool_errors": sum(1 for item in tool_results if item.status != "completed"),
        "compactions": sum(1 for event in events if event.kind == "context_compacted"),
        "receipt_events": len(harness.journal.events) if harness.journal else 0,
        "events": len(events),
    }


_NUMERIC_FIELDS = (
    "wall_seconds", "turns", "model_calls", "input_tokens", "output_tokens",
    "tool_calls", "tool_errors", "compactions", "receipt_events", "events",
)


def _aggregate(repetitions: list[dict[str, Any]]) -> dict[str, Any]:
    median = {
        field: statistics.median([run[field] for run in repetitions])
        for field in _NUMERIC_FIELDS
    }
    statuses: dict[str, int] = {}
    for run in repetitions:
        statuses[run["status"]] = statuses.get(run["status"], 0) + 1
    return {
        "median": median,
        "success_rate": sum(1 for run in repetitions if run["success"]) / len(repetitions),
        "statuses": statuses,
        "error_kinds": sorted({run["error_kind"] for run in repetitions
                               if run["error_kind"]}),
    }


def run_suite(*, configs: Sequence[BenchConfig] | None = None,
              repeats: int = 3) -> dict[str, Any]:
    """跑配置集合并返回可序列化的结果结构。"""
    if repeats < 1:
        raise ValueError("repeats must be a positive integer")
    selected = list(configs) if configs is not None else build_configs()
    payload: dict[str, Any] = {
        "schema": 1,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "repeats": repeats,
        "factors": list(FACTORS),
        "task": {
            "description": "three lookups, one commit, then report the flag",
            "expected_marker": FINAL_MARKER,
            "model": "deterministic in-process fake",
            "tools": sorted(TOOL_SPECS),
        },
        "configs": [],
    }
    for config in selected:
        repetitions = [_measure(config) for _ in range(repeats)]
        entry = {
            "name": config.name,
            "switches": config.switches(),
            "repetitions": repetitions,
            **_aggregate(repetitions),
        }
        payload["configs"].append(entry)
    return payload


def format_markdown(payload: dict[str, Any]) -> str:
    """把结果结构渲染为 stdout 用的 Markdown 表格。"""
    lines = [
        "| config | success | wall (s) | turns | model calls | input tok | "
        "output tok | tools | compactions | statuses |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for entry in payload["configs"]:
        median = entry["median"]
        statuses = ", ".join(f"{name}:{count}"
                             for name, count in sorted(entry["statuses"].items()))
        lines.append(
            f"| {entry['name']} | {entry['success_rate']:.0%} "
            f"| {median['wall_seconds']:.3f} | {median['turns']:.0f} "
            f"| {median['model_calls']:.0f} | {median['input_tokens']:.0f} "
            f"| {median['output_tokens']:.0f} | {median['tool_calls']:.0f} "
            f"| {median['compactions']:.0f} | {statuses} |"
        )
    return "\n".join(lines)


def write_results(payload: dict[str, Any], out_dir: str | Path) -> Path:
    """写入 ``ablation-<timestamp>.json`` 并返回路径。"""
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    path = target / f"ablation-{stamp}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    return path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quick", action="store_true",
                        help="单次重复的最小运行（1 次重复，7 个配置）")
    parser.add_argument("--repeats", type=int, default=3,
                        help="每个配置的重复次数（默认 3）")
    parser.add_argument("--out", default="_temp/bench/results",
                        help="结果目录（默认 _temp/bench/results）")
    args = parser.parse_args(argv)
    repeats = 1 if args.quick else args.repeats
    payload = run_suite(repeats=repeats)
    path = write_results(payload, args.out)
    print(format_markdown(payload))
    print(f"\nresults: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
