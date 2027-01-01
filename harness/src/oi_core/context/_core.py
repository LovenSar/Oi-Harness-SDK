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
from functools import lru_cache
import hashlib
import json
import os
import re
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any

from ..contracts import NullRetainedValuePolicy, RetainedValuePolicy
from ..note_memory import line_weight
from ..tools import micro_compactable_tool_names
from ..transport.json_codec import dumps_bytes

SUMMARY_PREFIX = "[COMPACTED CONTEXT]"
_TOOL_SUCCESS_STATUSES = frozenset({"completed", "success", "ok"})
_TOOL_SUCCESS_REMINDER = (
    "工具结果已成功记录，除非验收明确要求重试，不要重复同一工具调用")
_TOOL_PATH_SUCCESS_REMINDER = (
    "工具正文未保留时按授权路径重读恢复证据；路径列表不是文件内容")
_TOOL_NAME_EVIDENCE_PREFIX = "- 已完成工具："
_TOOL_PATH_EVIDENCE_PREFIX = "- 已完成授权文件路径："
_TOOL_DIGEST_EVIDENCE_PREFIX = "- 工具结果证据："
_TOOL_DIGEST_LINE_RE = re.compile(
    r"^- 工具结果证据：([^\s]+) sha256=([0-9a-f]{64}) chars=(\d+)$")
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
    多次尝试时，仅当 ``request_attempts`` 是严格大于 1 的整数，且
    ``metrics`` 显式包含 ``last_request_input_tokens`` 键时优先读取该值。
    键存在但值非法或为 None 时返回 None；键缺失时保留下方既有解析行为。
    """
    attempts = getattr(response, "request_attempts", None)
    metrics = getattr(response, "metrics", None)
    if type(attempts) is int and attempts > 1 and isinstance(metrics, Mapping):
        if "last_request_input_tokens" in metrics:
            value = metrics["last_request_input_tokens"]
            return value if type(value) is int and value >= 0 else None
    value = getattr(response, "input_tokens", None)
    if type(value) is int and value >= 0:
        return value
    if isinstance(metrics, Mapping):
        base = metrics.get("baseTokenCount")
        incremental = metrics.get("incrementalTokenCount")
        if (type(base) is int and type(incremental) is int
                and base >= 0 and incremental >= 0):
            return base + incremental
    return None


_MAX_CACHED_TEXT_CHARS = 16384
_MAX_CACHED_DICT_KEYS = 12
_ESTIMATION_CACHE_SIZE = 1024


def _json_utf8_bytes(value: Any) -> bytes:
    """Serialize *value* to compact UTF-8 JSON bytes via orjson with stdlib fallback."""
    try:
        return dumps_bytes(value)
    except TypeError:
        return json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), default=str
        ).encode("utf-8")


@lru_cache(maxsize=_ESTIMATION_CACHE_SIZE)
def _cached_text_utf8_bytes(text: str) -> int:
    return len(text.encode("utf-8", "replace"))


@lru_cache(maxsize=_ESTIMATION_CACHE_SIZE)
def _cached_flat_message_utf8_bytes(key: tuple[tuple[str, Any], ...]) -> int:
    message = {
        item_key: (item_val[1] if type(item_val) is tuple else item_val)
        for item_key, item_val in key
    }
    return len(_json_utf8_bytes(message))


def _flat_message_cache_key(message: Mapping[Any, Any]) -> tuple[tuple[str, Any], ...] | None:
    """Build an immutable cache key for flat scalar dicts; return None otherwise."""
    if type(message) is not dict or len(message) > _MAX_CACHED_DICT_KEYS:
        return None
    total_chars = 0
    items: list[tuple[str, Any]] = []
    for key, value in message.items():
        if type(key) is not str:
            return None
        vtype = type(value)
        if vtype is str:
            total_chars += len(value)
            if total_chars > _MAX_CACHED_TEXT_CHARS:
                return None
            items.append((key, value))
        elif value is None:
            items.append((key, None))
        elif vtype in (int, float, bool):
            # Include exact type so int(1), bool(True), and float(1.0) never collide.
            items.append((key, (vtype, value)))
        else:
            return None
    return tuple(items)


def text_utf8_bytes(text: str) -> int:
    """Return UTF-8 byte length of *text*, caching bounded immutable chunks."""
    if type(text) is str and len(text) <= _MAX_CACHED_TEXT_CHARS:
        return _cached_text_utf8_bytes(text)
    return len(str(text).encode("utf-8", "replace"))


def message_utf8_bytes(message: Mapping[Any, Any]) -> int:
    """Return compact JSON UTF-8 byte length of a single message mapping.

    Only flat dicts of immutable scalars are cached (keyed by immutable
    typed values) so in-place dict or nested-container mutations never yield
    stale counts.
    """
    cache_key = _flat_message_cache_key(message)
    if cache_key is not None:
        return _cached_flat_message_utf8_bytes(cache_key)
    return len(_json_utf8_bytes(message if type(message) is dict else dict(message)))


def messages_utf8_bytes(messages: Sequence[Mapping[Any, Any]]) -> int:
    """Return compact JSON UTF-8 byte length for a message sequence via orjson."""
    if not messages:
        return 2
    seq = messages if type(messages) is list else list(messages)
    return len(_json_utf8_bytes(seq))


def payload_utf8_bytes(messages: Sequence[Mapping[Any, Any]]) -> int:
    """Return request payload UTF-8 byte count matching ``oi_core.budget``."""
    return messages_utf8_bytes(messages) + 16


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


def _is_successful_tool_result(message: Mapping) -> bool:
    is_legacy_tool = message.get("role") == "tool"
    is_responses_output = message.get("type") == "function_call_output"
    if not is_legacy_tool and not is_responses_output:
        return False
    if message.get("is_error") is True or "error" in message:
        return False
    return ("status" not in message
            or message.get("status") in _TOOL_SUCCESS_STATUSES)


def _tool_result_text(message: Mapping) -> str | None:
    """Return text from either legacy tool or Responses output messages."""
    field = "output" if message.get("type") == "function_call_output" else "content"
    value = message.get(field)
    return value if type(value) is str else None


def _has_successful_tool_result(messages: Sequence[Mapping]) -> bool:
    return any(
        isinstance(message, Mapping) and _is_successful_tool_result(message)
        for message in messages)


def _successful_tool_names(messages: Sequence[Mapping]) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for message in messages:
        if not isinstance(message, Mapping) or not _is_successful_tool_result(message):
            continue
        name = message.get("name")
        if type(name) is not str:
            continue
        name = name.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        names.append(name)
    return names


def _tool_call_id(call: Mapping) -> str | None:
    for key in ("id", "call_id", "tool_call_id"):
        value = call.get(key)
        if type(value) is str and value.strip():
            return value
    return None


def _tool_call_arguments(call: Mapping) -> Mapping | None:
    arguments = call.get("arguments")
    function = call.get("function")
    if arguments is None and isinstance(function, Mapping):
        arguments = function.get("arguments")
    if isinstance(arguments, Mapping):
        return arguments
    if type(arguments) is not str:
        return None
    try:
        parsed = json.loads(arguments)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, Mapping) else None


def _tool_call_arguments_by_id(messages: Sequence[Mapping]) -> dict[str, Mapping]:
    calls: dict[str, Mapping] = {}
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        candidates: list[Mapping] = []
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, (list, tuple)):
            candidates.extend(
                call for call in tool_calls if isinstance(call, Mapping))
        if message.get("type") == "function_call":
            candidates.append(message)
        function_call = message.get("function_call")
        if isinstance(function_call, Mapping):
            candidates.append(function_call)
        for call in candidates:
            call_id = _tool_call_id(call)
            arguments = _tool_call_arguments(call)
            if call_id is not None and arguments is not None:
                calls[call_id] = arguments
    return calls


def _tool_call_names_by_id(messages: Sequence[Mapping]) -> dict[str, str]:
    names: dict[str, str] = {}
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        candidates: list[tuple[Mapping, bool]] = []
        tool_calls = message.get("tool_calls")
        if (message.get("role") == "assistant"
                and isinstance(tool_calls, (list, tuple))):
            candidates.extend(
                (call, False) for call in tool_calls if isinstance(call, Mapping))
        if message.get("type") == "function_call":
            candidates.append((message, True))
        function_call = message.get("function_call")
        if (message.get("role") == "assistant"
                and isinstance(function_call, Mapping)):
            candidates.append((function_call, True))
        for call, is_function_call in candidates:
            raw_id = call.get("call_id" if is_function_call else "id")
            call_id = raw_id if type(raw_id) is str and raw_id.strip() else None
            function = call.get("function")
            name = call.get("name")
            if name is None and isinstance(function, Mapping):
                name = function.get("name")
            if (call_id is not None and type(name) is str
                    and name.strip()):
                names[call_id] = name.strip()
    return names


def _tool_result_call_id(message: Mapping) -> str | None:
    for key in ("tool_call_id", "call_id"):
        value = message.get(key)
        if type(value) is str and value.strip():
            return value
    return None


def _projectable_relative_path(value: Any) -> str | None:
    if type(value) is not str or not value.strip() or any(
            char in value for char in "\r\n"):
        return None
    try:
        posix = PurePosixPath(value)
        windows = PureWindowsPath(value)
    except (TypeError, ValueError):
        return None
    if (value.startswith(("/", "\\"))
            or posix.is_absolute() or windows.is_absolute()
            or bool(windows.drive)):
        return None
    return value


def _successful_tool_paths(messages: Sequence[Mapping]) -> list[str]:
    calls = _tool_call_arguments_by_id(messages)
    paths: list[str] = []
    seen: set[str] = set()
    for message in messages:
        if (not isinstance(message, Mapping)
                or not _is_successful_tool_result(message)):
            continue
        call_id = _tool_result_call_id(message)
        arguments = calls.get(call_id) if call_id is not None else None
        if arguments is None:
            continue
        path = _projectable_relative_path(arguments.get("path"))
        if path is None or path in seen:
            continue
        seen.add(path)
        paths.append(path)
    return paths


def _summary_tool_names(summary: str) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for line in summary.splitlines():
        line = line.strip()
        if not line.startswith(_TOOL_NAME_EVIDENCE_PREFIX):
            continue
        name = line[len(_TOOL_NAME_EVIDENCE_PREFIX):].strip()
        if not name or name in seen:
            continue
        seen.add(name)
        names.append(name)
    return names


def _summary_tool_paths(summary: str) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()
    for line in summary.splitlines():
        line = line.strip()
        if not line.startswith(_TOOL_PATH_EVIDENCE_PREFIX):
            continue
        path = _projectable_relative_path(
            line[len(_TOOL_PATH_EVIDENCE_PREFIX):].strip())
        if path is None or path in seen:
            continue
        seen.add(path)
        paths.append(path)
    return paths


def _tool_name_lines(names: Sequence[str]) -> list[str]:
    return [_TOOL_NAME_EVIDENCE_PREFIX + name for name in names]


def _tool_path_lines(paths: Sequence[str]) -> list[str]:
    return [_TOOL_PATH_EVIDENCE_PREFIX + path for path in paths]


def _successful_tool_digests(messages: Sequence[Mapping]) -> list[str]:
    digests: list[str] = []
    seen: set[str] = set()
    call_names = _tool_call_names_by_id(messages)
    for message in messages:
        if (not isinstance(message, Mapping)
                or not _is_successful_tool_result(message)):
            continue
        content = _tool_result_text(message)
        call_id = _tool_result_call_id(message)
        name = call_names.get(call_id) if call_id is not None else None
        if content is None or not name:
            continue
        digest = hashlib.sha256(content.encode("utf-8", "replace")).hexdigest()
        line = (f"{_TOOL_DIGEST_EVIDENCE_PREFIX}{name.strip()} "
                f"sha256={digest} chars={len(content)}")
        if line in seen:
            continue
        seen.add(line)
        digests.append(line)
    return digests


def _summary_tool_digests(summary: str) -> list[str]:
    digests: list[str] = []
    seen: set[str] = set()
    for line in summary.splitlines():
        line = line.strip()
        if _TOOL_DIGEST_LINE_RE.fullmatch(line) and line not in seen:
            seen.add(line)
            digests.append(line)
    return digests


def summary_engineer_evidence(
        summary: str, *,
        allowed_tools: Sequence[str] = (),
        allowed_paths: Sequence[str] = (),
) -> dict[str, Any]:
    """Project only allowlisted, machine-structured evidence from one summary.

    Free-form summary prose never crosses this boundary. Paths and result
    digests are accepted only from the deterministic evidence lines emitted by
    the compactor and only when the engineer contract already allows them.
    """
    empty = {
        "tool_names": [],
        "authorized_paths": [],
        "tool_result_digests": [],
    }
    if not isinstance(summary, str) or not summary:
        return empty
    tool_allow = {
        item for item in allowed_tools
        if isinstance(item, str) and item
    }
    path_allow = {
        item.replace("\\", "/") for item in allowed_paths
        if isinstance(item, str) and item
    }
    tool_names = [
        name for name in _summary_tool_names(summary)
        if name in tool_allow
    ]
    authorized_paths: list[str] = []
    for path in _summary_tool_paths(summary):
        normalized = path.replace("\\", "/")
        if normalized in path_allow and normalized not in authorized_paths:
            authorized_paths.append(normalized)
    digests: list[dict[str, Any]] = []
    seen_digests: set[tuple[str, str, int]] = set()
    for line in summary.splitlines():
        match = _TOOL_DIGEST_LINE_RE.fullmatch(line.strip())
        if match is None:
            continue
        name, digest, raw_chars = match.groups()
        if name not in tool_allow or len(raw_chars) > 12:
            continue
        chars = int(raw_chars)
        key = (name, digest, chars)
        if key in seen_digests:
            continue
        seen_digests.add(key)
        digests.append({"tool": name, "sha256": digest, "chars": chars})
    return {
        "tool_names": tool_names,
        "authorized_paths": authorized_paths,
        "tool_result_digests": digests,
    }


def _fit_tool_name_lines(
    lines: list[str], summary_chars: int, reminder: str, retained_line: str,
) -> list[str]:
    fitted = list(lines)
    while fitted and _summary_fixed_chars(
            reminder, retained_line, fitted) > summary_chars:
        fitted.pop()
    return fitted


def _fit_tool_evidence_lines(
    name_lines: list[str], path_lines: list[str], summary_chars: int,
    reminder: str, retained_line: str,
) -> tuple[list[str], list[str]]:
    fitted = _fit_tool_name_lines(
        [*name_lines, *path_lines], summary_chars, reminder, retained_line)
    name_count = min(len(name_lines), len(fitted))
    return fitted[:name_count], fitted[name_count:]


def _select_weighted(lines: list[str], budget: int,
                     weights: Mapping[str, int] | None,
                     extract_values: Callable[[str], Sequence[str]] | None = None,
                     reserve: int = 0,
                     ) -> tuple[list[str], int]:
    """Select high-weight lines first, then return them in chronological order.

    ``reserve`` 是已从预算中预占的字符数（例如折叠后要前置的省略标记行），
    避免选中的正文行加上标记行后超出正文预算、把尾部保留值/提醒行挤出摘要。
    """
    if budget <= 0 or not lines:
        return [], len(lines)
    ranked = sorted(
        enumerate(lines),
        key=lambda item: (-line_weight(item[1], weights, extract_values), -item[0]))
    chosen: dict[int, str] = {}
    used = reserve
    for index, line in ranked:
        cost = len(line) + 1
        if used + cost > budget:
            continue
        chosen[index] = line
        used += cost
        if used >= budget - 16:
            break
    return [chosen[index] for index in sorted(chosen)], len(lines) - len(chosen)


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
        chars = len(str(message.get("content") or "")) if isinstance(message, Mapping) else 0
        cost = chars * scale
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
    name 缺失时从同段历史的 assistant tool_calls 按 call_id 回查真实工具名；
    仍查不到才视为 None，旧行为在白名单外保持原样。
    """
    allow = None if tool_allowlist is None else frozenset(tool_allowlist)
    call_names: dict[str, str] = {}
    for message in messages:
        if not isinstance(message, dict):
            continue
        calls = message.get("tool_calls")
        if not isinstance(calls, list):
            continue
        for call in calls:
            if not isinstance(call, dict):
                continue
            function = call.get("function")
            name = function.get("name") if isinstance(function, dict) else None
            call_id = call.get("id")
            if isinstance(call_id, str) and isinstance(name, str) and name:
                call_names[call_id] = name
    found = []
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "tool" and isinstance(message.get("tool_call_id"), str):
            name = message.get("name")
            if not isinstance(name, str) or not name:
                name = call_names.get(message["tool_call_id"])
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


