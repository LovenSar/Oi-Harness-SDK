"""Shell 结果的状态标记契约。

shell 工具把退出码和终止原因写在输出末尾的方括号标记里，例如 ``[exit 1]``、
``[CANCELLED]``、``[TIMEOUT 60s]``、``[OUTPUT LIMIT]``。输出可能被裁剪，
所以这些标记必须先读出再裁剪，否则一条失败的检查会被当成退出码 0。
"""
from __future__ import annotations

import re

EXIT_MARKER = re.compile(r"\[exit (-?\d+)\]\s*$")
TRAILING_STATUS = re.compile(
    r"\[(?:exit -?\d+|CANCELLED|TIMEOUT \d+s|OUTPUT LIMIT)\]\s*$")
ABNORMAL_STATUS = re.compile(
    r"\[(?:CANCELLED|TIMEOUT \d+s|OUTPUT LIMIT)\]\s*$")


def parse_exit_code(text: str) -> int | None:
    """Read the exit code a shell tool appended to its output."""
    match = EXIT_MARKER.search(str(text or ""))
    return int(match.group(1)) if match is not None else None


def split_status_marker(text: str) -> tuple[str, str]:
    """Split trailing output into the body and its status marker.

    The marker is empty when the output does not end with one. Negative exit
    codes follow the POSIX convention for a process killed by a signal.
    """
    body = str(text or "")
    match = TRAILING_STATUS.search(body)
    if match is None:
        return body, ""
    return body[:match.start()].rstrip(), match.group(0).strip()


def is_abnormal_termination(text: str) -> bool:
    """True when a shell run was killed instead of exiting on its own."""
    return ABNORMAL_STATUS.search(str(text or "")) is not None


def shell_exit_code(text: str) -> int | None:
    """Return the exit code of a shell run, or None when it is unknown.

    A clean run reports 0. A run that was cancelled, timed out or stopped by
    the output limit never produced an exit code, so its outcome is unknown
    and must not be counted as a successful check.
    """
    code = parse_exit_code(text)
    if code is not None:
        return code
    if is_abnormal_termination(text):
        return None
    return 0
