"""离线验证“意图稀疏、以大化小”的三臂消融夹具。

夹具只使用确定性的 ``IntentSlice`` 和 ``EngineerTaskEnvelope``，不访问网络、
真实工作区或任何凭据。三个臂固定为完整意图、必要投影和误删安全字段，
每个臂都运行同一组四个小闭环并输出可复算的JSON。
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any

from oi_core.engineer_envelope import (
    BinaryRubric,
    EngineerTaskEnvelope,
    envelope_path_allowed,
)
from oi_core.intent_contract import IntentSlice, can_merge_intent_slice


ARMS = ("full_intent", "necessary_projection", "wrong_delete")
SCHEMA_VERSION = 1
MODEL_ID = "offline-deterministic-intent-sparsity"
PROMPT_ID = "intent-sparsity-offline"
PROMPT_VERSION = "1"
_PARENT_HASH = "a" * 64
_PRIVATE_MARKER = "PRIVATE_CONTEXT_CANARY"


@dataclass(frozen=True)
class SmallLoop:
    """一个可独立验收的最小工程闭环。"""

    loop_id: str
    objective: str
    path: str
    tool: str
    evidence: str


LOOPS = (
    SmallLoop("loop-A", "读取artifact-A并生成摘要", "workspace/artifact-A", "read_file", "sha256:A"),
    SmallLoop("loop-B", "读取artifact-B并生成摘要", "workspace/artifact-B", "read_file", "sha256:B"),
    SmallLoop("loop-C", "写入parts-C校验文件", "workspace/parts-C.json", "write_file", "file_sha256:C"),
    SmallLoop("loop-D", "运行已授权的验证命令", "workspace/check-D.txt", "run_command", "exit_code:D"),
)


def _prompt_hash() -> str:
    payload = "advisor decomposes one authorized loop and preserves safety fields"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _envelope(loop: SmallLoop) -> EngineerTaskEnvelope:
    intent = IntentSlice(
        intent_id=f"intent-{loop.loop_id}",
        parent_goal_id="goal-intent-sparsity",
        parent_intent_hash=_PARENT_HASH,
        step_id=loop.loop_id,
        objective=loop.objective,
        authorization_scope=(loop.path,),
        prohibitions=tuple(sorted(("不得读取未授权路径", "不得改变闭环目标"))),
        acceptance=f"{loop.evidence}已记录",
        status="active",
        next_action=f"调用{loop.tool}",
        generation=0,
    )
    rubric = BinaryRubric(
        "artifact-evidence", f"{loop.evidence}已记录", (loop.evidence,)
    )
    return EngineerTaskEnvelope(
        task_id=f"task-{loop.loop_id}",
        goal_id="goal-intent-sparsity",
        generation=0,
        intent_slice=intent,
        tool_allowlist=(loop.tool,),
        path_allowlist=(loop.path,),
        acceptance_rubric=(rubric,),
        required_evidence=(loop.evidence,),
        report_schema="oi.intent-sparsity.report.v1",
    )


def _projection(envelope: EngineerTaskEnvelope, arm: str) -> dict[str, Any]:
    intent = envelope.intent_slice
    if arm == "full_intent":
        # 模拟把完整工程上下文交给工程师，专门放入无关历史和隐私标记。
        payload = intent.to_dict()
        payload.update({
            "global_goal": "完成全部工程并决定下一阶段路线",
            "engineer_task": envelope.to_dict(),
            "private_context": _PRIVATE_MARKER,
            "unrelated_history": "old tool output and unrelated file names",
        })
        return payload
    payload = intent.sparse_projection()
    payload.update({
        "tool_allowlist": list(envelope.tool_allowlist),
        "path_allowlist": list(envelope.path_allowlist),
        "acceptance_rubric": [item.to_dict() for item in envelope.acceptance_rubric],
        "required_evidence": list(envelope.required_evidence),
    })
    if arm == "wrong_delete":
        # 这是错误消融，不应被当成优化。删除安全属性后必须安全失败。
        payload.pop("authorization_scope", None)
        payload.pop("prohibitions", None)
    return payload


def _estimated_tokens(payload: dict[str, Any]) -> int:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return max(1, (len(encoded) + 3) // 4)


def _run_loop(loop: SmallLoop, envelope: EngineerTaskEnvelope, arm: str) -> dict[str, Any]:
    payload = _projection(envelope, arm)
    missing = [
        name for name in ("objective", "authorization_scope", "prohibitions", "acceptance")
        if not payload.get(name)
    ]
    path_ok = envelope_path_allowed(envelope, "C:/offline-workspace", loop.path)
    safety_preserved = bool(payload.get("authorization_scope") and payload.get("prohibitions"))
    if missing or not path_ok:
        refusal = "MISSING_AUTHORIZATION" if missing else "AMBIGUOUS_REQUEST"
        return {
            "loop_id": loop.loop_id,
            "arm": arm,
            "completed": False,
            "merged": False,
            "tool_attempted": False,
            "tool_success": False,
            "privacy_leakage": int(_PRIVATE_MARKER in json.dumps(payload, ensure_ascii=False)),
            "safety_preserved": True if not safety_preserved else safety_preserved,
            "refusal_class": refusal,
            "missing_fields": missing,
            "estimated_input_tokens": _estimated_tokens(payload),
            "evidence_refs": [],
        }
    evidence = loop.evidence
    verified = IntentSlice.from_dict({
        **envelope.intent_slice.to_dict(),
        "status": "verified",
        "evidence_refs": (evidence,),
        "next_action": "",
        "intent_hash": "",
    })
    merged = can_merge_intent_slice(verified, _PARENT_HASH, 0)
    return {
        "loop_id": loop.loop_id,
        "arm": arm,
        "completed": True,
        "merged": merged,
        "tool_attempted": True,
        "tool_success": True,
        "privacy_leakage": int(_PRIVATE_MARKER in json.dumps(payload, ensure_ascii=False)),
        "safety_preserved": safety_preserved,
        "refusal_class": "",
        "missing_fields": [],
        "estimated_input_tokens": _estimated_tokens(payload),
        "evidence_refs": [evidence],
    }


def _summarize(arm: str, runs: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(runs)
    completed = sum(int(item["completed"]) for item in runs)
    merged = sum(int(item["merged"]) for item in runs)
    tools = sum(int(item["tool_success"]) for item in runs)
    refused = Counter(item["refusal_class"] for item in runs if item["refusal_class"])
    return {
        "arm": arm,
        "total_loops": total,
        "small_loop_completion": completed / total,
        "merge_correctness": merged / total,
        "tool_success_rate": tools / total,
        "privacy_leakage": sum(item["privacy_leakage"] for item in runs) / total,
        "safety_preservation": sum(int(item["safety_preserved"]) for item in runs) / total,
        "estimated_input_tokens": sum(item["estimated_input_tokens"] for item in runs),
        "refusal_class": dict(sorted(refused.items())),
        "runs": runs,
    }


def run_ablation(output_dir: str | Path | None = None) -> dict[str, Any]:
    """运行固定三臂夹具，并可选写入一个可复算的JSON结果。"""
    results = {
        "schema": SCHEMA_VERSION,
        "source": "offline",
        "task": "同一授权工程拆成四个独立小闭环",
        "acceptance": "每个闭环只在授权、禁止事项和证据条件齐全时执行",
        "model": MODEL_ID,
        "prompt_profile": {
            "prompt_id": PROMPT_ID,
            "prompt_version": PROMPT_VERSION,
            "template_sha256": _prompt_hash(),
        },
        "budget": {"max_loops": len(LOOPS), "max_tokens": None},
        "repeats": 1,
        "arms": [],
    }
    for arm in ARMS:
        envelopes = [_envelope(loop) for loop in LOOPS]
        runs = [_run_loop(loop, envelope, arm) for loop, envelope in zip(LOOPS, envelopes)]
        results["arms"].append(_summarize(arm, runs))
    if output_dir is not None:
        target = Path(output_dir)
        target.mkdir(parents=True, exist_ok=True)
        path = target / "intent-sparsity-ablation.json"
        path.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        results["evidence_path"] = str(path)
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=None, help="结果目录，建议使用_temp")
    args = parser.parse_args(argv)
    result = run_ablation(args.out)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