def _validate_micro_args(keep_recent: int, min_saved_tokens: int) -> None:
    if type(keep_recent) is not int or keep_recent < 1:
        raise ValueError("keep_recent must be a positive integer")
    if type(min_saved_tokens) is not int or min_saved_tokens < 0:
        raise ValueError("min_saved_tokens must be a non-negative integer")


def _micro_meta(
    min_saved_tokens: int,
    allow_tuple: tuple[str, ...] | None,
    *,
    net_tokens: int = 0,
    net_chars: int = 0,
    rolled_back: bool = False,
    estimate_source: str = "none",
) -> dict[str, int | bool | str | float | None | tuple[str, ...]]:
    meta: dict[str, int | bool | str | float | None | tuple[str, ...]] = {
        "net_saved_tokens": net_tokens,
        "net_saved_chars": net_chars,
        "threshold_tokens": min_saved_tokens,
        "rolled_back": rolled_back,
        "estimate_source": estimate_source,
    }
    if allow_tuple is not None:
        meta["tool_allowlist"] = allow_tuple
    return meta


def _clear_openai_results(candidate: list[dict], indices: set[int]) -> bool:
    changed = False
    for index in indices:
        old = candidate[index].get("content")
        body = old if isinstance(old, str) else ""
        replacement = _cleared_with_excerpt(body)
        if replacement != body:
            candidate[index] = dict(candidate[index])
            candidate[index]["content"] = replacement
            changed = True
    return changed


