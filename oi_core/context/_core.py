"""Deterministic context compaction for the local v2 runtime.

Tool output is already capped by the executor.  This keeps the early plan and
tool/result shape visible when the message list grows, without another model
call or a dependency on a tokenizer.

Compaction folds history into one budgeted summary.  Some domains need a
specific value to survive the fold — a CTF flag, a build target, a customer
id.  The kernel does not know what that value is; it only reserves room for it
and renders whatever the domain extracts.  See ``RetainedValuePolicy``.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
import hashlib
import os
import re
from typing import Any

from ..contracts import NullRetainedValuePolicy, RetainedValuePolicy
from ..note_memory import line_weight
from ..tools import micro_compactable_tool_names

SUMMARY_PREFIX = "[COMPACTED CONTEXT]"
# The summary is the only long-lived copy of folded history, so size it from
# the request window instead of a fixed character cap.  The estimator counts
# UTF-8 bytes, so characters are a close proxy for the mostly-ASCII history.
SUMMARY_BUDGET_RATIO = 0.2
# A summary below this is unusable, so the budget never drops under it even
# when the request window is tiny or the domain supplies no reminder text.
MIN_SUMMARY_CHARS = 128
SUMMARY_HEAD_TRUNCATED = "- [... older summary lines truncated]"
CALL_ID_PATTERN = re.compile(r"\[(?:tool_result\s+)?call_id=([^\]\s]+)")
TOOL_RESULT_HEADER = re.compile(
    r"\[tool_result call_id=([^\]\s]+) name=([^\]\s]+) status=([^\]\s]+)\]")

MICRO_COMPACT_CLEARED = "[Old tool result content cleared]"
# 清空旧工具结果时保留的头部摘录长度：让凭据/源码/路径等关键线索跨压缩存活，
# 避免模型"失忆"后重复探测；体量仍有界（每条 <= 该字符数）。
MICRO_COMPACT_EXCERPT_CHARS = 300

# C3：micro 压缩净省 token 不足该阈值时整批回滚。256 是一条工具结果摘录
# （MICRO_COMPACT_EXCERPT_CHARS=300 字符量级）的折算下限；省得比这个还少，
# 清空旧结果只会丢掉细节、拿不到体量收益，不如保留原样。
MICRO_COMPACT_MIN_SAVED_TOKENS = 256

# C2：单次折叠目标线系数。触发仍按 compact_ratio，每趟折叠朝触发线的 0.6
# 压；压完复评仍高于触发线才继续下一趟，避免一次挤太狠。
TARGET_RATIO_FACTOR = 0.6
# C2：单轮内 auto 压缩重复折叠的趟数上限。摘要被反复挤压会逐级丢失领域
# 关键值，3 趟后仍压不到触发线就交还 overflow(to_fit) 路径处理，不再硬折。
MAX_AUTO_COMPACT_PASSES = 3
# 逐趟收紧的保留近期消息数，与 compact_messages_to_fit 的梯度一致。
_PASS_KEEP_RECENT = (12, 8, 4, 2, 1)

# 上限：一次压缩最多保留多少个领域关键值。超出部分按发现顺序截断。
MAX_RETAINED_VALUES = 8


def _policy_or_default(
    policy: RetainedValuePolicy | None,
) -> RetainedValuePolicy:
    if policy is None:
        return NullRetainedValuePolicy()
    if not (callable(getattr(policy, "extract", None))
            and callable(getattr(policy, "render", None))
            and callable(getattr(policy, "reminder", None))):
        raise TypeError(
            "retained value policy must provide extract, render, and reminder")
    return policy


def provider_input_tokens(response: Any) -> int | None:
    """C1：从 provider 响应解析真实输入用量；不可得时返回 None。

    优先 ``ModelResponse.input_tokens``；其次 ``metrics`` 里
    ``baseTokenCount + incrementalTokenCount`` 合计。任一来源缺失、类型非法
    或为负都视为不可得，调用方退回本地估算并标注 ``token_source=estimate``。
    """
    value = getattr(response, "input_tokens", None)
    if type(value) is int and value >= 0:
        return value
    metrics = getattr(response, "metrics", None)
    if isinstance(metrics, Mapping):
        base = metrics.get("baseTokenCount")
        incremental = metrics.get("incrementalTokenCount")
        if (type(base) is int and type(incremental) is int
                and base >= 0 and incremental >= 0):
            return base + incremental
    return None


def _message_chars(messages: Sequence[Mapping]) -> int:
    total = 0
    for message in messages:
        if isinstance(message, Mapping):
            total += len(str(message.get("content") or ""))
    return total


def _cleared_with_excerpt(body: str) -> str:
    excerpt_prefix = MICRO_COMPACT_CLEARED + "\n[excerpt] "
    if body == MICRO_COMPACT_CLEARED or (
        body.startswith(excerpt_prefix)
        and len(body) <= len(excerpt_prefix) + MICRO_COMPACT_EXCERPT_CHARS
    ):
        return body
    text = body.strip()
    # 短结果直接清空，避免新增摘录反而扩大体积。
    if len(text) <= MICRO_COMPACT_EXCERPT_CHARS:
        return MICRO_COMPACT_CLEARED
    return excerpt_prefix + text[:MICRO_COMPACT_EXCERPT_CHARS]
MICRO_COMPACTABLE_TOOLS = micro_compactable_tool_names()


def summary_budget_chars(context_window_tokens: int,
                         ratio: float = SUMMARY_BUDGET_RATIO,
                         retained: RetainedValuePolicy | None = None) -> int:
    """Size one compacted summary as a fraction of the request window."""
    if type(context_window_tokens) is not int or context_window_tokens < 1:
        raise ValueError("context_window_tokens must be a positive integer")
    if type(ratio) not in (int, float) or not 0 < ratio <= 1:
        raise ValueError("summary budget ratio must be within (0, 1]")
    policy = _policy_or_default(retained)
    overhead = len(SUMMARY_PREFIX) + len(policy.reminder()) + 64
    return max(MIN_SUMMARY_CHARS, overhead, int(context_window_tokens * ratio))


class CompactionError(RuntimeError):
    """压缩过程失败的明确类型，便于上层做可恢复处理。"""

    def __init__(self, message: str, *, cause: Exception | None = None):
        super().__init__(message)
        self.cause = cause


class OverflowRecovery:
    """跟踪连续压缩失败和针对性恢复次数，熔断后停止自动尝试。"""

    MAX_CONSECUTIVE_FAILURES = 3
    MAX_TARGETED_RECOVERIES = 1

    def __init__(self):
        self.consecutive_failures = 0
        self.targeted_recoveries = 0

    @property
    def circuit_open(self) -> bool:
        return self.consecutive_failures >= self.MAX_CONSECUTIVE_FAILURES

    def can_attempt(self) -> bool:
        return not self.circuit_open

    def record_failure(self) -> int:
        self.consecutive_failures += 1
        return self.consecutive_failures

    def record_success(self) -> None:
        self.consecutive_failures = 0

    def begin_targeted_recovery(self) -> None:
        if self.targeted_recoveries >= self.MAX_TARGETED_RECOVERIES:
            raise CompactionError("targeted overflow recovery limit reached")
        self.targeted_recoveries += 1


def _one_line(message: dict, limit: int = 300) -> str:
    role = str(message.get("role") or "?")
    content = " ".join(str(message.get("content") or "").split())
    if not content:
        return ""
    if role == "assistant":
        content = content.splitlines()[0] if content.splitlines() else content
    return f"- {role}: {content[:limit]}"


def _select_weighted(lines: list[str], budget: int,
                     weights: Mapping[str, int] | None,
                     extract_values: Callable[[str], Sequence[str]] | None = None,
                     ) -> tuple[list[str], int]:
    """Select high-weight lines first, then return them in chronological order."""
    if budget <= 0 or not lines:
        return [], len(lines)
    ranked = sorted(
        enumerate(lines),
        key=lambda item: (-line_weight(item[1], weights, extract_values), -item[0]))
    chosen: dict[int, str] = {}
    used = 0
    for index, line in ranked:
        cost = len(line) + 1
        if used + cost > budget:
            continue
        chosen[index] = line
        used += cost
        if used >= budget - 16:
            break
    return [chosen[index] for index in sorted(chosen)], len(lines) - len(chosen)


def _text_parts(message: Mapping) -> list[str]:
    content = message.get("content")
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [part["text"] for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)]
    return []


def _call_ids(message: dict) -> set[str]:
    ids = set()
    if message.get("type") == "function_call" and isinstance(message.get("call_id"), str):
        ids.add(message["call_id"])
    calls = message.get("tool_calls")
    if isinstance(calls, list):
        ids.update(item["id"] for item in calls
                   if isinstance(item, dict) and isinstance(item.get("id"), str))
    return ids


def _result_ids(message: dict) -> set[str]:
    ids = set()
    if isinstance(message.get("tool_call_id"), str):
        ids.add(message["tool_call_id"])
    if message.get("type") == "function_call_output" and isinstance(message.get("call_id"), str):
        ids.add(message["call_id"])
    content = message.get("content")
    if isinstance(content, str):
        ids.update(CALL_ID_PATTERN.findall(content))
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                ids.update(CALL_ID_PATTERN.findall(part["text"]))
    return ids


def _safe_cutoff(messages: list[dict], cutoff: int, *, retain_tail_group: bool = False) -> int:
    """Keep call/result groups whole and optionally retain the latest complete group."""
    groups = []
    for start, message in enumerate(messages):
        pending = _call_ids(message)
        if not pending:
            continue
        end = len(messages) - 1
        complete = False
        for index in range(start + 1, len(messages)):
            pending.difference_update(_result_ids(messages[index]))
            if not pending:
                end, complete = index, True
                break
        if groups and start <= groups[-1][1]:
            prior_start, prior_end, prior_complete = groups[-1]
            groups[-1] = (prior_start, max(prior_end, end), prior_complete and complete)
        else:
            groups.append((start, end, complete))

    while True:
        moved = False
        for start, end, complete in groups:
            if start < cutoff <= end:
                is_tail = end == len(messages) - 1
                cutoff = start if not complete or (retain_tail_group and is_tail) else end + 1
                moved = True
                break
        if not moved:
            return min(cutoff, len(messages))


def _tail_token_cutoff(
    rest: list[dict],
    budget: int,
    estimate_tokens: Callable[[Sequence[Mapping]], int] | None,
) -> int:
    """Token 预算切点：从尾部往前累加估算 token，超预算即停，至少留 1 条。

    职责：token 模式下按"原文尾部预算"确定折叠前缀长度。
    契约：估算器可调用时先对 rest 整体只估算一次，scale =
    total_tokens / max(1, total_chars)；不可调用/抛异常/返回非法时
    scale=0.25（chars//4 代理）。
    前置条件：budget 为正整数；rest 可为空。
    易误解点：禁止逐条调用估算器（O(n²)）；scale 是整体折算比，单条成本=
    字符数×scale；返回切点后仍由调用方过 ``_safe_cutoff`` 对齐 call/result 组。
    """
    total_chars = _message_chars(rest)
    scale = 0.25
    if callable(estimate_tokens):
        try:
            total_tokens = estimate_tokens(rest)
            if type(total_tokens) is int and total_tokens >= 0:
                scale = total_tokens / max(1, total_chars)
        except Exception:
            scale = 0.25
    kept = 0
    used = 0.0
    for message in reversed(rest):
        cost = _message_chars([message]) * scale
        if kept >= 1 and used + cost > budget:
            break
        kept += 1
        used += cost
    return max(0, len(rest) - kept)


def _collect_compactable(
    messages: list[dict],
    tool_allowlist: Sequence[str] | None = None,
) -> list[tuple]:
    """按出现顺序收集可压缩结果：(消息索引, 形态, call_id, name)。

    职责：筛出旧工具结果供 micro 压缩清空。
    契约：``tool_allowlist`` 为 None 时不按工具名过滤（现状不变）；非 None 时
    只有 name 命中白名单的结果才可清空，name 为 None（未知工具）视为不命中。
    前置条件：候选结果仍必须先过既有 ``MICRO_COMPACTABLE_TOOLS`` 门槛。
    易误解点：白名单是"可清空"的收紧条件，不替代 MICRO 门槛；openai 形态下
    name 为 None 在旧路径可压缩，给出白名单后即被排除。
    """
    allow = None if tool_allowlist is None else frozenset(tool_allowlist)
    found = []
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "tool" and isinstance(message.get("tool_call_id"), str):
            name = message.get("name")
            if name is None or name in MICRO_COMPACTABLE_TOOLS:
                if allow is None or (name is not None and name in allow):
                    found.append((index, "openai", message["tool_call_id"], name))
            continue
        if role == "user" and isinstance(message.get("content"), str):
            for match in TOOL_RESULT_HEADER.finditer(message["content"]):
                call_id, name = match.group(1), match.group(2)
                if name in MICRO_COMPACTABLE_TOOLS:
                    if allow is None or name in allow:
                        found.append((index, "embedded", call_id, name))
    return found


def _compact_embedded_content(content: str, clear_ids: set[str]) -> tuple[str, bool]:
    matches = list(TOOL_RESULT_HEADER.finditer(content))
    if not matches:
        return content, False
    rebuilt = content[:matches[0].start()]
    touched = False
    for i, match in enumerate(matches):
        next_start = matches[i + 1].start() if i + 1 < len(matches) else len(content)
        if match.group(1) in clear_ids:
            body = content[match.end():next_start].removeprefix("\n")
            if i + 1 < len(matches):
                body = body.removesuffix("\n\n")
            replacement = _cleared_with_excerpt(body)
            if replacement != body:
                rebuilt += match.group(0) + "\n" + replacement
                if i + 1 < len(matches):
                    rebuilt += "\n\n"
                touched = True
                continue
        rebuilt += content[match.start():next_start]
    return rebuilt, touched


def micro_compact_messages(
    messages: Sequence[Mapping],
    keep_recent: int = 4,
    *,
    estimate_tokens: Callable[[Sequence[Mapping]], int] | None = None,
    min_saved_tokens: int = MICRO_COMPACT_MIN_SAVED_TOKENS,
    tool_allowlist: Sequence[str] | None = None,
) -> tuple[list[dict], bool, dict[str, int | bool | str | float | None | tuple[str, ...]]]:
    """轻量压缩：只清空旧工具结果内容，不做整段总结，保留调用/结果对应。

    职责：在不做整段总结的前提下清空旧工具结果内容，保留调用/结果对应。
    契约：``tool_allowlist`` 为 None 时不按工具名过滤（现状不变）；非 None 时
    仅白名单内工具的结果可被清空，name 为 None 视为不命中。
    前置条件：``keep_recent`` 为正整数，``min_saved_tokens`` 为非负整数。
    易误解点：默认路径 meta 键集合保持不变，仅在给出白名单时追加观测字段；
    白名单不替代 ``MICRO_COMPACTABLE_TOOLS`` 既有门槛。

    C3：接入 token 估算器时，压缩后净省 token 不足 ``min_saved_tokens`` 整批
    回滚（消息恢复原样），``changed=False``，第三个返回值记录本次实际净省
    （可为负）与是否回滚。未接估算器时字符→token 折算不可靠，不做回滚判定，
    净省字符数仅作观测记录。
    """
    if type(keep_recent) is not int or keep_recent < 1:
        raise ValueError("keep_recent must be a positive integer")
    if (type(min_saved_tokens) is not int or min_saved_tokens < 0):
        raise ValueError("min_saved_tokens must be a non-negative integer")
    allow_tuple = None if tool_allowlist is None else tuple(tool_allowlist)
    candidate = deepcopy(list(messages))
    compactable = _collect_compactable(candidate, tool_allowlist)
    if len(compactable) <= keep_recent:
        meta: dict[str, int | bool | str | float | None | tuple[str, ...]] = {
            "net_saved_tokens": 0, "net_saved_chars": 0,
            "threshold_tokens": min_saved_tokens, "rolled_back": False,
            "estimate_source": "none"}
        if allow_tuple is not None:
            meta["tool_allowlist"] = allow_tuple
        return candidate, False, meta
    clear = compactable[:-keep_recent]
    clear_ids = {item[2] for item in clear}
    openai_indices = {item[0] for item in clear if item[1] == "openai"}
    embedded_indices = {item[0] for item in clear if item[1] == "embedded"}
    changed = False
    for index in openai_indices:
        old = candidate[index].get("content")
        body = old if isinstance(old, str) else ""
        replacement = _cleared_with_excerpt(body)
        if replacement != body:
            candidate[index]["content"] = replacement
            changed = True
    for index in embedded_indices:
        new_content, touched = _compact_embedded_content(
            candidate[index]["content"], clear_ids)
        if touched:
            candidate[index] = dict(candidate[index])
            candidate[index]["content"] = new_content
            changed = True
    if not changed:
        meta: dict[str, int | bool | str | float | None | tuple[str, ...]] = {
            "net_saved_tokens": 0, "net_saved_chars": 0,
            "threshold_tokens": min_saved_tokens, "rolled_back": False,
            "estimate_source": "none"}
        if allow_tuple is not None:
            meta["tool_allowlist"] = allow_tuple
        return list(messages), False, meta

    net_chars = _message_chars(list(messages)) - _message_chars(candidate)
    net_tokens = net_chars // 4
    estimate_source = "chars_proxy"
    if callable(estimate_tokens):
        try:
            before_tokens = estimate_tokens(list(messages))
            after_tokens = estimate_tokens(candidate)
            if (type(before_tokens) is int and type(after_tokens) is int
                    and before_tokens >= 0 and after_tokens >= 0):
                net_tokens = before_tokens - after_tokens
                estimate_source = "estimator"
        except Exception:
            estimate_source = "chars_proxy"

    meta: dict[str, int | bool | str | float | None | tuple[str, ...]] = {
        "net_saved_tokens": net_tokens,
        "net_saved_chars": net_chars,
        "threshold_tokens": min_saved_tokens,
        "rolled_back": False,
        "estimate_source": estimate_source,
    }
    if allow_tuple is not None:
        meta["tool_allowlist"] = allow_tuple
    if estimate_source == "estimator" and net_tokens < min_saved_tokens:
        # 收益不足以补偿丢失的细节，整批回滚到原始消息。
        return deepcopy(list(messages)), False, {**meta, "rolled_back": True}
    return candidate, True, meta


def compact_messages(messages: list[dict], max_messages: int = 20,
                     keep_recent: int = 12,
                     summary_chars: int | None = None,
                     weights: Mapping[str, int] | None = None,
                     retained: RetainedValuePolicy | None = None,
                     extract_values: Callable[[str], Sequence[str]] | None = None,
                     *,
                     keep_recent_tokens: int | None = None,
                     estimate_tokens: Callable[[Sequence[Mapping]], int] | None = None,
                     retain_tail_group: bool = False,
                     ) -> tuple[list[dict], str]:
    """把早期历史折进一条预算内摘要，保留前缀指令、原始请求与尾部原文。

    职责：确定性折叠一轮历史，产出 ``(compacted, summary)``；不触发模型调用。
    契约：``keep_recent_tokens`` 为 None 时完全走既有按条数 ``keep_recent``
    路径，返回消息逐字节不变；为非 None 正整数时按"原文尾部 token 预算"从
    rest 尾部往前累加折算，超预算即停，至少保留 1 条。token 模式保留末尾完整
    工具批次，按条数模式可由 retain_tail_group 启用该策略。
    前置条件：``summary_chars`` 不低于 ``MIN_SUMMARY_CHARS``；token 预算由
    上层按 keep_recent/min_tokens 合并后传入，本函数不做二次合并。
    易误解点：token 模式只改切点，protected 前缀与 summary 文本生成路径不变；
    估算器对 rest 整体只调用一次，禁止逐条估算；切点仍过 ``_safe_cutoff``。
    """
    policy = _policy_or_default(retained)
    if summary_chars is None:
        # Compatibility default for callers that have no request window.  The
        # runtime passes a window-sized budget via summary_budget_chars().
        summary_chars = 4000
    if type(summary_chars) is not int or summary_chars < MIN_SUMMARY_CHARS:
        raise ValueError(
            f"summary_chars must be an integer of at least {MIN_SUMMARY_CHARS}")
    if keep_recent_tokens is not None and (
            type(keep_recent_tokens) is not int or keep_recent_tokens < 1):
        raise ValueError("keep_recent_tokens must be None or a positive integer")
    if len(messages) <= max_messages or len(messages) < 2:
        return messages, ""

    # Keep the leading instruction block and original user request verbatim.
    # The summary describes later conversation history, so placing it after
    # the original request preserves the task's meaning across repeated passes.
    protected_indices = set()
    for index, message in enumerate(messages):
        if (not isinstance(message, dict)
                or message.get("role") not in {"system", "developer"}):
            break
        protected_indices.add(index)
    initial_request_index = None
    for index in range(len(protected_indices), len(messages)):
        message = messages[index]
        if not isinstance(message, dict):
            break
        role = message.get("role")
        if role in {"assistant", "tool", "function"}:
            break
        if (role == "user"
                and not str(message.get("content") or "").startswith(SUMMARY_PREFIX)):
            initial_request_index = index
            break
    if initial_request_index is not None:
        protected_indices.add(initial_request_index)

    protected = [message for index, message in enumerate(messages)
                 if index in protected_indices]
    rest = [message for index, message in enumerate(messages)
            if index not in protected_indices]
    old_summary = ""
    for message in rest:
        content = str(message.get("content") or "")
        if content.startswith(SUMMARY_PREFIX):
            old_summary = content
            break

    if keep_recent_tokens is None:
        cutoff = max(0, len(rest) - max(1, keep_recent))
    else:
        cutoff = _tail_token_cutoff(rest, keep_recent_tokens, estimate_tokens)
    cutoff = _safe_cutoff(
        rest, cutoff,
        retain_tail_group=retain_tail_group or keep_recent_tokens is not None,
    )
    if cutoff == 0 and old_summary:
        return messages, ""
    dropped = [message for message in rest[:cutoff]
               if not str(message.get("content") or "").startswith(SUMMARY_PREFIX)]
    if not dropped and not old_summary:
        return messages, ""

    # A previous summary is copied verbatim and can otherwise consume the whole
    # budget, pushing newly folded lines out of the summary.  Cap it and keep
    # the most recent folded lines, which describe the current working state.
    old_body = old_summary[len(SUMMARY_PREFIX):].lstrip() if old_summary else ""
    reminder = policy.reminder()
    if old_body:
        old_body = "\n".join(line for line in old_body.splitlines()
                             if line.strip() != reminder)
    retained_values = policy.extract(
        ([{"role": "user", "content": old_summary}] if old_summary else []) + dropped)
    retained_line = policy.render(retained_values[:MAX_RETAINED_VALUES])
    fixed = (len(SUMMARY_PREFIX) + 1 + len(reminder) + 1
             + (len(retained_line) + 1 if retained_line else 0))
    budget = max(0, summary_chars - fixed)

    lines = []
    if old_body:
        old_lines = [line for line in old_body.splitlines() if line.strip()]
        selected, elided = _select_weighted(
            old_lines, max(0, budget // 3), weights, extract_values)
        if elided:
            selected.insert(0, SUMMARY_HEAD_TRUNCATED)
        old_body = "\n".join(selected)
        if old_body:
            lines.append(old_body)
            budget -= len(old_body) + 1

    new_lines = [line for line in (_one_line(message) for message in dropped) if line]
    selected, elided = _select_weighted(new_lines, budget, weights, extract_values)
    if elided:
        selected.insert(0, f"- [... {elided} earlier message line(s) elided by weight]")
    lines.extend(selected)

    summary = SUMMARY_PREFIX + "\n" + "\n".join(lines)
    if retained_line:
        summary += "\n" + retained_line
    if reminder:
        summary += "\n" + reminder
    summary = summary[:summary_chars]

    compacted = list(protected)
    compacted.append({"role": "user", "content": summary})
    compacted.extend(rest[cutoff:])
    return compacted, summary


def compact_messages_to_fit(
    messages: Sequence[Mapping],
    fits_request: Callable[[Sequence[Mapping], int], bool],
    *,
    minimum_output_tokens: int = 1,
    summary_chars: int | None = None,
    weights: Mapping[str, int] | None = None,
    retained: RetainedValuePolicy | None = None,
    extract_values: Callable[[str], Sequence[str]] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> tuple[list[dict], bool, dict[str, int | str] | None]:
    """Compact a request-local view until its smallest usable response fits.

    The third value names the original ordinals folded into the summary and
    the summary digest. It is absent when the original view already fits.
    """
    if not callable(fits_request):
        raise TypeError("fits_request must be callable")
    if type(minimum_output_tokens) is not int or minimum_output_tokens < 1:
        raise ValueError("minimum_output_tokens must be a positive integer")
    candidate = deepcopy(list(messages))
    original_ordinals = {id(message): index for index, message in enumerate(candidate)}
    try:
        already_fits = fits_request(candidate, minimum_output_tokens)
    except CompactionError:
        raise
    except Exception as exc:
        raise CompactionError(
            f"input token estimation failed: {type(exc).__name__}: {exc}",
            cause=exc) from exc
    if already_fits:
        return candidate, False, None

    summary = ""
    for keep_recent in (12, 8, 4, 2, 1):
        if should_cancel is not None and should_cancel():
            raise CompactionError("run cancelled during context compaction")
        compacted, summary_text = compact_messages(
            candidate, max_messages=0, keep_recent=keep_recent,
            summary_chars=summary_chars, weights=weights, retained=retained,
            extract_values=extract_values, retain_tail_group=keep_recent > 1,
        )
        if compacted != candidate:
            candidate = compacted
            if summary_text:
                summary = summary_text
        try:
            fitted = fits_request(candidate, minimum_output_tokens)
        except CompactionError:
            raise
        except Exception as exc:
            raise CompactionError(
                f"input token estimation failed: {type(exc).__name__}: {exc}",
                cause=exc) from exc
        if fitted:
            break
    folded = [original_ordinals[message_id] for message_id in original_ordinals
              if message_id not in {id(item) for item in candidate}]
    provenance = None
    if folded and summary:
        provenance = {
            "folded_ordinal_start": min(folded),
            "folded_ordinal_end": max(folded),
            "summary_sha256": hashlib.sha256(summary.encode("utf-8")).hexdigest(),
        }
    return candidate, candidate != list(messages), provenance


DEFAULT_AUTO_COMPACT_RATIO = 0.8


def _window_ratio(name: str, default: str) -> float:
    raw = os.environ.get(name, default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return float(default)
    if not 0 < value <= 1:
        return float(default)
    return value


# 窗口用量分级。只发布 warning / blocking 两个切点；danger 仅在显式给出中间切点时出现。
CONTEXT_WINDOW_WARNING_RATIO = _window_ratio("CHAMPION_CONTEXT_WINDOW_WARNING_RATIO", "0.85")
CONTEXT_WINDOW_BLOCKING_RATIO = _window_ratio("CHAMPION_CONTEXT_WINDOW_BLOCKING_RATIO", "0.95")
_DANGER_RATIO_RAW = os.environ.get("CHAMPION_CONTEXT_WINDOW_DANGER_RATIO")
CONTEXT_WINDOW_DANGER_RATIO = (
    _window_ratio("CHAMPION_CONTEXT_WINDOW_DANGER_RATIO", "0")
    if _DANGER_RATIO_RAW else None
)


def context_window_grade(
    estimated_input_tokens: int,
    context_window_tokens: int,
    *,
    warning_ratio: float = CONTEXT_WINDOW_WARNING_RATIO,
    blocking_ratio: float = CONTEXT_WINDOW_BLOCKING_RATIO,
    danger_ratio: float | None = CONTEXT_WINDOW_DANGER_RATIO,
) -> str:
    """Map an estimated input share of the window to ok, warning, danger, or blocking."""
    if type(estimated_input_tokens) is not int or estimated_input_tokens < 0:
        raise ValueError("estimated_input_tokens must be a non-negative integer")
    if type(context_window_tokens) is not int or context_window_tokens < 1:
        raise ValueError("context_window_tokens must be a positive integer")
    if type(warning_ratio) not in {int, float} or type(blocking_ratio) not in {int, float}:
        raise ValueError("window ratios must be numbers")
    if not 0 < float(warning_ratio) < float(blocking_ratio) <= 1:
        raise ValueError("warning ratio must be below blocking ratio")
    if danger_ratio is not None and (
            type(danger_ratio) not in {int, float}
            or not float(warning_ratio) < float(danger_ratio) < float(blocking_ratio)):
        danger_ratio = None
    ratio = estimated_input_tokens / context_window_tokens
    if ratio >= blocking_ratio:
        return "blocking"
    if danger_ratio is not None and ratio >= danger_ratio:
        return "danger"
    if ratio >= warning_ratio:
        return "warning"
    return "ok"


def maybe_auto_compact_messages(
    messages: Sequence[Mapping],
    *,
    estimate_input_tokens: Callable[[Sequence[Mapping]], int],
    context_window_tokens: int,
    compact_ratio: float = DEFAULT_AUTO_COMPACT_RATIO,
    keep_recent: int = 12,
    summary_chars: int | None = None,
    weights: Mapping[str, int] | None = None,
    retained: RetainedValuePolicy | None = None,
    extract_values: Callable[[str], Sequence[str]] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    provider_input_tokens: int | None = None,
    keep_recent_tokens: int | None = None,
) -> tuple[list[dict], bool, dict[str, int | str | float | bool | None] | None]:
    """Proactively compact history once it fills compact_ratio of the window.

    职责：模型调用前按窗口占用主动折叠历史，复用确定性 compact_messages，
    不触发额外模型调用；provenance 记录触发尺子、来源与保留口径。
    契约：``keep_recent_tokens`` 为 None 时走既有按条数梯度保留；为非 None
    正整数时 keep 链退化为单元素 ``[keep_recent_tokens]``，不再走 12→8→4→2→1
    梯度，``MAX_AUTO_COMPACT_PASSES`` 仍是硬上限。
    前置条件：``estimate_input_tokens`` 可调用；``context_window_tokens`` 为正
    整数；``compact_ratio`` 落在 (0,1]；``keep_recent`` 为正整数。
    易误解点：token 模式下估算器透传给 compact_messages 做整体一次估算；
    provenance 的 ``kept_message_count`` 是 summary 消息之后原样保留的条数，
    ``keep_recent_tokens`` 可记录为 None。

    Runs before the model call so compaction triggers at 80% instead of waiting
    for an overflow. It reuses the deterministic compact_messages, so no extra
    model call is made; the returned provenance records the trigger and source.

    C1：触发尺子优先用 provider 上一轮返回的真实输入用量
    (``provider_input_tokens``)，没有才退回本地估算；``token_source`` 标明
    尺子来源。C2：触发线仍按 ``compact_ratio``，单趟折叠目标为
    ``compact_ratio * TARGET_RATIO_FACTOR``；压完复评仍高于触发线则继续折，
    直到低于触发线或命中 ``MAX_AUTO_COMPACT_PASSES`` 趟数上限。
    """
    if not callable(estimate_input_tokens):
        raise TypeError("estimate_input_tokens must be callable")
    if type(context_window_tokens) is not int or context_window_tokens < 1:
        raise ValueError("context_window_tokens must be a positive integer")
    if type(compact_ratio) not in {int, float} or not 0 < compact_ratio <= 1:
        raise ValueError("compact_ratio must be within (0, 1]")
    if type(keep_recent) is not int or keep_recent < 1:
        raise ValueError("keep_recent must be a positive integer")
    if keep_recent_tokens is not None and (
            type(keep_recent_tokens) is not int or keep_recent_tokens < 1):
        raise ValueError("keep_recent_tokens must be None or a positive integer")

    if should_cancel is not None and should_cancel():
        raise CompactionError("run cancelled during context compaction")
    candidate = deepcopy(list(messages))
    original_candidate = candidate

    # C1：provider 真实用量优先；缺失/非法时退回本地估算并标注来源。
    if type(provider_input_tokens) is int and provider_input_tokens >= 0:
        trigger_tokens = provider_input_tokens
        token_source = "provider"
    else:
        try:
            trigger_tokens = estimate_input_tokens(candidate)
        except Exception as exc:
            raise CompactionError(
                f"input token estimation failed: {type(exc).__name__}: {exc}",
                cause=exc) from exc
        if type(trigger_tokens) is not int or trigger_tokens < 0:
            raise CompactionError("token estimator must return a non-negative integer")
        token_source = "estimate"

    threshold = int(context_window_tokens * compact_ratio)
    target_threshold = int(context_window_tokens * compact_ratio * TARGET_RATIO_FACTOR)
    if trigger_tokens < threshold:
        return candidate, False, None

    # C2：首趟用调用方给的 keep_recent，后续趟按梯度收紧；总趟数受上限约束。
    # token 模式：keep 链退化为单元素 [keep_recent_tokens]，不再走条数梯度；
    # MAX_AUTO_COMPACT_PASSES 仍是硬上限。
    if keep_recent_tokens is None:
        keep_recent_chain = [keep_recent] + [
            recent for recent in _PASS_KEEP_RECENT if recent < keep_recent]
        keep_recent_chain = keep_recent_chain[:MAX_AUTO_COMPACT_PASSES]
    else:
        keep_recent_chain = [keep_recent_tokens]

    summary = ""
    fold_passes = 0
    hit_pass_limit = False
    for pass_index, pass_keep_recent in enumerate(keep_recent_chain):
        if should_cancel is not None and should_cancel():
            raise CompactionError("run cancelled during context compaction")
        try:
            if keep_recent_tokens is None:
                compacted, summary_text = compact_messages(
                    candidate, max_messages=0, keep_recent=pass_keep_recent,
                    summary_chars=summary_chars, weights=weights, retained=retained,
                    extract_values=extract_values)
            else:
                compacted, summary_text = compact_messages(
                    candidate, max_messages=0, keep_recent=keep_recent,
                    keep_recent_tokens=pass_keep_recent,
                    estimate_tokens=estimate_input_tokens,
                    summary_chars=summary_chars, weights=weights, retained=retained,
                    extract_values=extract_values)
        except Exception as exc:
            raise CompactionError(
                f"history compaction failed: {type(exc).__name__}: {exc}",
                cause=exc) from exc
        if compacted == candidate or not summary_text:
            # The deterministic pass cannot fold anything further; leave the
            # overflow path to handle it instead of emitting a hollow event.
            break
        candidate = compacted
        summary = summary_text
        fold_passes += 1

        # 折叠后历史已变，provider 旧计数不再对应；复评尺子只能用本地估算。
        try:
            current = estimate_input_tokens(candidate)
        except Exception as exc:
            raise CompactionError(
                f"input token estimation failed: {type(exc).__name__}: {exc}",
                cause=exc) from exc
        if type(current) is not int or current < 0:
            raise CompactionError("token estimator must return a non-negative integer")
        if current < threshold:
            break
        if fold_passes >= MAX_AUTO_COMPACT_PASSES:
            hit_pass_limit = True
            break

    if fold_passes == 0:
        return candidate, False, None

    surviving_ids = {id(item) for item in candidate}
    folded = [index for index, original in enumerate(original_candidate)
              if id(original) not in surviving_ids]
    summary_index = next(
        (index for index, item in enumerate(candidate)
         if isinstance(item, dict)
         and str(item.get("content") or "").startswith(SUMMARY_PREFIX)),
        -1)
    # summary 消息之后原样保留的条数；未定位到摘要时记 0。
    kept_message_count = (
        len(candidate) - summary_index - 1 if summary_index >= 0 else 0)
    provenance: dict[str, int | str | float | bool | None] = {
        "auto_compact_ratio": compact_ratio,
        "target_ratio": compact_ratio * TARGET_RATIO_FACTOR,
        "token_source": token_source,
        "trigger_tokens": trigger_tokens,
        "trigger_estimated_tokens": trigger_tokens,
        "trigger_threshold_tokens": threshold,
        "target_threshold_tokens": target_threshold,
        "fold_passes": fold_passes,
        "pass_limit": MAX_AUTO_COMPACT_PASSES,
        "hit_pass_limit": hit_pass_limit,
        "pass_limit_reason": (
            "auto 压缩单轮最多折叠 MAX_AUTO_COMPACT_PASSES 趟，"
            "避免摘要被反复挤压丢失领域关键值；超限后交还 overflow 路径"),
        "compaction_source": "auto_compact",
        "summary_sha256": hashlib.sha256(summary.encode("utf-8")).hexdigest(),
        "keep_recent_tokens": keep_recent_tokens,
        "kept_message_count": kept_message_count,
    }
    if folded:
        provenance["folded_ordinal_start"] = min(folded)
        provenance["folded_ordinal_end"] = max(folded)
    return candidate, True, provenance
