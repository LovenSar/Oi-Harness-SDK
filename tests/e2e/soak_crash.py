"""崩溃注入长跑的父进程编排器（soak 场景专用，仅测试侧）。

职责：
- 生成写死随机种子的崩溃计划（轮次 + A/B/C/D 四类崩溃点）；
- 在独立子进程拉起 ``soak_driver.py``，按标记用 ``taskkill /F /PID``（Windows）
  或 ``SIGKILL``（POSIX）真杀进程，再重启 driver 从同一库、同一会话续跑；
- 采集 C1—C14 证据，落 ``evidence.json`` 与 ``crashes.jsonl``。

本编排器不重建库、不清表；driver 内部也不自行退出，退出只来自本编排器强杀或自然跑完。

模式：
- ``--mode speed``：无崩溃，默认 100 轮，测单轮耗时与落盘提交次数；
- ``--mode rehearsal``：默认 60 轮、8 次崩溃（四类各 2）；
- ``--mode soak``：默认 2000 轮、67 次崩溃（正式长跑，需另行放行）。
"""
from __future__ import annotations

import argparse
import json
import os
import random
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Sequence

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from oi_core.storage import SQLiteRuntimeStore  # noqa: E402

DRIVER = Path(__file__).resolve().parent / "soak_driver.py"
POINTS = ("A", "B", "C", "D")
# 恢复后可继续跑的会话状态；其余状态一律不算恢复成功。
RESUMABLE_SESSION_STATUSES = {"idle", "running"}

MODE_DEFAULTS = {
    "speed": {"rounds": 100, "crashes": 0},
    "rehearsal": {"rounds": 60, "crashes": 8},
    "soak": {"rounds": 2000, "crashes": 67},
}


# ── 崩溃计划 ──────────────────────────────────────────────────────────────────