def _clear_embedded_results(
    candidate: list[dict], indices: set[int], clear_ids: set[str],
) -> bool:
    changed = False
    for index in indices:
        new_content, touched = _compact_embedded_content(
            candidate[index]["content"], clear_ids)
        if touched:
            candidate[index] = dict(candidate[index])
            candidate[index]["content"] = new_content
            changed = True
    return changed


def _micro_net_savings(
    original: list[dict],
    candidate: list[dict],
    estimate_tokens: Callable[[Sequence[Mapping]], int] | None,
) -> tuple[int, int, str]:
    """返回 (净省 token, 净省字符, 估算来源)；估算器失败退回字符代理。"""
    net_chars = _message_chars(original) - _message_chars(candidate)
    net_tokens = net_chars // 4
    estimate_source = "chars_proxy"
    if callable(estimate_tokens):
        try:
            before_tokens = estimate_tokens(original)
            after_tokens = estimate_tokens(candidate)
            if (type(before_tokens) is int and type(after_tokens) is int
                    and before_tokens >= 0 and after_tokens >= 0):
                net_tokens = before_tokens - after_tokens
                estimate_source = "estimator"
        except Exception:
            estimate_source = "chars_proxy"
    return net_tokens, net_chars, estimate_source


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
    _validate_micro_args(keep_recent, min_saved_tokens)
    allow_tuple = None if tool_allowlist is None else tuple(tool_allowlist)
    candidate = list(messages)
    compactable = _collect_compactable(candidate, tool_allowlist)
    if len(compactable) <= keep_recent:
        return candidate, False, _micro_meta(min_saved_tokens, allow_tuple)
    clear = compactable[:-keep_recent]
    clear_ids = {item[2] for item in clear}
    openai_indices = {item[0] for item in clear if item[1] == "openai"}
    embedded_indices = {item[0] for item in clear if item[1] == "embedded"}
    changed = _clear_openai_results(candidate, openai_indices)
    changed = _clear_embedded_results(candidate, embedded_indices, clear_ids) or changed
    if not changed:
        return list(messages), False, _micro_meta(min_saved_tokens, allow_tuple)
    net_tokens, net_chars, estimate_source = _micro_net_savings(
        list(messages), candidate, estimate_tokens)
    meta = _micro_meta(
        min_saved_tokens, allow_tuple,
        net_tokens=net_tokens, net_chars=net_chars,
        estimate_source=estimate_source)
    if estimate_source == "estimator" and net_tokens < min_saved_tokens:
        # 收益不足以补偿丢失的细节，整批回滚到原始消息。
        return list(messages), False, {**meta, "rolled_back": True}
    return candidate, True, meta


