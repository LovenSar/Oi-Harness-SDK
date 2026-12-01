"""Case card redaction and archival helpers for the CTF router."""
from __future__ import annotations

import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Mapping, Sequence

_CASE_FLAG_RE = re.compile(r"\b[A-Za-z0-9_]{2,32}\{[^}\n]{4,256}\}")
_ARCHIVE_REPORTS_RE = re.compile(r"router auto-archive \((\d+) reports\)")


def redact_case_text(value: str) -> str:
    """Case cards record method, never a live flag value."""
    return _CASE_FLAG_RE.sub("[REDACTED]", str(value or ""))


def safe_challenge_dir_name(value: str) -> str:
    """Map a platform challenge code onto one safe directory name."""
    text = "".join(
        character if character.isalnum() or character in "-_." else "_"
        for character in str(value or "challenge")
    )
    return text.strip("._") or "challenge"


def render_case_card(
    challenge: Any,
    facts: Sequence[Any],
    reports: Sequence[Any],
    *,
    archived_at: str | None = None,
) -> str:
    """Render a redacted markdown case card for a solved challenge."""
    lines = [
        f"# {challenge.code}",
        "",
        f"- difficulty: {challenge.difficulty}",
        f"- points: {challenge.points}",
        f"- flags: {challenge.correct_flags}/{challenge.flag_count}",
        f"- source: router auto-archive ({len(reports)} reports)",
        "",
        "## Description",
        redact_case_text(challenge.description or "(none)")[:1600],
        "",
        "## Confirmed facts",
    ]
    for fact in facts[:40]:
        statement = redact_case_text(str(getattr(fact, "statement", "")))
        lines.append(f"- [{getattr(fact, 'kind', 'fact')}] {statement[:500]}")
    if not facts:
        lines.append("- (none recorded)")
    lines += ["", "## Reports"]
    for report in reports[-6:]:
        lines.append(
            f"- {report.status}: "
            f"{redact_case_text(str(report.output_summary or ''))[:500]}"
        )
        if getattr(report, "next_hypothesis", ""):
            lines.append(
                "  next: " + redact_case_text(str(report.next_hypothesis))[:300]
            )
    if not reports:
        lines.append("- (none recorded)")
    stamp = archived_at if archived_at is not None else time.strftime("%Y-%m-%dT%H:%M:%S")
    lines += ["", f"_archived_at: {stamp}_", ""]
    return "\n".join(lines)


def resolve_kb_root(
    configured: str | None = None,
    *,
    repo_root: Path,
    skip_relative_in_pytest: bool = True,
) -> Path | None:
    """Resolve the configured case-card knowledge directory or return None."""
    raw = os.environ.get("CTFY_KB_DIR", "") if configured is None else configured
    raw = str(raw or "").strip()
    if not raw:
        return None
    root = Path(raw).expanduser()
    if not root.is_absolute():
        # main.py resolves this path, but the local console starts the
        # router directly, so a relative value must still anchor at the
        # repository root. Tests use an absolute tmp path; skip a
        # relative value under pytest so a test run never edits knowledge/.
        if skip_relative_in_pytest and os.environ.get("PYTEST_CURRENT_TEST"):
            return None
        root = (repo_root / root).resolve()
    return root


def archive_solved_case(
    challenge_code: str,
    *,
    board: Any,
    reports: Sequence[Any] = (),
    repo_root: Path,
    emit: Callable[[str, Mapping[str, Any]], Any] | None = None,
    kb_dir: str | None = None,
    safe_dir_name: Callable[[str], str] = safe_challenge_dir_name,
    board_error_types: tuple[type[Exception], ...] = (),
) -> Path | None:
    """Write or refresh a reusable case card, without copying flag values."""
    challenge = board.get_challenge(challenge_code)
    if challenge is None:
        return None
    root = resolve_kb_root(kb_dir, repo_root=repo_root)
    if root is None:
        return None
    target = root / "ctf_cases" / f"{safe_dir_name(challenge_code)}.md"
    facts: list[Any] = []
    try:
        facts = list(board.facts(challenge_code))
    except board_error_types:
        facts = []
    report_list = list(reports)
    if target.exists():
        try:
            existing = target.read_text(encoding="utf-8")
        except OSError:
            return None
        marker = _ARCHIVE_REPORTS_RE.search(existing)
        # Preserve manually written cards and do not replace a richer
        # archive with the empty report list of a fresh router process.
        if marker is None or len(report_list) <= int(marker.group(1)):
            return None
    rendered = render_case_card(challenge, facts, report_list)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + ".tmp")
        temporary.write_text(rendered, encoding="utf-8")
        temporary.replace(target)
    except OSError as exc:
        if emit is not None:
            emit(
                "case_archive_failed",
                {"challenge_code": challenge_code, "error": str(exc)[:200]},
            )
        return None
    if emit is not None:
        emit(
            "case_archived",
            {
                "challenge_code": challenge_code,
                "path": str(target),
                "facts": len(facts),
            },
        )
    return target


__all__ = [
    "archive_solved_case",
    "redact_case_text",
    "render_case_card",
    "resolve_kb_root",
    "safe_challenge_dir_name",
]
