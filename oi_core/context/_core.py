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


def _cleared_with_excerpt(body: str) -> str:
    text = (body or "").strip()
    # 短结果直接清空：保留摘录反而不缩反胀，破坏压缩收益与探针判定。
    if len(text) <= MICRO_COMPACT_EXCERPT_CHARS:
        return MICRO_COMPACT_CLEARED
    return MICRO_COMPACT_CLEARED + "\n[excerpt] " + text[:MICRO_COMPACT_EXCERPT_CHARS]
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


def _safe_cutoff(messages: list[dict], cutoff: int) -> int:
    """Move history compaction boundaries past complete tool call/result groups."""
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
                cutoff = end + 1 if complete else start
                moved = True
                break
        if not moved:
            return min(cutoff, len(messages))


def _collect_compactable(messages: list[dict]) -> list[tuple]:
    """按出现顺序收集可压缩结果：(消息索引, 形态, call_id, name)。"""
    found = []
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "tool" and isinstance(message.get("tool_call_id"), str):
            name = message.get("name")
            if name is None or name in MICRO_COMPACTABLE_TOOLS:
                found.append((index, "openai", message["tool_call_id"], name))
            continue
        if role == "user" and isinstance(message.get("content"), str):
            for match in TOOL_RESULT_HEADER.finditer(message["content"]):
                call_id, name = match.group(1), match.group(2)
                if name in MICRO_COMPACTABLE_TOOLS:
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
            rebuilt += match.group(0) + "\n" + _cleared_with_excerpt(
                content[match.end():next_start])
            if i + 1 < len(matches):
                rebuilt += "\n\n"
            touched = True
        else:
            rebuilt += content[match.start():next_start]
    return rebuilt, touched


def micro_compact_messages(messages: Sequence[Mapping], keep_recent: int = 4
                           ) -> tuple[list[dict], bool]:
    """轻量压缩：只清空旧工具结果内容，不做整段总结，保留调用/结果对应。"""
    if type(keep_recent) is not int or keep_recent < 1:
        raise ValueError("keep_recent must be a positive integer")
    candidate = deepcopy(list(messages))
    compactable = _collect_compactable(candidate)
    if len(compactable) <= keep_recent:
        return candidate, False
    clear = compactable[:-keep_recent]
    clear_ids = {item[2] for item in clear}
    openai_indices = {item[0] for item in clear if item[1] == "openai"}
    embedded_indices = {item[0] for item in clear if item[1] == "embedded"}
    changed = False
    for index in openai_indices:
        candidate[index] = dict(candidate[index])
        old = candidate[index].get("content")
        candidate[index]["content"] = _cleared_with_excerpt(
            old if isinstance(old, str) else "")
        changed = True
    for index in embedded_indices:
        new_content, touched = _compact_embedded_content(
            candidate[index]["content"], clear_ids)
        if touched:
            candidate[index] = dict(candidate[index])
            candidate[index]["content"] = new_content
            changed = True
    if not changed:
        return list(messages), False
    return candidate, True


def compact_messages(messages: list[dict], max_messages: int = 20,
                     keep_recent: int = 12,
                     summary_chars: int | None = None,
                     weights: Mapping[str, int] | None = None,
                     retained: RetainedValuePolicy | None = None,
                     extract_values: Callable[[str], Sequence[str]] | None = None,
                     ) -> tuple[list[dict], str]:
    policy = _policy_or_default(retained)
    if summary_chars is None:
        # Compatibility default for callers that have no request window.  The
        # runtime passes a window-sized budget via summary_budget_chars().
        summary_chars = 4000
    if type(summary_chars) is not int or summary_chars < MIN_SUMMARY_CHARS:
        raise ValueError(
            f"summary_chars must be an integer of at least {MIN_SUMMARY_CHARS}")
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

    cutoff = max(0, len(rest) - max(1, keep_recent))
    cutoff = _safe_cutoff(rest, cutoff)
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
            extract_values=extract_values,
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
) -> tuple[list[dict], bool, dict[str, int | str | float] | None]:
    """Proactively compact history once it fills compact_ratio of the window.

    Runs before the model call so compaction triggers at 80% instead of waiting
    for an overflow. It reuses the deterministic compact_messages, so no extra
    model call is made; the returned provenance records the trigger and source.
    """
    if not callable(estimate_input_tokens):
        raise TypeError("estimate_input_tokens must be callable")
    if type(context_window_tokens) is not int or context_window_tokens < 1:
        raise ValueError("context_window_tokens must be a positive integer")
    if type(compact_ratio) not in {int, float} or not 0 < compact_ratio <= 1:
        raise ValueError("compact_ratio must be within (0, 1]")
    if type(keep_recent) is not int or keep_recent < 1:
        raise ValueError("keep_recent must be a positive integer")

    if should_cancel is not None and should_cancel():
        raise CompactionError("run cancelled during context compaction")
    candidate = deepcopy(list(messages))
    try:
        input_estimate = estimate_input_tokens(candidate)
    except Exception as exc:
        raise CompactionError(
            f"input token estimation failed: {type(exc).__name__}: {exc}",
            cause=exc) from exc
    if type(input_estimate) is not int or input_estimate < 0:
        raise CompactionError("token estimator must return a non-negative integer")
    threshold = int(context_window_tokens * compact_ratio)
    if input_estimate < threshold:
        return candidate, False, None

    try:
        compacted, summary = compact_messages(
            candidate, max_messages=0, keep_recent=keep_recent,
            summary_chars=summary_chars, weights=weights, retained=retained,
            extract_values=extract_values)
    except Exception as exc:
        raise CompactionError(
            f"history compaction failed: {type(exc).__name__}: {exc}",
            cause=exc) from exc
    if compacted == candidate or not summary:
        # The deterministic pass cannot fold anything further; leave the
        # overflow path to handle it instead of emitting a hollow event.
        return candidate, False, None

    surviving_ids = {id(item) for item in compacted}
    folded = [index for index, original in enumerate(candidate)
              if id(original) not in surviving_ids]
    provenance = {
        "auto_compact_ratio": compact_ratio,
        "trigger_estimated_tokens": input_estimate,
        "trigger_threshold_tokens": threshold,
        "compaction_source": "auto_compact",
        "summary_sha256": hashlib.sha256(summary.encode("utf-8")).hexdigest(),
    }
    if folded:
        provenance["folded_ordinal_start"] = min(folded)
        provenance["folded_ordinal_end"] = max(folded)
    return compacted, True, provenance