def _resolve_summary_chars(summary_chars: int | None) -> int:
    if summary_chars is None:
        # Compatibility default for callers that have no request window.  The
        # runtime passes a window-sized budget via summary_budget_chars().
        return 4000
    if type(summary_chars) is not int or summary_chars < MIN_SUMMARY_CHARS:
        raise ValueError(
            f"summary_chars must be an integer of at least {MIN_SUMMARY_CHARS}")
    return summary_chars


def _validate_keep_recent_tokens(keep_recent_tokens: int | None) -> None:
    if keep_recent_tokens is not None and (
            type(keep_recent_tokens) is not int or keep_recent_tokens < 1):
        raise ValueError("keep_recent_tokens must be None or a positive integer")


def _nothing_to_fold(messages: Sequence[Mapping], max_messages: int) -> bool:
    return len(messages) <= max_messages or len(messages) < 2


def _initial_request_index(messages: Sequence[Mapping], start: int) -> int | None:
    for index in range(start, len(messages)):
        message = messages[index]
        if not isinstance(message, dict):
            break
        role = message.get("role")
        if role in {"assistant", "tool", "function"}:
            break
        if (role == "user"
                and not str(message.get("content") or "").startswith(SUMMARY_PREFIX)):
            return index
    return None


def _protected_indices(messages: Sequence[Mapping]) -> set[int]:
    """Keep the leading instruction block and original user request verbatim.

    The summary describes later conversation history, so placing it after the
    original request preserves the task's meaning across repeated passes.
    """
    indices: set[int] = set()
    for index, message in enumerate(messages):
        if (not isinstance(message, dict)
                or message.get("role") not in {"system", "developer"}):
            break
        indices.add(index)
    request_index = _initial_request_index(messages, len(indices))
    if request_index is not None:
        indices.add(request_index)
    return indices


