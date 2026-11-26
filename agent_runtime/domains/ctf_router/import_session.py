"""Import a finished single-agent session into the router board.

The single agent may have built useful facts and platform-confirmed answers.
Workers must not inherit its raw chat transcript, so this module projects only
structured state:

* platform-confirmed answers become ``flag_correct`` facts;
* other answers stay ``flag_candidate``;
* findings, failed paths, hints, and trials become bounded facts;
* a short legacy reference is recorded as evidence, never the full transcript.

Import is idempotent: fact ids are derived from the source session and item
index, so re-running the importer does not duplicate rows.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Iterable, Mapping

from .board import RouterBoard
from .contracts import Challenge, Fact, CHALLENGE_SOLVED


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _stable_id(session: str, kind: str, index: int, text: str) -> str:
    digest = hashlib.sha256(
        f"{session}\0{kind}\0{index}\0{text}".encode("utf-8", "replace")
    ).hexdigest()[:16]
    return f"legacy:{session}:{kind}:{digest}"


def _items(values: Any) -> Iterable[Mapping[str, Any]]:
    for item in values if isinstance(values, list) else []:
        if isinstance(item, Mapping):
            yield item


def _challenge_from(task: Mapping[str, Any], directory: Path) -> Challenge:
    raw = task.get("challenge") if isinstance(task.get("challenge"), Mapping) else {}
    code = str(raw.get("id") or task.get("challenge_code") or
               task.get("challenge_id") or directory.name)
    return Challenge(
        code=code,
        difficulty=str(raw.get("difficulty") or task.get("difficulty") or "easy"),
        points=int(raw.get("points") or task.get("points") or 0),
        flag_count=max(1, int(raw.get("flag_count") or task.get("flag_count") or 1)),
        description=str(raw.get("description") or task.get("description") or ""),
    )


def import_session(board: RouterBoard, directory: str | Path) -> dict[str, Any]:
    """Project one session directory onto the board; return import counts."""
    root = Path(directory).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"session directory does not exist: {root}")
    task = _read_json(root / "task.json")
    result = _read_json(root / "result.json")
    blackboard = _read_json(root / "blackboard.json")
    state = _read_json(root / "runtime_state.json")
    if not task and not result and not blackboard:
        raise ValueError(f"no task/result/blackboard in {root}")
    session = root.name
    challenge = _challenge_from(task, root)
    source = f"legacy:{session}"
    board.upsert_challenges([challenge])

    answers = result.get("answers") if isinstance(result.get("answers"), dict) else {}
    solved = {str(item) for item in result.get("solved", [])
              if isinstance(item, (str, int))}
    fully_solved = bool(result.get("fully_solved")) or (
        bool(solved) and len(solved) >= challenge.flag_count)
    facts: list[Fact] = []
    confirmed = candidate = ruled_out = 0

    for index, (question_id, value) in enumerate(answers.items()):
        statement = str(value or "").strip()
        if not statement:
            continue
        qid = str(question_id)
        is_confirmed = qid in solved
        kind = "flag_correct" if is_confirmed else "flag_candidate"
        facts.append(Fact(
            fact_id=_stable_id(session, kind, index, statement),
            challenge_code=challenge.code, kind=kind, statement=statement,
            evidence_ref=f"{source}:result.json",
            source_worker=source, confidence=1.0 if is_confirmed else 0.5))
        if is_confirmed:
            confirmed += 1
        else:
            candidate += 1

    for index, item in enumerate(_items(blackboard.get("findings"))):
        statement = json.dumps(item, ensure_ascii=False, sort_keys=True)[:1000]
        facts.append(Fact(
            fact_id=_stable_id(session, "confirmed", index, statement),
            challenge_code=challenge.code, kind="confirmed", statement=statement,
            evidence_ref=f"{source}:blackboard.json", source_worker=source,
            confidence=0.7))
    for index, item in enumerate(_items(blackboard.get("failed_paths"))):
        statement = json.dumps(item, ensure_ascii=False, sort_keys=True)[:1000]
        facts.append(Fact(
            fact_id=_stable_id(session, "ruled_out", index, statement),
            challenge_code=challenge.code, kind="ruled_out", statement=statement,
            evidence_ref=f"{source}:blackboard.json", source_worker=source,
            confidence=0.8))
        ruled_out += 1
    for index, item in enumerate(_items(blackboard.get("hints"))):
        statement = json.dumps(item, ensure_ascii=False, sort_keys=True)[:1000]
        kind = "flag_candidate" if "flag" in statement.lower() else "open_question"
        facts.append(Fact(
            fact_id=_stable_id(session, kind, index, statement),
            challenge_code=challenge.code, kind=kind, statement=statement,
            evidence_ref=f"{source}:blackboard.json", source_worker=source,
            confidence=0.5))
    for index, item in enumerate(list(_items(state.get("observations")))[-12:]):
        statement = str(item or "").strip()[:1000]
        if not statement:
            continue
        facts.append(Fact(
            fact_id=_stable_id(session, "observation", index, statement),
            challenge_code=challenge.code, kind="confirmed", statement=statement,
            evidence_ref=f"{source}:runtime_state.json", source_worker=source,
            confidence=0.6))

    for fact in facts:
        try:
            board.add_fact(fact)
        except Exception:
            continue
    if fully_solved:
        board.set_challenge_status(
            challenge.code, CHALLENGE_SOLVED, reason="legacy_session_import")
    board.emit_event("legacy_session_imported", {
        "source": source,
        "challenge_code": challenge.code,
        "answers": len(answers),
        "confirmed": confirmed,
        "candidates": candidate,
        "ruled_out": ruled_out,
        "fully_solved": fully_solved,
    })
    return {
        "source": str(root), "session": session,
        "challenge_code": challenge.code, "facts": len(facts),
        "confirmed": confirmed, "candidates": candidate,
        "ruled_out": ruled_out, "fully_solved": fully_solved,
    }


def import_sessions(board: RouterBoard, directories: Iterable[str | Path]) -> list[dict[str, Any]]:
    return [import_session(board, directory) for directory in directories]


__all__ = ["import_session", "import_sessions"]