def generate_plan(rounds: int, crashes: int, seed: int) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    if crashes <= 0:
        return []
    lo = max(2, rounds // 10)
    hi = max(lo, rounds - max(2, rounds // 10))
    pick_count = min(crashes, hi - lo + 1)
    picks = sorted(rng.sample(range(lo, hi + 1), pick_count))
    entries: list[dict[str, Any]] = []
    for index, round_no in enumerate(picks):
        entries.append({"index": index, "round": round_no,
                        "point": POINTS[index % len(POINTS)]})
    return entries


# ── 子进程管理 ────────────────────────────────────────────────────────────────

def launch_driver(run_dir: Path, args: argparse.Namespace, session_id: str,
                  plan_path: Path, db_name: str) -> tuple[subprocess.Popen, Any]:
    cmd = [
        args.python, str(DRIVER),
        "--run-dir", str(run_dir),
        "--rounds", str(args.rounds),
        "--seed", str(args.seed),
        "--session-id", session_id,
        "--plan", str(plan_path),
        "--db-name", db_name,
    ]
    if args.crashes == 0:
        cmd.append("--no-crash")
    log_handle = (run_dir / "driver.log").open("ab")
    proc = subprocess.Popen(
        cmd, cwd=str(_REPO_ROOT), stdout=log_handle,
        stderr=subprocess.STDOUT, text=False)
    return proc, log_handle


def kill_process(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/PID", str(proc.pid)],
                       capture_output=True)
    else:
        os.kill(proc.pid, signal.SIGKILL)


# ── 只读快照（取证用，不写库） ────────────────────────────────────────────────

def _ro_connection(db_path: Path) -> sqlite3.Connection:
    uri = f"file:{db_path}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    return con


def read_snapshot(db_path: Path, session_id: str) -> dict[str, Any]:
    snapshot: dict[str, Any] = {"turn": None, "position": None,
                                "messages": None, "tokens_used": None,
                                "session_status": None}
    if not db_path.exists():
        return snapshot
    con = _ro_connection(db_path)
    try:
        row = con.execute(
            "SELECT status FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row is not None:
            snapshot["session_status"] = row["status"]
        snapshot["messages"] = con.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id=?",
            (session_id,)).fetchone()[0]
        cp = con.execute(
            "SELECT state_json FROM checkpoints WHERE session_id=? "
            "ORDER BY version DESC LIMIT 1", (session_id,)).fetchone()
        if cp is not None:
            state = json.loads(cp["state_json"])
            snapshot["turn"] = state.get("turn")
            snapshot["position"] = state.get("message_position")
            budget = state.get("budget") or {}
            snapshot["tokens_used"] = budget.get("tokens_used")
    finally:
        con.close()
    return snapshot


def db_size_bytes(db_path: Path) -> dict[str, int]:
    sizes: dict[str, int] = {}
    for suffix in ("", "-wal", "-shm"):
        candidate = db_path.with_name(db_path.name + suffix)
        if candidate.exists():
            sizes[suffix or "main"] = candidate.stat().st_size
    return sizes


# ── 标记轮询 ─────────────────────────────────────────────────────────────────

def _clear_resumed(run_dir: Path) -> None:
    """清理上一轮恢复哨兵，避免把旧快照当成新进程的重启快照。"""
    sentinel = run_dir / "resumed.json"
    if sentinel.exists():
        sentinel.unlink()


def _wait_resumed(run_dir: Path, timeout: float) -> dict[str, Any] | None:
    """等 driver 重启后写出的恢复就绪哨兵；超时或进程结束返回 None。"""
    sentinel = run_dir / "resumed.json"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if sentinel.exists():
            try:
                return json.loads(sentinel.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pass
        if (run_dir / "done.json").exists() or \
                (run_dir / "blocked.json").exists():
            return None
        time.sleep(0.05)
    return None


def poll_marker(markers_dir: Path, expected_index: int, timeout: float
                ) -> tuple[dict[str, Any] | None, str]:
    """返回 (marker, reason)；reason: found / finished / timeout。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for marker_file in sorted(markers_dir.glob("marker-*.json")):
            try:
                data = json.loads(marker_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if data.get("index") == expected_index:
                return data, "found"
        if (markers_dir.parent / "done.json").exists() or \
                (markers_dir.parent / "blocked.json").exists():
            return None, "finished"
        time.sleep(0.1)
    return None, "timeout"


# ── 取证 C1—C14 ──────────────────────────────────────────────────────────────

def _checkpoint_rows(con: sqlite3.Connection, session_id: str) -> list[dict[str, Any]]:
    rows = con.execute(
        "SELECT version, state_json, created_at FROM checkpoints "
        "WHERE session_id=? ORDER BY version ASC", (session_id,)).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            state = json.loads(row["state_json"])
        except (TypeError, ValueError):
            continue
        out.append({"version": row["version"], "state": state,
                    "created_at": row["created_at"]})
    return out


def collect_evidence(run_dir: Path, session_id: str, db_name: str,
                     plan: list[dict[str, Any]], crash_log: list[dict[str, Any]],
                     elapsed_seconds: float, per_round_ms: float | None,
                     tx_per_round: float | None,
                     expected_turns: int) -> dict[str, Any]:
    db_path = run_dir / db_name
    store = SQLiteRuntimeStore(db_path)
    evidence: dict[str, Any] = {"meta": {
        "run_dir": str(run_dir), "session_id": session_id,
        "elapsed_seconds": round(elapsed_seconds, 3),
        "planned_crashes": len(plan),
    }}
    try:
        session = store.get_session(session_id)
        runs = store.list_runs(session_id)
        messages = store.load_messages(session_id)
        invocations: list[dict[str, Any]] = []
        for run in runs:
            invocations.extend(store.list_tool_invocations(run["run_id"]))
        events = store.list_events(session_id)

        con = _ro_connection(db_path)
        try:
            cp_rows = _checkpoint_rows(con, session_id)
            # C5：position ≤ 已落盘消息条数
            message_count = len(messages)
            c5_violations = [
                {"version": r["version"], "position": r["state"].get("message_position")}
                for r in cp_rows
                if isinstance(r["state"].get("message_position"), int)
                and r["state"]["message_position"] > message_count
            ]
            # C6：position 跨重启单调不减
            positions = [r["state"].get("message_position", 0) for r in cp_rows]
            c6_violations = [
                {"index": i, "prev": positions[i - 1], "curr": positions[i]}
                for i in range(1, len(positions)) if positions[i] < positions[i - 1]
            ]
            # C9：tokens_used 单调不减、重启不归零
            tokens = [(r["state"].get("budget") or {}).get("tokens_used", 0)
                      for r in cp_rows]
            c9_violations = [
                {"index": i, "prev": tokens[i - 1], "curr": tokens[i]}
                for i in range(1, len(tokens))
                if isinstance(tokens[i], int) and isinstance(tokens[i - 1], int)
                and tokens[i] < tokens[i - 1]
            ]
            # C12：归档主键无重复、热表与归档无同主键
            c12 = _archive_check(con)
            # C13：完整性检查
            integrity = con.execute("PRAGMA integrity_check").fetchall()
            c13 = [row[0] for row in integrity]
            # C14 对账留痕：ui_events 对账事件 + human_reconciliation 消息。
            recon_ui_events = con.execute(
                "SELECT COUNT(*) FROM ui_events WHERE "
                "json_extract(event_json, '$.kind') = 'reconciliation_state'"
            ).fetchone()[0] if _table_exists(con, "ui_events") else 0
            recon_messages = con.execute(
                "SELECT COUNT(*) FROM messages WHERE "
                "source = 'human_reconciliation'").fetchone()[0]
        finally:
            con.close()

        # C7：prepared 残留
        prepared = [v for v in invocations if v["state"] == "prepared"]
        # C8：计数器文件行数 == 唯一 call_id；completed 集合以对账证据为准。
        counter_path = run_dir / "counter.txt"
        counter_lines = [line.strip() for line in counter_path.read_text(
            encoding="utf-8").splitlines() if line.strip()] if counter_path.exists() else []
        counter_set = sorted(set(counter_lines))
        # 对账证据：completed 必须在计数器文件里有行；not_executed 不得有行。
        recon_path = run_dir / "reconciliation_evidence.json"
        recon_completed: set[str] = set()
        recon_not_executed: set[str] = set()
        recon_entries: list[dict[str, Any]] = []
        if recon_path.exists():
            recon_doc = json.loads(recon_path.read_text(encoding="utf-8"))
            recon_entries = recon_doc.get("entries", [])
            for entry in recon_entries:
                if entry.get("outcome") == "completed" and entry.get("evidence_found"):
                    recon_completed.add(entry["call_id"])
                elif entry.get("outcome") == "not_executed":
                    recon_not_executed.add(entry["call_id"])
        executed_states = {"executed", "result_committed",
                           "reconciled_result_committed", "unknown_result_committed"}
        executed_ids = sorted({v["call_id"] for v in invocations
                               if v["state"] in executed_states})
        # 正常轮次（未崩溃）调用账已执行的，加上对账证据判 completed 的。
        completed_ids = sorted(
            (set(executed_ids) - recon_not_executed) | recon_completed)
        c8_match = (counter_set == completed_ids
                    and len(counter_lines) == len(counter_set)
                    and not (recon_not_executed & set(counter_lines)))

        # C14：每个 run 都有启动留痕（model_started 事件）；对账留痕查 ui_events
        # 与 human_reconciliation 消息（会话回 idle 后 list_reconciliation_operations 为空）。
        runs_with_event = {e["run_id"] for e in events if e["kind"] == "model_started"}
        all_run_ids = {run["run_id"] for run in runs}
        missing_events = sorted(all_run_ids - runs_with_event)
        reconciliations = store.list_reconciliation_operations(session_id)

        final_checkpoint = cp_rows[-1]["state"] if cp_rows else {}
        # runs 已按 started_at 升序，最后一个即收尾 run。
        last_run = runs[-1] if runs else None
        last_run_exists = last_run is not None
        last_run_completed = (last_run is not None
                              and last_run.get("status") == "completed")
        cp_turn = final_checkpoint.get("turn")
        checkpoint_turn_matches = cp_turn == expected_turns
        evidence["C1"] = {
            "completed": bool(last_run_exists and last_run_completed
                               and checkpoint_turn_matches),
            "last_run_id": last_run.get("run_id") if last_run else None,
            "last_run_status": last_run.get("status") if last_run else None,
            "final_turn": cp_turn,
            "expected_turns": expected_turns,
            "session_status": session["status"] if session else None,
            "run_statuses": sorted({run["status"] for run in runs}),
            "checks": {
                "last_run_exists": last_run_exists,
                "last_run_completed": last_run_completed,
                "checkpoint_turn_matches": checkpoint_turn_matches,
            },
        }
        delays = [c.get("delay_rounds") for c in crash_log
                  if isinstance(c.get("delay_rounds"), int)]
        evidence["C2"] = {
            "planned": len(plan),
            "killed_count": len(crash_log),
            "kills": crash_log,
            "alignment": {
                "entries": [
                    {"index": c["index"],
                     "planned_round": c.get("planned_round"),
                     "fired_at_round": c.get("fired_at_round"),
                     "delay_rounds": c.get("delay_rounds")}
                    for c in crash_log],
                "delay_min": min(delays) if delays else None,
                "delay_max": max(delays) if delays else None,
                "delay_mean": round(sum(delays) / len(delays), 3) if delays else None,
                "nonzero_delay": sum(1 for d in delays if d != 0),
            },
        }
        evidence["C3"] = {
            "recovered": sum(1 for c in crash_log if c["recovery_ok"]),
            "blocked": sum(1 for c in crash_log if not c["recovery_ok"]),
            "total": len(crash_log),
            "success_rate": (sum(1 for c in crash_log if c["recovery_ok"]) / len(crash_log)
                             if crash_log else 1.0),
        }
        evidence["C4"] = [
            {"index": c["index"], "point": c["point"],
             "planned_round": c.get("planned_round"),
             "fired_at_round": c.get("fired_at_round"),
             "delay_rounds": c.get("delay_rounds"),
             "turn_before": c["snapshot_before"].get("turn"),
             "position_before": c["snapshot_before"].get("position"),
             "tokens_before": c["snapshot_before"].get("tokens_used"),
             "after_restart_immediate": c.get("after_restart_immediate"),
             "final_snapshot": c.get("final_snapshot"),
             "delta_immediate": (
                 None if c.get("turn_after") is None or
                 c["snapshot_before"].get("turn") is None
                 else c["turn_after"] - c["snapshot_before"].get("turn")),
             "note": "after_restart_immediate 为重启后、再推进前的库内快照；"
                     "final_snapshot 为结束终态，仅旁证"}
            for c in crash_log
        ]
        evidence["C5"] = {"message_count": message_count, "violations": c5_violations}
        evidence["C6"] = {"positions": positions, "violations": c6_violations}
        evidence["C7"] = {"prepared_residual": len(prepared),
                          "prepared_call_ids": [v["call_id"] for v in prepared]}
        evidence["C8"] = {
            "counter_lines": len(counter_lines),
            "unique_counter_ids": len(counter_set),
            "completed_call_ids": len(completed_ids),
            "reconciled_completed": sorted(recon_completed),
            "reconciled_not_executed": sorted(recon_not_executed),
            "match": c8_match,
        }
        evidence["C9"] = {"tokens_used_series": tokens, "violations": c9_violations,
                          "final_tokens_used": tokens[-1] if tokens else None}
        sizes = db_size_bytes(db_path)
        evidence["C10"] = {
            "bytes": sizes,
            "total_bytes": sum(sizes.values()),
            "mb": round(sum(sizes.values()) / (1024 * 1024), 3),
        }
        evidence["C11"] = {
            "final_status": session["status"] if session else None,
            "stuck_in_needs_reconciliation": session is not None
            and session["status"] == "needs_reconciliation",
        }
        evidence["C12"] = c12
        evidence["C13"] = {"integrity_check": c13, "ok": c13 == ["ok"]}
        evidence["C14"] = {
            "runs": len(all_run_ids),
            "runs_with_start_event": len(runs_with_event),
            "missing_start_event_runs": missing_events,
            "reconciliation_ops": len(reconciliations),
            "reconciliation_ui_events": recon_ui_events,
            "reconciliation_messages": recon_messages,
        }

        # 单轮耗时与推算
        evidence["performance"] = {
            "elapsed_seconds": round(elapsed_seconds, 3),
            "completed_turns": final_checkpoint.get("turn"),
            "per_round_ms": round(per_round_ms, 3) if per_round_ms else None,
            "tx_per_round": round(tx_per_round, 3) if tx_per_round else None,
        }
    finally:
        store.close()
    return evidence


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone() is not None


def _archive_check(con: sqlite3.Connection) -> dict[str, Any]:
    specs = {
        "messages": ("messages", "messages_archive", ["session_id", "ordinal"]),
        "events": ("events", "events_archive", ["session_id", "sequence"]),
        "tool_invocations": ("tool_invocations", "tool_invocations_archive",
                             ["run_id", "call_id"]),
    }
    result: dict[str, Any] = {"archives_present": [], "duplicate_keys": [],
                              "hot_archive_overlap": []}
    for name, (hot, archive, key) in specs.items():
        has_archive = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (archive,)).fetchone() is not None
        if not has_archive:
            continue
        result["archives_present"].append(archive)
        key_cols = ", ".join(key)
        dup = con.execute(
            f"SELECT {key_cols}, COUNT(*) c FROM {archive} "
            f"GROUP BY {key_cols} HAVING c > 1").fetchall()
        if dup:
            result["duplicate_keys"].append(
                {"archive": archive, "rows": [tuple(row) for row in dup]})
        overlap = con.execute(
            f"SELECT h.{key[0]}, h.{key[1]} FROM {hot} h JOIN {archive} a "
            f"ON h.{key[0]}=a.{key[0]} AND h.{key[1]}=a.{key[1]}").fetchall()
        if overlap:
            result["hot_archive_overlap"].append(
                {"table": hot, "rows": [tuple(row) for row in overlap]})
    return result


def estimate_soak(per_round_ms: float, restart_seconds: float | None,
                  rounds: int = 2000, crashes: int = 67) -> dict[str, Any]:
    round_seconds = per_round_ms / 1000 * rounds
    if restart_seconds is None:
        return {
            "method": "per-round wall time measured in no-crash run; "
                      "restart overhead has no measured sample and is not "
                      "guessed from a fixed fallback",
            "per_round_ms": round(per_round_ms, 3),
            "rounds": rounds,
            "crashes": crashes,
            "restart_seconds_per_crash": None,
            "round_time_seconds": round(round_seconds, 2),
            "restart_overhead_seconds": None,
            "estimated_total_seconds": None,
            "estimated_total_hours": None,
        }
    restart_seconds_total = restart_seconds * crashes
    total = round_seconds + restart_seconds_total
    return {
        "method": "per-round wall time measured in no-crash run; "
                  "restart overhead measured per cold start; "
                  "total = per_round_ms/1000*rounds + restart_seconds*crashes",
        "per_round_ms": round(per_round_ms, 3),
        "rounds": rounds,
        "crashes": crashes,
        "restart_seconds_per_crash": round(restart_seconds, 3),
        "round_time_seconds": round(round_seconds, 2),
        "restart_overhead_seconds": round(restart_seconds_total, 2),
        "estimated_total_seconds": round(total, 2),
        "estimated_total_hours": round(total / 3600, 2),
    }


# ── 编排主流程 ─────────────────────────────────────────────────────────────────

def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="soak crash-injection orchestrator")
    parser.add_argument("--mode", choices=sorted(MODE_DEFAULTS), default="rehearsal")
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--rounds", type=int, default=0)
    parser.add_argument("--crashes", type=int, default=-1)
    parser.add_argument("--seed", type=int, default=20261126)
    parser.add_argument("--session-id", default="soak-session")
    parser.add_argument("--db-name", default="soak.sqlite3")
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--marker-timeout", type=float, default=300.0)
    parser.add_argument("--single-point", default="",
                        help="若给定 A/B/C/D，把计划里所有崩溃点固定为该类（排练用）")
    parser.add_argument("--observation-only", action="store_true",
                        help="标注为补充观察：四类分布未满足，不构成 C2/C3 通过")
    args = parser.parse_args(argv)
    defaults = MODE_DEFAULTS[args.mode]
    if args.rounds <= 0:
        args.rounds = defaults["rounds"]
    if args.crashes < 0:
        args.crashes = defaults["crashes"]
    return args


def run(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv if argv is not None else sys.argv[1:])
    run_dir = Path(args.run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    markers_dir = run_dir / "markers"
    markers_dir.mkdir(exist_ok=True)
    db_path = run_dir / args.db_name

    plan = generate_plan(args.rounds, args.crashes, args.seed)
    if args.single_point:
        point = args.single_point.upper()
        if point not in POINTS:
            raise SystemExit(f"invalid single-point: {point}")
        for entry in plan:
            entry["point"] = point
    plan_path = run_dir / "plan.json"
    plan_path.write_text(json.dumps(
        {"seed": args.seed, "rounds": args.rounds, "crashes": plan},
        ensure_ascii=False, indent=2), encoding="utf-8")

    crash_log: list[dict[str, Any]] = []
    started_at = time.monotonic()
    prev_entry: dict[str, Any] | None = None
    next_index = 0
    restart_count = 0
    max_restarts = args.crashes + 5
    blocked_reason = ""

    while True:
        if (run_dir / "done.json").exists():
            break
        if (run_dir / "blocked.json").exists():
            blocked_reason = (run_dir / "blocked.json").read_text(encoding="utf-8")
            break
        if restart_count > max_restarts:
            blocked_reason = "restart budget exhausted"
            break

        _clear_resumed(run_dir)
        proc, log_handle = launch_driver(run_dir, args, args.session_id,
                                         plan_path, args.db_name)
        # 等新进程完成 recover/对账、写出恢复就绪哨兵；此刻早于下一轮工具推进。
        resumed = _wait_resumed(run_dir, args.marker_timeout)
        resumed_mono = time.monotonic()
        if prev_entry is not None:
            kill_mono = prev_entry.pop("_kill_mono", None)
            if resumed is not None and kill_mono is not None:
                # 恢复耗时口径：杀掉上一进程的时刻 → 本次就绪哨兵写出时刻。
                prev_entry["restart_latency_seconds"] = round(
                    resumed_mono - kill_mono, 3)
                prev_entry["resumed_at"] = time.time()
                prev_entry["after_restart_immediate"] = resumed
            else:
                prev_entry["restart_latency_seconds"] = None
                prev_entry["after_restart_immediate"] = None

        killed = False

        if next_index < len(plan):
            marker, reason = poll_marker(markers_dir, plan[next_index]["index"],
                                         args.marker_timeout)
            if reason == "timeout":
                kill_process(proc)
                proc.wait()
                log_handle.close()
                blocked_reason = f"marker_timeout index={plan[next_index]['index']}"
                break
            if marker is not None:
                snapshot_before = read_snapshot(db_path, args.session_id)
                kill_process(proc)
                proc.wait()
                kill_mono = time.monotonic()
                killed = True
                crash_entry = {
                    "index": marker["index"],
                    "point": marker["point"],
                    "pid": marker["pid"],
                    "turn": marker["turn"],
                    "planned_round": marker.get("planned_round"),
                    "fired_at_round": marker.get("fired_at_round"),
                    "delay_rounds": marker.get("delay_rounds"),
                    "reference_round": marker.get("reference_round"),
                    "messages_count": marker.get("messages_count"),
                    "call_id": marker.get("call_id"),
                    "killed_at": time.time(),
                    "exit_code": proc.returncode,
                    "snapshot_before": snapshot_before,
                    "recovery_ok": False,
                    "turn_after": None,
                    "after_restart_immediate": None,
                    "restart_latency_seconds": None,
                    "_kill_mono": kill_mono,
                }
                crash_log.append(crash_entry)
                prev_entry = crash_entry
                next_index += 1
                restart_count += 1
                log_handle.close()
                continue

        proc.wait()
        log_handle.close()

        # 进程退出后判定恢复结果
        if (run_dir / "done.json").exists():
            break
        if (run_dir / "blocked.json").exists():
            blocked_reason = (run_dir / "blocked.json").read_text(encoding="utf-8")
            break

        # 未命中计划标记但进程退出：若还有崩溃计划未完成，视为一次重启
        if next_index < len(plan) and not killed:
            restart_count += 1

    elapsed = time.monotonic() - started_at

    # 回填恢复结果：after_restart_immediate 是重启后、再推进前的即刻快照；
    # final_snapshot 是结束时终态快照，仅作旁证，绝不参与恢复判定。
    for entry in crash_log:
        final_snapshot = read_snapshot(db_path, args.session_id)
        entry["final_snapshot"] = final_snapshot
        immediate = entry.get("after_restart_immediate")
        turn_before = (entry.get("snapshot_before") or {}).get("turn")
        turn_immediate = (immediate or {}).get("turn")
        status_immediate = (immediate or {}).get("session_status")
        entry["turn_after"] = turn_immediate
        # 三项同时成立才算恢复成功；缺快照、状态不可运行、轮次越界任一即 False。
        has_snapshot = immediate is not None and bool(immediate)
        status_ok = status_immediate in RESUMABLE_SESSION_STATUSES
        turn_ok = (turn_before is not None and turn_immediate is not None
                   and turn_before <= turn_immediate <= turn_before + 1)
        entry["recovery_ok"] = bool(has_snapshot and status_ok and turn_ok)
        entry["recovery_checks"] = {
            "has_immediate_snapshot": has_snapshot,
            "immediate_status": status_immediate,
            "status_resumable": status_ok,
            "turn_before": turn_before,
            "turn_immediate": turn_immediate,
            "turn_in_range": turn_ok,
        }

    # 单轮耗时：done.json 的 turn 与总 wall time
    done_path = run_dir / "done.json"
    per_round_ms: float | None = None
    tx_per_round: float | None = None
    completed_turns = 0
    if done_path.exists():
        done = json.loads(done_path.read_text(encoding="utf-8"))
        completed_turns = int(done.get("turn") or 0)
        if completed_turns > 0:
            per_round_ms = elapsed * 1000 / completed_turns
            tx_total = sum((done.get("tx_counts") or {}).values())
            tx_per_round = tx_total / completed_turns

    evidence = collect_evidence(run_dir, args.session_id, args.db_name, plan,
                                crash_log, elapsed, per_round_ms, tx_per_round,
                                args.rounds)
    evidence["meta"]["blocked_reason"] = blocked_reason or None
    evidence["meta"]["restart_count"] = restart_count
    evidence["meta"]["observation_only"] = bool(args.observation_only)
    if args.observation_only:
        evidence["meta"]["observation_note"] = (
            "补充观察：崩溃点为单一类别，四类分布未满足，不构成 C2/C3 通过；"
            "仅采集长程不变量 C1/C5/C6/C8/C9/C10/C13。")

    latencies = [c["restart_latency_seconds"] for c in crash_log
                 if c["restart_latency_seconds"] is not None]
    restart_seconds = (sum(latencies) / len(latencies)) if latencies else None
    evidence["estimate"] = estimate_soak(
        per_round_ms or 0.0, restart_seconds) if per_round_ms is not None else None

    (run_dir / "evidence.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    (run_dir / "crashes.jsonl").write_text(
        "\n".join(json.dumps(c, ensure_ascii=False) for c in crash_log) + "\n",
        encoding="utf-8")

    print(json.dumps({"mode": args.mode, "rounds": args.rounds,
                      "crashes": len(plan), "completed_turns": completed_turns,
                      "blocked": bool(blocked_reason),
                      "evidence": str(run_dir / "evidence.json")},
                     ensure_ascii=False, indent=2))
    return 0 if not blocked_reason else 5


def main(argv: Sequence[str] | None = None) -> int:
    return run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