def _split_protected(
    messages: Sequence[Mapping], protected_indices: set[int],
) -> tuple[list[dict], list[dict]]:
    protected = [message for index, message in enumerate(messages)
                 if index in protected_indices]
    rest = [message for index, message in enumerate(messages)
            if index not in protected_indices]
    return protected, rest


def _latest_summary(rest: Sequence[Mapping]) -> str:
    for message in rest:
        content = str(message.get("content") or "")
        if content.startswith(SUMMARY_PREFIX):
            return content
    return ""


def _compaction_cutoff(
    rest: list[dict],
    keep_recent: int,
    keep_recent_tokens: int | None,
    estimate_tokens: Callable[[Sequence[Mapping]], int] | None,
    retain_tail_group: bool,
) -> int:
    if keep_recent_tokens is None:
        cutoff = max(0, len(rest) - max(1, keep_recent))
    else:
        cutoff = _tail_token_cutoff(rest, keep_recent_tokens, estimate_tokens)
    return _safe_cutoff(
        rest, cutoff,
        retain_tail_group=retain_tail_group or keep_recent_tokens is not None,
    )


def _dropped_messages(rest: list[dict], cutoff: int) -> list[dict]:
    return [message for message in rest[:cutoff]
            if not str(message.get("content") or "").startswith(SUMMARY_PREFIX)]


def _old_summary_body(old_summary: str, reminder: str) -> str:
    if not old_summary:
        return ""
    body = old_summary[len(SUMMARY_PREFIX):].lstrip()
    reminder_lines = {line.strip() for line in reminder.splitlines()}
    if not reminder:
        reminder_lines.add("")
    return "\n".join(
        line for line in body.splitlines()
        if line.strip() not in reminder_lines
        and line.strip() != _TOOL_PATH_SUCCESS_REMINDER
        and not line.strip().startswith(_TOOL_NAME_EVIDENCE_PREFIX)
        and not line.strip().startswith(_TOOL_PATH_EVIDENCE_PREFIX)
        and not line.strip().startswith(_TOOL_DIGEST_EVIDENCE_PREFIX))


def _retained_line(
    policy: RetainedValuePolicy, old_summary: str, dropped: list[dict],
    max_chars: int,
) -> str:
    if max_chars <= 0:
        return ""
    source = ([{"role": "user", "content": old_summary}]
              if old_summary else []) + dropped
    values = policy.extract(source)[:MAX_RETAINED_VALUES]
    if not values:
        return ""
    render_budgeted = getattr(policy, "render_budgeted", None)
    if callable(render_budgeted):
        line = render_budgeted(values, max_chars)
        return line if isinstance(line, str) and len(line) <= max_chars else ""
    # 兼容只实现旧 render 的领域策略：按整值前缀逐级尝试，绝不留下半截值。
    for count in range(len(values), 0, -1):
        line = policy.render(values[:count])
        if isinstance(line, str) and len(line) <= max_chars:
            return line
    first = policy.render(values[:1])
    if not isinstance(first, str) or not first:
        return ""
    if max_chars <= 1:
        return "…"[:max_chars]
    return first[:max_chars - 1] + "…"


def _summary_fixed_chars(
    reminder: str, retained_line: str,
    tool_name_lines: Sequence[str] = (),
) -> int:
    retained_cost = len(retained_line) + 1 if retained_line else 0
    tool_name_cost = sum(len(line) + 1 for line in tool_name_lines)
    reminder_cost = len(reminder) + 1 if reminder else 0
    return len(SUMMARY_PREFIX) + 1 + retained_cost + tool_name_cost + reminder_cost


