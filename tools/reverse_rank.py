#!/usr/bin/env python3
"""Compare local reverse-bench times against CTFY historical durations.

This is a validation helper, not part of the solver runtime. It reads the
platform token from an ignored file or ``CTFY_TOKEN`` and never prints it.
The comparison excludes our own team's historical attempts, as requested:
the question is how the current agent's elapsed time ranks against other
teams and agents, not against our own older runs.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from oi_core.transport import loads, request_bytes  # noqa: E402

DEFAULT_TOKEN_FILE = Path("_temp/live/.token.pf-20261112")
DEFAULT_COMPETITION = "d35cc057773c44f79eec192b54551327"
BASE = "https://ctfy.io"


def load_token(path: Path) -> str:
    # The ignored live token is authoritative for this drill. An environment
    # token may be scoped to a different competition and cannot read /me.
    value = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
    if not value:
        value = os.environ.get("CTFY_TOKEN", "").strip()
    if not value:
        raise SystemExit(f"missing token: create {path} or set CTFY_TOKEN")
    return value


def api(token: str, path: str) -> Any:
    status, _headers, raw = request_bytes(
        "GET",
        BASE + path,
        headers={"Authorization": "Bearer " + token},
        timeout=30,
        follow_redirects=True,
    )
    if status >= 400:
        detail = raw[:500].decode("utf-8", "replace")
        raise SystemExit(f"platform request failed ({status}): {detail}")
    return loads(raw)


def our_team(token: str, competition_id: str) -> tuple[str, str]:
    me = api(token, "/api/v1/me")
    for row in me.get("competition_teams", []):
        if row.get("competition_id") == competition_id:
            return str(row.get("team_id") or ""), str(row.get("team_name") or "")
    return "", ""


def historical_durations(token: str, code: str, competition_id: str,
                         exclude_team: str) -> list[float]:
    path = (f"/api/v1/challenges/{code}/solve-attempts?"
            f"competition_id={competition_id}&include_unsolved=true&limit=1000")
    payload = api(token, path)
    per_team: dict[str, float] = {}
    for row in payload.get("per_team", []):
        team = str(row.get("team_id") or "")
        duration = row.get("best_duration_s")
        if team == exclude_team or not isinstance(duration, (int, float)):
            continue
        if duration > 0:
            per_team[team] = min(per_team.get(team, duration), float(duration))
    if not per_team:
        # Some suites archive attempts without a solved aggregate. The raw
        # attempt duration is still a valid speed observation.
        for row in payload.get("attempts", []):
            team = str(row.get("team_id") or "")
            duration = row.get("duration_s")
            if team == exclude_team or not isinstance(duration, (int, float)):
                continue
            if duration > 0:
                per_team[team] = min(per_team.get(team, duration), float(duration))
    return sorted(per_team.values())


def rank_of(value: float, population: list[float]) -> int:
    return 1 + sum(1 for item in population if item < value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="reverse_rank")
    parser.add_argument("--summary", type=Path, action="append", required=True)
    parser.add_argument("--competition-id", default=DEFAULT_COMPETITION)
    parser.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE)
    args = parser.parse_args(argv)
    token = load_token(args.token_file)
    team_id, team_name = our_team(token, args.competition_id)
    print(f"team: {team_name or team_id or 'unknown'}")
    for summary_path in args.summary:
        payload = json.loads(summary_path.read_text(encoding="utf-8"))
        print(f"round: {summary_path}")
        for item in payload.get("results", []):
            code = item.get("code")
            elapsed = item.get("elapsed_s")
            if not item.get("correct") or not isinstance(elapsed, (int, float)):
                continue
            population = historical_durations(
                token, code, args.competition_id, team_id)
            rank = rank_of(float(elapsed), population)
            top5 = "TOP5" if rank <= 5 else "outside"
            threshold = population[4] if len(population) >= 5 else None
            print(f"  {code}: {elapsed:.3f}s rank={rank}/{len(population)+1} "
                  f"{top5} top5_threshold={threshold}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
