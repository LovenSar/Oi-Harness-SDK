#!/usr/bin/env python3
"""Report wasted turns in a runtime journal.

Prompt tuning needs a fixed view of whether the solver is circling.  This
tool reads one ``runtime.sqlite3`` and reports the signals that mattered in
past runs: exact duplicate commands, repeated URL fetches, repeated file
reads, planner cost, duplicate plans, and turns that produced no tool call.

The tool is read-only.  It never writes the journal, the task, or artifacts.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path

URL = re.compile(r"https?://[^\s\"'`)\]]+")
READ_COMMAND = re.compile(r"\b(?:cat|head|tail|sed|grep|less|more|xxd|strings|wc)\b")
FILE_TOKEN = re.compile(r"[A-Za-z0-9_./-]+\.(?:js|json|html|htm|txt|php|py|md|xml|css|map)")
PLAN_MARKER = "COORDINATOR RE-PLAN"


def open_journal(path: Path) -> sqlite3.Connection:
    uri = f"file:{path.as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    return con


def solver_session(con: sqlite3.Connection, requested: str = "") -> str:
    if requested:
        return requested
    rows = con.execute(
        "select s.id, count(r.id) n from sessions s "
        "left join runs r on r.session_id = s.id "
        "where s.id not like 'ctf-planner-%' "
        "group by s.id order by n desc"
    ).fetchall()
    if not rows:
        raise SystemExit("no solver session in journal")
    return str(rows[0]["id"])


def session_runs(con: sqlite3.Connection, sid: str) -> list[sqlite3.Row]:
    return con.execute(
        "select id, started_at, outcome_json from runs where session_id=? "
        "order by started_at, rowid", (sid,)).fetchall()


def parse_command(arguments_json: str) -> str:
    try:
        value = json.loads(arguments_json or "{}")
    except ValueError:
        return ""
    return str(value.get("command") or "") if isinstance(value, dict) else ""


def read_files(command: str) -> list[str]:
    """Collect file tokens only from segments that actually read a file.

    A command often mixes a curl that writes a cookie jar with a cat that
    reads something else.  Counting every token in the whole command made
    ``cookies.txt`` look like the most-read file when it was only passed to
    curl.
    """
    files = []
    for segment in re.split(r"[;\n]|&&|\|\||\|", command):
        if READ_COMMAND.search(segment):
            files.extend(FILE_TOKEN.findall(segment))
    return files


def summarize(db: Path, session: str = "") -> dict:
    con = open_journal(db)
    sid = solver_session(con, session)
    runs = session_runs(con, sid)
    turn_of = {str(run["id"]): index for index, run in enumerate(runs, 1)}
    tools = con.execute(
        "select t.run_id, t.name, t.arguments_json, t.result_json "
        "from tool_invocations t join runs r on r.id = t.run_id "
        "where r.session_id=? order by t.turn_id, t.ordinal", (sid,)
    ).fetchall()

    commands: Counter[str] = Counter()
    first_turn: dict[str, int] = {}
    file_reads: Counter[str] = Counter()
    urls: Counter[str] = Counter()
    curl_calls = 0
    spilled = 0
    for row in tools:
        command = parse_command(row["arguments_json"])
        if not command:
            continue
        signature = re.sub(r"\s+", " ", command).strip()[:300]
        commands[signature] += 1
        first_turn.setdefault(signature, turn_of.get(str(row["run_id"]), 0))
        for token in read_files(command):
            file_reads[token] += 1
        curl_calls += len(re.findall(r"\bcurl\b", command))
        for url in URL.findall(command):
            urls[url.rstrip(".,;")] += 1
        if "[full output:" in str(row["result_json"] or ""):
            spilled += 1

    solver_in = solver_out = 0
    for run in runs:
        try:
            outcome = json.loads(run["outcome_json"] or "{}")
        except ValueError:
            continue
        solver_in += int(outcome.get("input_tokens") or 0)
        solver_out += int(outcome.get("output_tokens") or 0)

    used_runs = {str(row["run_id"]) for row in tools}
    empty_turns = []
    for index, run in enumerate(runs, 1):
        if str(run["id"]) in used_runs:
            continue
        message = con.execute(
            "select message_json from messages where run_id=? and source='model' "
            "order by ordinal limit 1", (run["id"],)).fetchone()
        content = ""
        if message:
            try:
                content = str(json.loads(message["message_json"]).get("content") or "")
            except ValueError:
                content = ""
        empty_turns.append({"turn": index, "chars": len(content)})

    plans = []
    for row in con.execute(
            "select message_json from messages where session_id=? and source='user' "
            "order by ordinal", (sid,)):
        try:
            content = str(json.loads(row["message_json"]).get("content") or "")
        except ValueError:
            continue
        if PLAN_MARKER in content:
            plans.append(content)
    plan_ids = {hashlib.sha1(re.sub(r"\s+", " ", plan).encode("utf-8")).hexdigest()[:10]
                for plan in plans}

    planner_out = planner_in = planner_runs = 0
    for row in con.execute(
            "select outcome_json from runs where session_id like 'ctf-planner-%'"):
        try:
            outcome = json.loads(row["outcome_json"] or "{}")
        except ValueError:
            continue
        planner_in += int(outcome.get("input_tokens") or 0)
        planner_out += int(outcome.get("output_tokens") or 0)
        planner_runs += 1

    repeated = [{"count": count, "first_turn": first_turn[command], "command": command}
                for command, count in commands.most_common(10) if count >= 2]
    con.close()
    return {
        "database": str(db),
        "session": sid,
        "turns": len(runs),
        "tool_calls": len(tools),
        "solver_input_tokens": solver_in,
        "solver_output_tokens": solver_out,
        "planner_runs": planner_runs,
        "planner_input_tokens": planner_in,
        "planner_output_tokens": planner_out,
        "plan_messages": len(plans),
        "unique_plans": len(plan_ids),
        "repeated_commands": repeated,
        "repeated_reads": [{"file": name, "count": count}
                           for name, count in file_reads.most_common(10) if count >= 2],
        "curl_calls": curl_calls,
        "literal_urls": len(urls),
        "spilled_results": spilled,
        "empty_turns": empty_turns,
    }


def format_report(report: dict) -> str:
    lines = [
        f"session   {report['session']}",
        f"turns     {report['turns']}   tools {report['tool_calls']}   "
        f"planner {report['planner_runs']} ({report['plan_messages']} injected, "
        f"{report['unique_plans']} unique)",
        f"tokens    solver {report['solver_input_tokens']} in / "
        f"{report['solver_output_tokens']} out   planner "
        f"{report['planner_input_tokens']} in / {report['planner_output_tokens']} out",
        f"network   {report['curl_calls']} curl calls, "
        f"{report['literal_urls']} literal URLs",
        f"spill     {report['spilled_results']} truncated results",
    ]
    if report["empty_turns"]:
        turns = ", ".join(f"t{item['turn']}({item['chars']}c)"
                          for item in report["empty_turns"])
        lines.append(f"no tool   {turns}")
    if report["repeated_commands"]:
        lines.append("repeated commands")
        for item in report["repeated_commands"]:
            lines.append(f"  x{item['count']} from turn {item['first_turn']}: "
                         f"{item['command'][:110]}")
    if report["repeated_reads"]:
        lines.append("repeated reads")
        for item in report["repeated_reads"]:
            lines.append(f"  x{item['count']} {item['file']}")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path, help="path to runtime.sqlite3")
    parser.add_argument("--session", default="", help="solver session id")
    parser.add_argument("--json", action="store_true", help="emit the raw report")
    args = parser.parse_args()
    if not args.database.is_file():
        parser.error(f"journal not found: {args.database}")
    report = summarize(args.database, args.session)
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json
          else format_report(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