def _old_body_selection(
    old_body: str,
    budget: int,
    weights: Mapping[str, int] | None,
    extract_values: Callable[[str], Sequence[str]] | None,
) -> str:
    old_lines = [line for line in old_body.splitlines() if line.strip()]
    marker = SUMMARY_HEAD_TRUNCATED
    selected, elided = _select_weighted(
        old_lines, max(0, budget // 3), weights, extract_values,
        reserve=len(marker) + 1)
    if elided and len(marker) + 1 <= budget // 3:
        selected.insert(0, marker)
    elif len(marker) + 1 > budget // 3:
        selected = []
    return "\n".join(selected)


def _dropped_lines(
    dropped: list[dict],
    budget: int,
    weights: Mapping[str, int] | None,
    extract_values: Callable[[str], Sequence[str]] | None,
) -> list[str]:
    new_lines = [
        line for message in dropped
        if not _is_successful_tool_result(message)
        for line in (_one_line(message),)
        if line
    ]

    def marker_for(count: int) -> str:
        return f"- [... {count} earlier message line(s) elided by weight]"

    # 标记文案里的裁剪条数位数未知，按最坏条数预留一行预算，避免标记超占正文空间。
    reserve = len(marker_for(len(new_lines))) + 1
    selected, elided = _select_weighted(
        new_lines, budget, weights, extract_values, reserve=reserve)
    if elided and len(marker_for(elided)) + 1 <= budget:
        selected.insert(0, marker_for(elided))
    elif len(marker_for(elided)) + 1 > budget:
        selected = []
    return selected


def _build_compacted_summary(
    old_summary: str,
    dropped: list[dict],
    summary_chars: int,
    weights: Mapping[str, int] | None,
    policy: RetainedValuePolicy,
    extract_values: Callable[[str], Sequence[str]] | None,
) -> str:
    # A previous summary is copied verbatim and can otherwise consume the whole
    # budget, pushing newly folded lines out of the summary.  Cap it and keep
    # the most recent folded lines, which describe the current working state.
    policy_reminder = policy.reminder()
    old_tool_reminder = any(
        line.strip() == _TOOL_SUCCESS_REMINDER
        for line in old_summary.splitlines())
    tool_names = _summary_tool_names(old_summary)
    for name in _successful_tool_names(dropped):
        if name not in tool_names:
            tool_names.append(name)
    tool_paths = _summary_tool_paths(old_summary)
    new_tool_paths = [
        path for path in _successful_tool_paths(dropped)
        if path not in tool_paths]
    for path in new_tool_paths:
        if path not in tool_paths:
            tool_paths.append(path)
    tool_digests = _summary_tool_digests(old_summary)
    for digest in _successful_tool_digests(dropped):
        if digest not in tool_digests:
            tool_digests.append(digest)
    has_successful_tool = _has_successful_tool_result(dropped)
    tool_reminder = (
        _TOOL_PATH_SUCCESS_REMINDER
        if new_tool_paths else _TOOL_SUCCESS_REMINDER
        if has_successful_tool or old_tool_reminder or tool_paths else "")
    tool_name_lines = _tool_name_lines(tool_names)
    tool_path_lines = [*_tool_path_lines(tool_paths), *tool_digests]
    all_reminders = "\n".join(
        part for part in (policy_reminder, tool_reminder) if part)
    old_body = _old_summary_body(old_summary, all_reminders)
    tool_reserve = len(tool_reminder) + 1 if tool_reminder else 0
    tool_name_reserve = sum(len(line) + 1 for line in tool_name_lines)
    tool_path_reserve = sum(len(line) + 1 for line in tool_path_lines)
    retained_budget = max(
        0, summary_chars - len(SUMMARY_PREFIX) - 1
        - tool_reserve - tool_name_reserve - tool_path_reserve)
    retained_line = _retained_line(policy, old_summary, dropped, retained_budget)

    # 尾部是不可裁剪的硬部分：保留值行优先占位；reminder 只是提示文本，预算
    # 放不下时整行丢弃，绝不在行内切断。正文（旧摘要正文 + 新折叠行）只吃
    # 扣除尾部后的剩余预算，避免把关键值或提醒行挤出摘要。
    reminder = all_reminders
    tool_name_lines, tool_path_lines = _fit_tool_evidence_lines(
        tool_name_lines, tool_path_lines, summary_chars, reminder, retained_line)
    reminder_kept = bool(reminder) and (
        _summary_fixed_chars(
            reminder, retained_line, [*tool_name_lines, *tool_path_lines])
        <= summary_chars)
    if tool_reminder and not reminder_kept:
        reminder = tool_reminder
        tool_name_lines, tool_path_lines = _fit_tool_evidence_lines(
            tool_name_lines, tool_path_lines, summary_chars, reminder, retained_line)
        reminder_kept = (
            _summary_fixed_chars(
                reminder, retained_line, [*tool_name_lines, *tool_path_lines])
            <= summary_chars)
    if not reminder_kept:
        reminder = ""
        tool_name_lines, tool_path_lines = _fit_tool_evidence_lines(
            tool_name_lines, tool_path_lines, summary_chars, reminder, retained_line)
    tail_parts: list[str] = []
    if retained_line:
        tail_parts.append(retained_line)
    tail_parts.extend(tool_name_lines)
    tail_parts.extend(tool_path_lines)
    if reminder_kept:
        tail_parts.append(reminder)
    fixed = _summary_fixed_chars(
        reminder if reminder_kept else "", retained_line,
        [*tool_name_lines, *tool_path_lines])
    budget = max(0, summary_chars - fixed)

    lines: list[str] = []
    if old_body:
        old_body_text = _old_body_selection(old_body, budget, weights, extract_values)
        if old_body_text:
            lines.append(old_body_text)
            budget -= len(old_body_text) + 1
    lines.extend(_dropped_lines(dropped, max(0, budget), weights, extract_values))

    parts = [part for part in lines if part]
    parts.extend(part for part in tail_parts if part)
    summary = SUMMARY_PREFIX + "\n" + "\n".join(parts)
    # 正文已按预算选择、尾部整行保留；切片只是超界兜底，不切保留值与 reminder。
    return summary[:summary_chars]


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
    summary_chars = _resolve_summary_chars(summary_chars)
    _validate_keep_recent_tokens(keep_recent_tokens)
    if _nothing_to_fold(messages, max_messages):
        return messages, ""

    protected_indices = _protected_indices(messages)
    protected, rest = _split_protected(messages, protected_indices)
    old_summary = _latest_summary(rest)
    cutoff = _compaction_cutoff(
        rest, keep_recent, keep_recent_tokens, estimate_tokens, retain_tail_group)
    if cutoff == 0 and old_summary:
        return messages, ""
    dropped = _dropped_messages(rest, cutoff)
    if not dropped and not old_summary:
        return messages, ""

    summary = _build_compacted_summary(
        old_summary, dropped, summary_chars, weights, policy, extract_values)
    compacted = list(protected)
    compacted.append({"role": "user", "content": summary})
    compacted.extend(rest[cutoff:])
    return compacted, summary


def _check_cancelled(should_cancel: Callable[[], bool] | None) -> None:
    if should_cancel is not None and should_cancel():
        raise CompactionError("run cancelled during context compaction")


def _request_fits(
    fits_request: Callable[[Sequence[Mapping], int], bool],
    candidate: Sequence[Mapping],
    minimum_output_tokens: int,
) -> bool:
    try:
        return fits_request(candidate, minimum_output_tokens)
    except CompactionError:
        raise
    except Exception as exc:
        raise CompactionError(
            f"input token estimation failed: {type(exc).__name__}: {exc}",
            cause=exc) from exc


def _fold_until_fits(
    candidate: list[dict],
    *,
    fits_request: Callable[[Sequence[Mapping], int], bool],
    minimum_output_tokens: int,
    summary_chars: int | None,
    weights: Mapping[str, int] | None,
    retained: RetainedValuePolicy | None,
    extract_values: Callable[[str], Sequence[str]] | None,
    should_cancel: Callable[[], bool] | None,
) -> tuple[list[dict], str]:
    summary = ""
    for keep_recent in (12, 8, 4, 2, 1):
        _check_cancelled(should_cancel)
        compacted, summary_text = compact_messages(
            candidate, max_messages=0, keep_recent=keep_recent,
            summary_chars=summary_chars, weights=weights, retained=retained,
            extract_values=extract_values, retain_tail_group=keep_recent > 1,
        )
        if compacted != candidate:
            candidate = compacted
            if summary_text:
                summary = summary_text
        if _request_fits(fits_request, candidate, minimum_output_tokens):
            break
    return candidate, summary


def _fit_provenance(folded: list[int], summary: str) -> dict[str, int | str] | None:
    if not folded or not summary:
        return None
    return {
        "folded_ordinal_start": min(folded),
        "folded_ordinal_end": max(folded),
        "summary_sha256": hashlib.sha256(summary.encode("utf-8")).hexdigest(),
    }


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
    candidate = list(messages)
    # Keep the original objects alive while folding.  Otherwise a dropped
    # message object can be freed and its id reused by a new summary dict,
    # which would make the folded-ordinal comparison skip a real ordinal.
    original_messages = candidate
    if _request_fits(fits_request, candidate, minimum_output_tokens):
        return candidate, False, None

    candidate, summary = _fold_until_fits(
        candidate,
        fits_request=fits_request,
        minimum_output_tokens=minimum_output_tokens,
        summary_chars=summary_chars,
        weights=weights,
        retained=retained,
        extract_values=extract_values,
        should_cancel=should_cancel,
    )
    surviving_ids = {id(item) for item in candidate}
    folded = [index for index, message in enumerate(original_messages)
              if id(message) not in surviving_ids]
    return candidate, candidate != list(messages), _fit_provenance(folded, summary)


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
CONTEXT_WINDOW_WARNING_RATIO = _window_ratio("OI_CONTEXT_WINDOW_WARNING_RATIO", "0.85")
CONTEXT_WINDOW_BLOCKING_RATIO = _window_ratio("OI_CONTEXT_WINDOW_BLOCKING_RATIO", "0.95")
_DANGER_RATIO_RAW = os.environ.get("OI_CONTEXT_WINDOW_DANGER_RATIO")
CONTEXT_WINDOW_DANGER_RATIO = (
    _window_ratio("OI_CONTEXT_WINDOW_DANGER_RATIO", "0")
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


def _validate_auto_compact_args(
    estimate_input_tokens: Callable[[Sequence[Mapping]], int],
    context_window_tokens: int,
    compact_ratio: float,
) -> None:
    if not callable(estimate_input_tokens):
        raise TypeError("estimate_input_tokens must be callable")
    if type(context_window_tokens) is not int or context_window_tokens < 1:
        raise ValueError("context_window_tokens must be a positive integer")
    if type(compact_ratio) not in {int, float} or not 0 < compact_ratio <= 1:
        raise ValueError("compact_ratio must be within (0, 1]")


def _validate_keep_counts(keep_recent: int, keep_recent_tokens: int | None) -> None:
    if type(keep_recent) is not int or keep_recent < 1:
        raise ValueError("keep_recent must be a positive integer")
    if keep_recent_tokens is not None and (
            type(keep_recent_tokens) is not int or keep_recent_tokens < 1):
        raise ValueError("keep_recent_tokens must be None or a positive integer")


def _trigger_tokens(
    provider_input_tokens: int | None,
    estimate_input_tokens: Callable[[Sequence[Mapping]], int],
    candidate: Sequence[Mapping],
) -> tuple[int, str]:
    # C1：provider 真实用量优先；缺失/非法时退回本地估算并标注来源。
    if type(provider_input_tokens) is int and provider_input_tokens >= 0:
        return provider_input_tokens, "provider"
    try:
        trigger_tokens = estimate_input_tokens(candidate)
    except Exception as exc:
        raise CompactionError(
            f"input token estimation failed: {type(exc).__name__}: {exc}",
            cause=exc) from exc
    if type(trigger_tokens) is not int or trigger_tokens < 0:
        raise CompactionError("token estimator must return a non-negative integer")
    return trigger_tokens, "estimate"


def _keep_recent_chain(
    keep_recent: int, keep_recent_tokens: int | None,
) -> list[int]:
    # C2：首趟用调用方给的 keep_recent，后续趟按梯度收紧；总趟数受上限约束。
    # token 模式：keep 链退化为单元素 [keep_recent_tokens]，不再走条数梯度；
    # MAX_AUTO_COMPACT_PASSES 仍是硬上限。
    if keep_recent_tokens is not None:
        return [keep_recent_tokens]
    chain = [keep_recent] + [
        recent for recent in _PASS_KEEP_RECENT if recent < keep_recent]
    return chain[:MAX_AUTO_COMPACT_PASSES]


def _auto_compact_pass(
    candidate: list[dict],
    pass_keep_recent: int,
    *,
    keep_recent: int,
    keep_recent_tokens: int | None,
    estimate_input_tokens: Callable[[Sequence[Mapping]], int],
    summary_chars: int | None,
    weights: Mapping[str, int] | None,
    retained: RetainedValuePolicy | None,
    extract_values: Callable[[str], Sequence[str]] | None,
) -> tuple[list[dict], str]:
    try:
        if keep_recent_tokens is None:
            return compact_messages(
                candidate, max_messages=0, keep_recent=pass_keep_recent,
                summary_chars=summary_chars, weights=weights, retained=retained,
                extract_values=extract_values)
        return compact_messages(
            candidate, max_messages=0, keep_recent=keep_recent,
            keep_recent_tokens=pass_keep_recent,
            estimate_tokens=estimate_input_tokens,
            summary_chars=summary_chars, weights=weights, retained=retained,
            extract_values=extract_values)
    except Exception as exc:
        raise CompactionError(
            f"history compaction failed: {type(exc).__name__}: {exc}",
            cause=exc) from exc


def _post_fold_tokens(
    candidate: Sequence[Mapping],
    estimate_input_tokens: Callable[[Sequence[Mapping]], int],
) -> int:
    # 折叠后历史已变，provider 旧计数不再对应；复评尺子只能用本地估算。
    try:
        current = estimate_input_tokens(candidate)
    except Exception as exc:
        raise CompactionError(
            f"input token estimation failed: {type(exc).__name__}: {exc}",
            cause=exc) from exc
    if type(current) is not int or current < 0:
        raise CompactionError("token estimator must return a non-negative integer")
    return current


def _fold_until_under_threshold(
    candidate: list[dict],
    *,
    keep_recent: int,
    keep_recent_tokens: int | None,
    estimate_input_tokens: Callable[[Sequence[Mapping]], int],
    summary_chars: int | None,
    weights: Mapping[str, int] | None,
    retained: RetainedValuePolicy | None,
    extract_values: Callable[[str], Sequence[str]] | None,
    should_cancel: Callable[[], bool] | None,
    threshold: int,
) -> tuple[list[dict], str, int, bool]:
    summary = ""
    fold_passes = 0
    hit_pass_limit = False
    for pass_keep_recent in _keep_recent_chain(keep_recent, keep_recent_tokens):
        _check_cancelled(should_cancel)
        compacted, summary_text = _auto_compact_pass(
            candidate, pass_keep_recent,
            keep_recent=keep_recent,
            keep_recent_tokens=keep_recent_tokens,
            estimate_input_tokens=estimate_input_tokens,
            summary_chars=summary_chars,
            weights=weights,
            retained=retained,
            extract_values=extract_values,
        )
        if compacted == candidate or not summary_text:
            # The deterministic pass cannot fold anything further; leave the
            # overflow path to handle it instead of emitting a hollow event.
            break
        candidate = compacted
        summary = summary_text
        fold_passes += 1
        current = _post_fold_tokens(candidate, estimate_input_tokens)
        if current < threshold:
            break
        if fold_passes >= MAX_AUTO_COMPACT_PASSES:
            hit_pass_limit = True
            break
    return candidate, summary, fold_passes, hit_pass_limit


def _summary_index(candidate: Sequence[Mapping]) -> int:
    return next(
        (index for index, item in enumerate(candidate)
         if isinstance(item, dict)
         and str(item.get("content") or "").startswith(SUMMARY_PREFIX)),
        -1)


def _auto_compact_provenance(
    candidate: Sequence[Mapping],
    original_candidate: Sequence[Mapping],
    summary: str,
    *,
    compact_ratio: float,
    token_source: str,
    trigger_tokens: int,
    threshold: int,
    target_threshold: int,
    fold_passes: int,
    hit_pass_limit: bool,
    keep_recent_tokens: int | None,
) -> dict[str, int | str | float | bool | None]:
    surviving_ids = {id(item) for item in candidate}
    folded = [index for index, original in enumerate(original_candidate)
              if id(original) not in surviving_ids]
    summary_index = _summary_index(candidate)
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
    return provenance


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
    _validate_auto_compact_args(
        estimate_input_tokens, context_window_tokens, compact_ratio)
    _validate_keep_counts(keep_recent, keep_recent_tokens)

    _check_cancelled(should_cancel)
    candidate = list(messages)
    original_candidate = candidate
    trigger_tokens, token_source = _trigger_tokens(
        provider_input_tokens, estimate_input_tokens, candidate)

    threshold = int(context_window_tokens * compact_ratio)
    target_threshold = int(context_window_tokens * compact_ratio * TARGET_RATIO_FACTOR)
    if trigger_tokens < threshold:
        return candidate, False, None

    candidate, summary, fold_passes, hit_pass_limit = _fold_until_under_threshold(
        candidate,
        keep_recent=keep_recent,
        keep_recent_tokens=keep_recent_tokens,
        estimate_input_tokens=estimate_input_tokens,
        summary_chars=summary_chars,
        weights=weights,
        retained=retained,
        extract_values=extract_values,
        should_cancel=should_cancel,
        threshold=threshold,
    )
    if fold_passes == 0:
        return candidate, False, None

    provenance = _auto_compact_provenance(
        candidate, original_candidate, summary,
        compact_ratio=compact_ratio,
        token_source=token_source,
        trigger_tokens=trigger_tokens,
        threshold=threshold,
        target_threshold=target_threshold,
        fold_passes=fold_passes,
        hit_pass_limit=hit_pass_limit,
        keep_recent_tokens=keep_recent_tokens,
    )
    return candidate, True, provenance
