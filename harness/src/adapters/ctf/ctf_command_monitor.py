"""CTF Worker 工具命令级停滞状态机。

本模块不依赖时钟、文件系统、mailbox 或环境变量。
调用方逐条提供工具结果，并传入从运行状态观察到的实际语义进展。
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import OrderedDict
from typing import Any


_CACHE_LIMIT = 512
_MAX_MATERIAL_CHARS = 16_384
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)(\b(?:authorization|proxy-authorization|cookie|set-cookie)\s*:\s*)"
    r"(?:bearer\s+)?(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
    r"|(\b(?:token|secret|password|passwd|api[_-]?key|access[_-]?key)\b"
    r"\s*[:=]\s*)(?:bearer\s+)?(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)")
_SECRET_OPTION_RE = re.compile(
    r"(?i)(--(?:password|passwd|token|secret|api[-_]key)\s+)"
    r"(?:\"[^\"]*\"|'[^']*'|\S+)")
_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{16,}|"
    r"github_pat_[A-Za-z0-9_]{16,}|xox[baprs]-[A-Za-z0-9-]{12,})\b")
_FLAG_RE = re.compile(
    r"\b(?:flag|ctf|ctflearn)\{[^}\r\n]{4,256}\}", re.IGNORECASE)
_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-"
    r"[89ab][0-9a-f]{3}-[0-9a-f]{12}\b", re.IGNORECASE)
_TIMESTAMP_RE = re.compile(
    r"\b20\d{2}-\d{2}-\d{2}[t ]\d{2}:\d{2}:\d{2}"
    r"(?:\.\d+)?(?:z|[+-]\d{2}:?\d{2})?\b", re.IGNORECASE)
_TRANSIENT_FAILURE_RE = re.compile(
    r"connection refused|connection reset|connection timed out|timed out|"
    r"\btimeout\b|temporary failure in name resolution|could not resolve host|"
    r"name or service not known|network is unreachable|\b(?:429|502|503|504)\b|"
    r"rate limit|tls handshake timeout", re.IGNORECASE)
_TOOL_FAILURE_RE = re.compile(
    r"^\s*(?:error|failed|rejected|cancelled)\s*:"
    r"|^\s*\[(?:timeout|cancelled)\b", re.IGNORECASE)
_CONTROL_TOOLS = frozenset({
    "send_message", "read", "write", "read_file", "read_files",
    "write_file", "write_files", "fleet_status",
})
_EXPLORATION_TOOLS = frozenset({"bash", "bash_batch", "browser"})


def _safe_material(value: Any) -> str:
    try:
        text = json.dumps(value, ensure_ascii=True, sort_keys=True,
                          separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        text = str(value)

    def redact(match: re.Match[str]) -> str:
        prefix = match.group(1) or match.group(2) or ""
        return prefix + "<redacted>"

    text = _SECRET_ASSIGNMENT_RE.sub(redact, text)
    text = _SECRET_OPTION_RE.sub(r"\1<redacted>", text)
    text = _TOKEN_RE.sub("<redacted-token>", text)
    text = _FLAG_RE.sub("<redacted-flag>", text)
    if len(text) > _MAX_MATERIAL_CHARS:
        half = _MAX_MATERIAL_CHARS // 2
        text = text[:half] + "<truncated>" + text[-half:]
    text = _UUID_RE.sub("<uuid>", text)
    text = _TIMESTAMP_RE.sub("<timestamp>", text)
    return " ".join(text.lower().split())


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _semantic_output_digest(output: str) -> str:
    """用仅保存在进程内的摘要区分新的 flag 证据，不保留其原文。"""
    def fingerprint_flag(match: re.Match[str]) -> str:
        return "<flag:" + _digest(match.group(0).lower()) + ">"

    material = _FLAG_RE.sub(fingerprint_flag, output)
    return _digest(_safe_material(material))


def _bounded_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(0, min(number, 2_147_483_647))


class CTFCommandMonitor:
    """跟踪命令证据，并返回可序列化的 continue/review/handoff 状态。"""

    def __init__(self) -> None:
        self._commands: OrderedDict[str, int] = OrderedDict()
        self._outputs: OrderedDict[str, int] = OrderedDict()
        self._pairs: OrderedDict[tuple[str, str], int] = OrderedDict()
        self._signal_outputs: OrderedDict[str, int] = OrderedDict()
        self._stall_score = 0.0
        self._consecutive_no_progress = 0
        self._reviewed = False
        self._handoff_threshold: float | None = None
        self._progress_budget_floor = 0.0

    @staticmethod
    def _classify(tool: str, output: str) -> tuple[str, bool, bool, str]:
        name = str(tool or "").strip().lower()
        clean_output = output.strip()
        if name == "submit_flag":
            confirmed = clean_output.startswith("✅ CORRECT")
            return ("submit_confirmed" if confirmed else "submit",
                    False, confirmed,
                    "submission_success" if confirmed else "none")
        if name == "record_answer":
            recorded = clean_output.startswith((
                "Recorded answer for ", "Recorded candidate for ",
                "✅ CORRECT (local verifier)"))
            return ("answer_recorded" if recorded else "record_answer",
                    False, recorded,
                    "recorded_answer" if recorded else "none")
        if name in _CONTROL_TOOLS:
            return "control", False, False, "none"
        if name in _EXPLORATION_TOOLS:
            return f"exploration_{name}", True, False, "none"
        return "other", False, False, "none"

    @staticmethod
    def _base_threshold(command_class: str) -> float:
        return {
            "exploration_bash": 4.0,
            "exploration_browser": 4.5,
            "exploration_bash_batch": 5.0,
        }.get(command_class, 4.0)

    @staticmethod
    def _budget_after_progress(progress_kind: str,
                               command_class: str) -> float:
        budget = {
            "submission_success": 9.0,
            "recorded_answer": 8.0,
            "answer": 8.0,
            "claim": 7.0,
            "blackboard_findings": 6.5,
            "blackboard_credentials": 6.5,
            "blackboard_hints": 6.5,
            "signal": 6.0,
            "semantic": 6.0,
        }.get(progress_kind, 6.0)
        if command_class == "exploration_bash_batch":
            budget += 1.0
        return budget

    @staticmethod
    def _increment(cache: OrderedDict, key: Any) -> int:
        count = int(cache.get(key, 0)) + 1
        cache[key] = count
        cache.move_to_end(key)
        while len(cache) > _CACHE_LIMIT:
            cache.popitem(last=False)
        return count

    def observe(self, *, sequence: int, tool_name: str,
                arguments: Any, status: Any, output_text: Any,
                semantic_progress: bool = False,
                progress_kind: str = "none") -> dict[str, Any]:
        """观察一条已完成命令，不查询经过时间。"""
        sequence_number = _bounded_int(sequence)
        tool = str(tool_name or "").strip().lower()[:32]
        status_text = str(getattr(status, "value", status) or "").lower()[:32]
        output = str(output_text or "")
        safe_command = _safe_material(arguments)
        safe_output = _safe_material(output)
        command_digest = _digest(tool + "\0" + safe_command)
        output_digest = _digest(safe_output)
        semantic_output_digest = _semantic_output_digest(output)
        command_class, exploratory, confirmed, confirmed_kind = self._classify(
            tool, output)
        transient_failure = bool(_TRANSIENT_FAILURE_RE.search(safe_output))
        reported_failure = (
            status_text in {"failed", "rejected", "cancelled", "error", "timeout"}
            or bool(_TOOL_FAILURE_RE.search(output)))
        if confirmed:
            semantic_progress = True
            progress_kind = confirmed_kind

        kind = str(progress_kind or "none").strip().lower()[:48]
        if semantic_progress and kind == "signal":
            if semantic_output_digest in self._signal_outputs:
                semantic_progress = False
            else:
                self._increment(self._signal_outputs, semantic_output_digest)
        elif semantic_progress and kind == "none":
            kind = "semantic"
        if transient_failure:
            semantic_progress = False
            kind = "none"
        elif kind == "signal" and reported_failure:
            semantic_progress = False
            kind = "none"

        command_seen = self._commands.get(command_digest, 0)
        output_seen = self._outputs.get(output_digest, 0)
        pair_key = (command_digest, output_digest)
        pair_seen = self._pairs.get(pair_key, 0)
        if exploratory:
            command_occurrence = self._increment(self._commands, command_digest)
            output_occurrence = self._increment(self._outputs, output_digest)
            pair_occurrence = self._increment(self._pairs, pair_key)
            repeat_count = max(command_occurrence, output_occurrence,
                               pair_occurrence)
        else:
            repeat_count = 0

        weight = 0.0
        reason = "control_command_excluded"
        if confirmed:
            reason = "confirmed_command_reset"
        elif semantic_progress:
            reason = "semantic_progress_reset"
        elif exploratory:
            self._consecutive_no_progress += 1
            if pair_seen:
                weight = 3.0 + min(1.0, 0.25 * pair_seen)
                reason = "repeated_command_and_output"
            elif command_seen:
                weight = 2.0 + min(0.5, 0.25 * command_seen)
                reason = "repeated_command"
            elif output_seen:
                weight = 1.5
                reason = "repeated_output"
            elif transient_failure:
                weight = 0.35
                reason = "transient_failure"
            elif status_text in {"failed", "rejected", "cancelled",
                                 "error", "timeout"}:
                weight = 0.8
                reason = "command_failed"
            elif command_class == "exploration_bash_batch":
                weight = 1.5
                reason = "batch_without_semantic_delta"
            else:
                weight = 1.0
                reason = "no_semantic_delta"
            self._stall_score += weight

        if semantic_progress:
            self._stall_score = 0.0
            self._consecutive_no_progress = 0
            self._reviewed = False
            self._handoff_threshold = None
            self._progress_budget_floor = self._budget_after_progress(
                kind, command_class)

        base_threshold = max(
            self._base_threshold(command_class), self._progress_budget_floor)
        threshold = (self._handoff_threshold
                     if self._reviewed and self._handoff_threshold is not None
                     else base_threshold)
        action = "continue"
        if exploratory and not semantic_progress:
            if not self._reviewed and self._stall_score >= base_threshold:
                action = "review"
                reason = ("repeated_command_no_progress"
                          if pair_seen else "accumulated_no_progress")
                self._reviewed = True
                self._handoff_threshold = (
                    self._stall_score + max(1.5, base_threshold * 0.5))
                threshold = self._handoff_threshold
            elif (self._reviewed and self._handoff_threshold is not None
                  and self._stall_score >= self._handoff_threshold):
                action = "handoff"
                reason = ("repeated_command_after_review"
                          if pair_seen else "review_budget_exhausted")
                threshold = self._handoff_threshold

        default_weight = (1.5 if command_class == "exploration_bash_batch"
                          else 1.0)
        expected_weight = weight if weight > 0 else default_weight
        next_check_in = max(
            0, int((max(0.0, threshold - self._stall_score)
                    + expected_weight - 1e-9) // expected_weight))
        return {
            "command_sequence": sequence_number,
            "tool": tool,
            "action": action,
            "reason": reason[:80],
            "command_class": command_class,
            "weight": round(weight, 3),
            "stall_score": round(self._stall_score, 3),
            "threshold": round(float(threshold), 3),
            "consecutive_no_progress": self._consecutive_no_progress,
            "repeat_count": repeat_count,
            "next_check_in": next_check_in,
            "command_digest": command_digest,
            "output_digest": output_digest,
            "progress_kind": kind if semantic_progress else "none",
        }

__all__ = ["CTFCommandMonitor"]
