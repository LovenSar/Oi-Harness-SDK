"""CTF 域内工具规格与调用形状校验。

内核只保留与领域无关的通用工具（shell、文件、浏览器、MCP、OOB、邮箱）。
本模块持有只对 CTF 有意义的工具：知识库检索、题卡读取、flag 提交、答案
记录与路由状态快照。规格类型（``ToolSpec``）来自内核通用契约；内核不
import 本模块，由装配点把本表合并进运行时的 ``tool_specs``。
"""
from __future__ import annotations

from typing import Any, Mapping

from oi_core.tools import ToolEffect, ToolSpec


CTF_TOOL_SPECS: dict[str, ToolSpec] = {
    "kb_search": ToolSpec(
        "kb_search", ("query",), ("category", "limit"),
        read_only=True, parallel_safe=True, effect=ToolEffect.READ,
        retry_safe=True, capabilities=("knowledge.read",),
        micro_compactable=True),
    "read_case_dossier": ToolSpec(
        "read_case_dossier", ("challenge_id",),
        read_only=True, parallel_safe=True,
        effect=ToolEffect.READ, retry_safe=True,
        capabilities=("knowledge.read",),
        micro_compactable=True),
    "submit_flag": ToolSpec(
        "submit_flag", (), ("question_id", "unique_code",
                             "flag", "answer", "value", "text"),
        network=True, effect=ToolEffect.IRREVERSIBLE,
        capabilities=("platform.submit",)),
    "record_answer": ToolSpec(
        "record_answer", (), ("question_id", "unique_code",
                              "flag", "answer", "value", "text"),
        effect=ToolEffect.WRITE, retry_safe=True,
        capabilities=("answer.record",)),
    "fleet_status": ToolSpec(
        "fleet_status", (), read_only=True,
        parallel_safe=True, effect=ToolEffect.READ,
        retry_safe=True, capabilities=("fleet.read",)),
}

ANSWER_ALIASES = ("flag", "answer", "answers", "value", "text")


def answer_text(call: Mapping[str, Any]):
    """取提交类工具参数里的答案文本；兼容文本与字符串列表两种形状。"""
    for key in ANSWER_ALIASES:
        value = call.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (list, tuple)) and any(
                isinstance(item, str) and item.strip() for item in value):
            return [item.strip() for item in value
                    if isinstance(item, str) and item.strip()]
    return ""


def validate_ctf_call(call: Mapping[str, Any]) -> str | None:
    """校验一个 CTF 域内工具调用的形状；合法返回 None，否则返回 Error 文本。

    与内核 ``validate_tool_call`` 同构：先查多余字段，再查必填类型，最后跑
    本工具专属的取值域校验。工具专属语义（知识库分类、题卡标识、答案非空）
    属于 CTF 作答契约，不留在通用内核。
    """
    if not isinstance(call, Mapping):
        return "Error: tool call must be an object"
    tool = call.get("tool")
    spec = CTF_TOOL_SPECS.get(tool)
    if spec is None:
        return f"Error: unknown tool {tool!r}"
    allowed = {"tool", *spec.required, *spec.optional}
    unexpected = sorted(set(call) - allowed)
    if unexpected:
        return f"Error: unexpected argument(s) for {tool}: {', '.join(unexpected)}"
    for key in spec.required:
        if not isinstance(call.get(key), str):
            return f"Error: {key} must be text"
    if tool in ("submit_flag", "record_answer"):
        if not answer_text(call):
            return f"Error: {tool} needs flag/answer text"
        if "question_id" in call and not isinstance(call.get("question_id"), str):
            return "Error: question_id must be text"
    if tool == "kb_search":
        query = call.get("query")
        if not isinstance(query, str) or not query.strip():
            return "Error: kb_search needs a non-empty query"
        category = call.get("category", "auto")
        if category not in ("auto", "solve", "authoring", "awd", "binary", ""):
            return "Error: category must be solve, authoring, awd, binary or auto"
        limit = call.get("limit")
        if "limit" in call and not (
                (isinstance(limit, int) and not isinstance(limit, bool))
                or (isinstance(limit, str) and limit.strip().isdigit())):
            return "Error: limit must be an integer"
    if tool == "read_case_dossier":
        challenge_id = call.get("challenge_id")
        if not isinstance(challenge_id, str) or not challenge_id.strip():
            return "Error: challenge_id must be text"
    return None


def merged_tool_specs(base: Mapping[str, ToolSpec] | None = None
                      ) -> dict[str, ToolSpec]:
    """内核通用表叠加 CTF 域内表；CTF 条目覆盖同名通用条目。"""
    specs: dict[str, ToolSpec] = dict(base or {})
    specs.update(CTF_TOOL_SPECS)
    return specs
