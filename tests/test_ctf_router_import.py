from __future__ import annotations

import json
from pathlib import Path

from agent_runtime.domains.ctf_router.board import RouterBoard
from agent_runtime.domains.ctf_router.import_session import import_session


def test_import_projects_confirmed_answers_and_rejects_guesses(tmp_path):
    session = tmp_path / "legacy-session"
    session.mkdir()
    (session / "task.json").write_text(json.dumps({
        "challenge": {"id": "C1", "difficulty": "medium", "points": 250,
                      "flag_count": 1, "description": "demo"},
        "questions": [{"id": "flag"}],
    }), encoding="utf-8")
    (session / "result.json").write_text(json.dumps({
        "answers": {"flag": "FLAG{confirmed}"},
        "solved": ["flag"], "fully_solved": True,
    }), encoding="utf-8")
    (session / "blackboard.json").write_text(json.dumps({
        "findings": [{"type": "endpoint", "value": "/admin"}],
        "failed_paths": [{"approaches": ["dirb"]}],
        "hints": [{"type": "flag_candidate", "value": "FLAG{guess}"}],
    }), encoding="utf-8")
    board = RouterBoard(tmp_path / "board.sqlite3")
    try:
        first = import_session(board, session)
        second = import_session(board, session)
        assert first["confirmed"] == 1
        assert second["facts"] == first["facts"]
        assert board.get_challenge("C1").status == "solved"
        facts = board.facts("C1")
        assert any(fact.kind == "flag_correct" and fact.statement == "FLAG{confirmed}"
                   for fact in facts)
        assert any(fact.kind == "flag_candidate" for fact in facts)
        assert any(fact.kind == "ruled_out" for fact in facts)
        assert len(facts) == first["facts"]
    finally:
        board.close()
