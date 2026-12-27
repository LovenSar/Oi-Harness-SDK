"""Read-only Git metadata for a Web session workspace."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any


_HEAD_RE = re.compile(r"^[0-9a-fA-F]{40,64}$")


class _InspectionFailure(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _directory_result() -> dict[str, Any]:
    return {
        "available": False,
        "mode": "directory",
        "branch": "",
        "head": "",
        "dirty": False,
    }


def _unavailable_result(reason: str) -> dict[str, Any]:
    return {
        "available": False,
        "mode": "unavailable",
        "branch": "",
        "head": "",
        "dirty": False,
        "reason": reason,
    }


def _run_git(arguments: list[str], workspace: Path,
             timeout_seconds: float) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", *arguments],
            cwd=str(workspace),
            capture_output=True,
            check=False,
            shell=False,
            text=True,
            timeout=timeout_seconds,
        )
    except FileNotFoundError as exc:
        raise _InspectionFailure("git_not_found") from exc
    except subprocess.TimeoutExpired as exc:
        raise _InspectionFailure("git_timeout") from exc
    except OSError as exc:
        raise _InspectionFailure("git_unavailable") from exc


def _is_not_repository(stderr: Any) -> bool:
    message = str(stderr or "").casefold()
    return "not a git repository" in message or "not a repository" in message


def inspect_worktree(workspace: Path, timeout_seconds: float = 2.0) -> dict[str, Any]:
    """Inspect Git metadata without changing the workspace.

    A directory outside Git is a normal result.  Failures while invoking Git
    or reading repository metadata are reported as ``mode=unavailable`` with
    a short fixed reason and no command output.
    """
    try:
        workspace_path = Path(workspace)
        if not workspace_path.is_dir():
            return _unavailable_result("workspace_unavailable")
        timeout = float(timeout_seconds)
        if timeout <= 0:
            return _unavailable_result("invalid_timeout")

        probe = _run_git(
            ["rev-parse", "--is-inside-work-tree"],
            workspace_path,
            timeout,
        )
        if probe.returncode != 0:
            if _is_not_repository(probe.stderr):
                return _directory_result()
            return _unavailable_result("git_probe_failed")
        if probe.stdout.strip().casefold() != "true":
            return _directory_result()

        root = _run_git(
            ["rev-parse", "--show-toplevel"], workspace_path, timeout)
        if root.returncode != 0 or not root.stdout.strip():
            return _unavailable_result("git_root_failed")

        branch_result = _run_git(
            ["rev-parse", "--abbrev-ref", "HEAD"], workspace_path, timeout)
        if branch_result.returncode != 0:
            return _unavailable_result("git_branch_failed")
        branch = branch_result.stdout.strip()
        if not branch:
            return _unavailable_result("git_branch_missing")
        if branch == "HEAD":
            branch = "HEAD (detached)"

        head_result = _run_git(["rev-parse", "HEAD"], workspace_path, timeout)
        if head_result.returncode != 0:
            return _unavailable_result("git_head_failed")
        head = head_result.stdout.strip()
        if not _HEAD_RE.fullmatch(head):
            return _unavailable_result("git_head_invalid")

        status = _run_git(
            ["status", "--porcelain", "--untracked-files=no"],
            workspace_path,
            timeout,
        )
        if status.returncode != 0:
            return _unavailable_result("git_status_failed")
        return {
            "available": True,
            "mode": "git",
            "branch": branch,
            "head": head,
            "dirty": bool(status.stdout.strip()),
        }
    except _InspectionFailure as exc:
        return _unavailable_result(exc.reason)
    except Exception:
        return _unavailable_result("inspection_failed")


__all__ = ["inspect_worktree"]
