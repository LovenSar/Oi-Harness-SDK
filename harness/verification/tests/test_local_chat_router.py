from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "harness" / "tools"))

import local_chat_router  # noqa: E402


def _make_board(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE challenges (
          code TEXT PRIMARY KEY, difficulty TEXT, points INTEGER,
          flag_count INTEGER, correct_flags INTEGER, status TEXT,
          container_status TEXT, container_addr_json TEXT,
          assigned_worker TEXT, lease_id TEXT, updated_at REAL,
          description TEXT);
        CREATE TABLE leases (
          lease_id TEXT PRIMARY KEY, challenge_code TEXT, worker_id TEXT,
          acquired_at REAL, expires_at REAL, status TEXT);
        CREATE TABLE events (
          seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT,
          payload_json TEXT, created_at REAL);
        """)
    con.execute(
        "INSERT INTO challenges VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("C1", "easy", 100, 1, 0, "leased", "available",
         json.dumps(["nc 127.0.0.1 1001"]), "worker-1", "l1", 1.0, ""))
    con.execute("INSERT INTO leases VALUES (?,?,?,?,?,?)",
                ("l1", "C1", "worker-1", 1.0, 100.0, "active"))
    con.execute("INSERT INTO events(kind,payload_json,created_at) VALUES (?,?,?)",
                ("worker_started", json.dumps({"challenge_code": "C1"}), 2.0))
    con.commit()
    con.close()


def test_router_console_projects_status_and_board(monkeypatch, tmp_path):
    status = tmp_path / "router_status.json"
    db = tmp_path / "router.sqlite3"
    _make_board(db)
    status.write_text(json.dumps({
        "schema": 1, "pid": 123, "updated_ts": time.time() - 100,
        "active_slots": 3, "max_workers": 5, "active_leases": 1,
        "workers": [{"worker_id": "worker-1", "state": "running"}],
        "metrics": {"solved": 1},
    }), encoding="utf-8")
    monkeypatch.setenv("CTF_ROUTER_STATUS", str(status))
    monkeypatch.setenv("CTF_ROUTER_DB", str(db))

    payload = local_chat_router.snapshot()
    assert payload["status"]["running"] is False  # far-future timestamp is stale
    assert payload["board"]["available"] is True
    assert payload["board"]["challenges"][0]["code"] == "C1"
    assert payload["board"]["challenges"][0]["container_addr"] == ["nc 127.0.0.1 1001"]
    assert payload["board"]["leases"][0]["worker_id"] == "worker-1"
    assert payload["board"]["events"][0]["kind"] == "worker_started"


def test_router_console_reports_missing_files(monkeypatch, tmp_path):
    monkeypatch.setenv("CTF_ROUTER_STATUS", str(tmp_path / "missing.json"))
    monkeypatch.setenv("CTF_ROUTER_DB", str(tmp_path / "missing.sqlite3"))
    payload = local_chat_router.snapshot()
    assert payload["status"]["running"] is False
    assert payload["status"]["reason"] == "router_status_missing"
    assert payload["board"]["available"] is False


def test_platform_config_and_worker_command(monkeypatch, tmp_path):
    monkeypatch.delenv("BENCHMARK_BASE_URL", raising=False)
    monkeypatch.delenv("BENCHMARK_TOKEN", raising=False)
    monkeypatch.delenv("CTFY_PLATFORM_URL", raising=False)
    monkeypatch.delenv("CTFY_TOKEN", raising=False)
    monkeypatch.delenv("CTFY_COMPETITION_ID", raising=False)
    assert local_chat_router.platform_config() == {}
    monkeypatch.setenv("BENCHMARK_BASE_URL", "https://bench.example")
    monkeypatch.setenv("BENCHMARK_TOKEN", "token")
    monkeypatch.setenv("CTF_ROUTER_STATUS", str(tmp_path / "missing.json"))
    config = local_chat_router.platform_config()
    assert config["style"] == "legacy"
    worker_command = local_chat_router.worker_command()
    worker_path = local_chat_router.ROOT / "harness" / "tools" / "ctf_worker_main.py"
    assert worker_path.is_file()
    assert str(worker_path) in worker_command
    assert "{challenge_code}" in worker_command
    monkeypatch.delenv("BENCHMARK_BASE_URL", raising=False)
    monkeypatch.delenv("BENCHMARK_TOKEN", raising=False)
    result = local_chat_router.launch([])
    assert result["ok"] is False
    assert result["reason"] == "platform_not_configured"


@pytest.mark.parametrize("workers", [-1, 65, True])
def test_launch_rejects_invalid_worker_counts_before_platform_checks(workers):
    with pytest.raises(ValueError, match="workers"):
        local_chat_router.launch([], workers=workers)


@pytest.mark.parametrize("limit", [-1, 4, 1.5, True])
def test_launch_rejects_invalid_multiflag_limit_before_status_checks(
        monkeypatch, limit):
    monkeypatch.setattr(
        local_chat_router, "read_status",
        lambda: pytest.fail("status must not be read for an invalid limit"))
    with pytest.raises(ValueError, match="max_multiflag_leases"):
        local_chat_router.launch(
            [], active_slots=3, max_multiflag_leases=limit)


def test_launch_environment_can_disable_priority_fill_override(
        monkeypatch, tmp_path):
    status = tmp_path / "router_status.json"
    monkeypatch.setenv("CTF_ROUTER_STATUS", str(status))
    monkeypatch.setenv("CTF_ROUTER_DB", str(tmp_path / "router.sqlite3"))
    monkeypatch.setenv("CTF_ROUTER_WORK_ROOT", str(tmp_path / "work"))
    monkeypatch.setenv("CTFY_PLATFORM_URL", "https://ctfy.example")
    monkeypatch.setenv("CTFY_TOKEN", "token")
    monkeypatch.setenv("CTFY_COMPETITION_ID", "comp")
    monkeypatch.setenv("CTF_ROUTER_PRIORITY_FILL", "1")
    document = tmp_path / "platform.md"
    document.write_text("platform API documentation\n", encoding="utf-8")
    monkeypatch.setenv("CTF_PLATFORM_DOC", str(document))
    captured = {}

    class FakeProcess:
        pid = 4321

    def fake_popen(argv, **kwargs):
        captured["argv"] = list(argv)
        captured["env"] = kwargs["env"]
        return FakeProcess()

    clock = [0.0]
    monkeypatch.setattr(local_chat_router.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(local_chat_router.time, "time", lambda: clock[0])
    monkeypatch.setattr(
        local_chat_router.time, "sleep",
        lambda seconds: clock.__setitem__(0, clock[0] + float(seconds) + 1))

    result = local_chat_router.launch([])

    assert result["ok"] is True
    assert captured["env"]["CTF_ROUTER_PRIORITY_FILL"] == "0"
    spec = json.loads(
        (tmp_path / "router_watchdog_spec.json").read_text(encoding="utf-8"))
    assert "--priority-fill" not in spec["argv"]


def test_router_worker_detail_projects_conversation_and_logs(monkeypatch, tmp_path):
    status = tmp_path / "router_status.json"
    db = tmp_path / "router.sqlite3"
    work = tmp_path / "work" / "C1"
    work.mkdir(parents=True)
    (work / "worker.log").write_text("tool log\n", encoding="utf-8")
    (work / "notes.md").write_text("confirmed evidence\n", encoding="utf-8")
    (work / "ledger.md").write_text("ledger line\n", encoding="utf-8")
    runtime = sqlite3.connect(work / "runtime.sqlite3")
    runtime.execute("CREATE TABLE messages (ordinal INTEGER, source TEXT, "
                    "message_json TEXT)")
    runtime.execute("INSERT INTO messages VALUES (0, 'model', ?)",
                    (json.dumps({"role": "assistant", "content": "hello"}),))
    runtime.commit()
    runtime.close()
    _make_board(db)
    status.write_text(json.dumps({
        "schema": 1, "pid": 123, "updated_ts": time.time(),
        "workers": [{
            "worker_id": "worker-1", "state": "running", "mode": "solve",
            "challenge_code": "C1", "work_dir": str(work), "pid": 123,
        }],
        "challenges": [],
    }), encoding="utf-8")
    monkeypatch.setenv("CTF_ROUTER_STATUS", str(status))
    monkeypatch.setenv("CTF_ROUTER_DB", str(db))
    monkeypatch.setattr(local_chat_router, "ROOT", tmp_path)

    detail = local_chat_router.worker_detail("worker-1", "C1")
    assert detail["available"] is True
    assert detail["conversation"][0]["content"] == "hello"
    assert "tool log" in detail["worker_log"]
    assert "confirmed evidence" in detail["notes"]
    assert any(item["kind"] == "worker_started"
               for item in detail["related_events"])

    external = local_chat_router.external_context()
    assert external["count"] == 1
    assert "confirmed evidence" in external["sections"][0]["notes"]
    assert "ledger line" in external["sections"][0]["ledger"]


def test_reserve_rows_recover_last_real_worker_from_router_events(
        monkeypatch, tmp_path):
    status = tmp_path / "router_status.json"
    db = tmp_path / "router.sqlite3"
    _make_board(db)
    work = tmp_path / "work" / "scouts" / "C2" / "worker-2"
    work.mkdir(parents=True)
    (work / "worker.log").write_text("historical worker log\n",
                                     encoding="utf-8")
    runtime = sqlite3.connect(work / "runtime.sqlite3")
    runtime.execute(
        "CREATE TABLE messages (ordinal INTEGER, source TEXT, message_json TEXT)")
    runtime.execute(
        "INSERT INTO messages VALUES (0, 'model', ?)",
        (json.dumps({"role": "assistant", "content": "last worker reply"}),))
    runtime.commit()
    runtime.close()
    con = sqlite3.connect(db)
    for kind, payload, created_at in (
        ("worker_started", {
            "worker_id": "worker-2", "challenge_code": "C1",
            "mode": "scout", "intent_id": "scout:old",
            "work_dir": str(tmp_path / "work" / "old")}, 10.0),
        ("worker_stopped", {
            "worker_id": "worker-2", "challenge_code": "C1",
            "reason": "handoff"}, 20.0),
        ("worker_started", {
            "worker_id": "worker-2", "challenge_code": "C2",
            "mode": "scout", "intent_id": "scout:worker-2:C2",
            "work_dir": str(work), "hypothesis": "check the second route"}, 30.0),
        ("worker_report", {
            "worker_id": "worker-2", "challenge_code": "C2",
            "intent_id": "scout:worker-2:C2", "context_tokens": 777}, 35.0),
        ("worker_stopped", {
            "worker_id": "worker-2", "challenge_code": "C2",
            "reason": "task_finished"}, 42.0),
    ):
        con.execute(
            "INSERT INTO events(kind,payload_json,created_at) VALUES (?,?,?)",
            (kind, json.dumps(payload), created_at))
    con.commit()
    con.close()
    status.write_text(json.dumps({
        "schema": 1, "pid": 123, "updated_ts": time.time(),
        "db": str(db), "max_workers": 2,
        "task_finished": True, "active_workers": 0,
        "workers": [
            {"worker_id": "worker-1", "state": "reserve", "mode": "reserve",
             "challenge_code": "", "work_dir": "", "elapsed_seconds": 0.0,
             "context_tokens": 0, "alive": False, "pid": None},
            {"worker_id": "worker-2", "state": "reserve", "mode": "reserve",
             "challenge_code": "", "work_dir": "", "elapsed_seconds": 0.0,
             "context_tokens": 0, "alive": False, "pid": None},
        ],
    }), encoding="utf-8")
    monkeypatch.setenv("CTF_ROUTER_STATUS", str(status))
    monkeypatch.setenv("CTF_ROUTER_DB", str(db))
    monkeypatch.setattr(local_chat_router, "ROOT", tmp_path)

    rows = local_chat_router.read_status()["workers"]
    unused, recovered = rows
    assert unused["state"] == "reserve"
    assert recovered["state"] == "stopped"
    assert recovered["mode"] == "scout"
    assert recovered["challenge_code"] == "C2"
    assert recovered["intent_id"] == "scout:worker-2:C2"
    assert recovered["work_dir"] == str(work)
    assert recovered["stop_reason"] == "task_finished"
    assert recovered["elapsed_seconds"] == 12.0
    assert recovered["context_tokens"] == 777
    assert recovered["alive"] is False
    assert recovered["pid"] is None
    assert recovered["summary"]["hypothesis"] == "check the second route"

    detail = local_chat_router.worker_detail("worker-2")
    assert detail["available"] is True
    assert detail["conversation"][0]["content"] == "last worker reply"
    assert "historical worker log" in detail["worker_log"]


def test_historical_worker_backfill_does_not_touch_active_or_mixed_status(
        monkeypatch, tmp_path):
    status = tmp_path / "router_status.json"
    db = tmp_path / "router.sqlite3"
    _make_board(db)
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO events(kind,payload_json,created_at) VALUES (?,?,?)",
        ("worker_started", json.dumps({
            "worker_id": "worker-2", "challenge_code": "OLD",
            "mode": "scout", "intent_id": "scout:old",
            "work_dir": str(tmp_path / "work" / "old")}), 10.0))
    con.execute(
        "INSERT INTO events(kind,payload_json,created_at) VALUES (?,?,?)",
        ("worker_stopped", json.dumps({
            "worker_id": "worker-2", "reason": "task_finished"}), 20.0))
    con.commit()
    con.close()
    monkeypatch.setenv("CTF_ROUTER_STATUS", str(status))
    monkeypatch.setenv("CTF_ROUTER_DB", str(db))
    monkeypatch.setattr(local_chat_router, "ROOT", tmp_path)

    active = {
        "schema": 1, "pid": 456, "updated_ts": time.time(),
        "task_finished": False, "stopped": False, "halted": "",
        "active_workers": 1,
        "workers": [
            {"worker_id": "worker-1", "state": "running", "mode": "solve",
             "challenge_code": "NEW", "work_dir": str(tmp_path / "work" / "new"),
             "alive": True, "pid": 999},
            {"worker_id": "worker-2", "state": "reserve", "mode": "reserve",
             "challenge_code": "", "work_dir": "", "alive": False, "pid": None},
        ],
    }
    status.write_text(json.dumps(active), encoding="utf-8")
    workers = local_chat_router.read_status()["workers"]
    assert workers[1]["state"] == "reserve"
    assert workers[1]["work_dir"] == ""

    active["updated_ts"] = time.time() - 3600
    active["task_finished"] = True
    status.write_text(json.dumps(active), encoding="utf-8")
    workers = local_chat_router.read_status()["workers"]
    assert workers[1]["state"] == "reserve"
    assert workers[1]["work_dir"] == ""


def test_stopped_event_overrides_stale_running_status_and_bounds_summary(
        monkeypatch, tmp_path):
    status = tmp_path / "router_status.json"
    db = tmp_path / "router.sqlite3"
    _make_board(db)
    work = tmp_path / "work" / "stale-run"
    con = sqlite3.connect(db)
    for kind, payload, created_at in (
        ("worker_started", {
            "worker_id": "worker-1", "challenge_code": "C1",
            "mode": "scout", "intent_id": "scout:stale",
            "work_dir": str(work)}, 10.0),
        ("worker_report", {
            "worker_id": "worker-1", "challenge_code": "C1",
            "context_tokens": 456}, 15.0),
        ("worker_stopped", {
            "worker_id": "worker-1", "challenge_code": "C1",
            "reason": "task_finished", "work_seconds": 9.5}, 22.0),
    ):
        con.execute(
            "INSERT INTO events(kind,payload_json,created_at) VALUES (?,?,?)",
            (kind, json.dumps(payload), created_at))
    con.commit()
    con.close()
    status.write_text(json.dumps({
        "schema": 1, "pid": 123, "updated_ts": time.time(),
        "db": str(db), "max_workers": 1,
        "task_finished": False, "active_workers": 1,
        "workers": [{
            "worker_id": "worker-1", "state": "running", "mode": "solve",
            "challenge_code": "OLD", "intent_id": "stale",
            "work_dir": str(tmp_path / "work" / "old"),
            "context_tokens": 1, "pid": 999, "alive": True,
            "work_seconds": 99.0,
            "summary": {
                "commands": ["x" * 100_000],
                "last_summary": "y" * 100_000,
            },
        }],
    }), encoding="utf-8")
    monkeypatch.setenv("CTF_ROUTER_STATUS", str(status))
    monkeypatch.setenv("CTF_ROUTER_DB", str(db))

    payload = local_chat_router.read_status()
    worker = payload["workers"][0]

    assert payload["running"] is True
    assert worker["state"] == "stopped"
    assert worker["mode"] == "scout"
    assert worker["challenge_code"] == "C1"
    assert worker["intent_id"] == "scout:stale"
    assert worker["work_dir"] == str(work)
    assert worker["elapsed_seconds"] == 12.0
    assert worker["work_seconds"] == 9.5
    assert worker["context_tokens"] == 456
    assert worker["alive"] is False and worker["pid"] is None
    assert len(json.dumps(
        worker["summary"], ensure_ascii=False).encode("utf-8")) <= 32768


def test_legacy_reserve_backfill_requires_matching_status_db(
        monkeypatch, tmp_path):
    status = tmp_path / "router_status.json"
    db = tmp_path / "router.sqlite3"
    other_db = tmp_path / "other.sqlite3"
    _make_board(db)
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO events(kind,payload_json,created_at) VALUES (?,?,?)",
        ("worker_started", json.dumps({
            "worker_id": "worker-2", "challenge_code": "C2",
            "mode": "scout", "intent_id": "scout:foreign",
            "work_dir": str(tmp_path / "work" / "foreign")}), 10.0))
    con.execute(
        "INSERT INTO events(kind,payload_json,created_at) VALUES (?,?,?)",
        ("worker_stopped", json.dumps({
            "worker_id": "worker-2", "reason": "task_finished"}), 20.0))
    con.commit()
    con.close()
    status.write_text(json.dumps({
        "schema": 1, "pid": 123, "updated_ts": time.time(),
        "db": str(other_db), "max_workers": 2,
        "task_finished": True, "active_workers": 0,
        "workers": [
            {"worker_id": "worker-1", "state": "reserve", "mode": "reserve",
             "work_dir": "", "alive": False, "pid": None},
            {"worker_id": "worker-1", "state": "reserve", "mode": "reserve",
             "work_dir": "", "alive": False, "pid": None},
            {"worker_id": "worker-2", "state": "reserve", "mode": "reserve",
             "work_dir": "", "alive": False, "pid": None},
            {"worker_id": "worker-2", "state": "reserve", "mode": "reserve",
             "work_dir": "", "alive": False, "pid": None},
            {"worker_id": "worker-99", "state": "reserve", "mode": "reserve",
             "work_dir": "", "alive": False, "pid": None},
        ],
    }), encoding="utf-8")
    monkeypatch.setenv("CTF_ROUTER_STATUS", str(status))
    monkeypatch.setenv("CTF_ROUTER_DB", str(db))

    rows = local_chat_router.read_status()["workers"]
    assert [row["worker_id"] for row in rows] == ["worker-1", "worker-2"]
    assert len({row["worker_id"] for row in rows}) == len(rows) == 2
    assert all(row["state"] == "reserve" for row in rows)
    assert all(row["work_dir"] == "" for row in rows)


def test_status_rows_deduplicate_when_worker_limit_is_missing(
        monkeypatch, tmp_path):
    status = tmp_path / "router_status.json"
    db = tmp_path / "router.sqlite3"
    _make_board(db)
    reserve = {
        "state": "reserve", "mode": "reserve", "work_dir": "",
        "alive": False, "pid": None,
    }
    status.write_text(json.dumps({
        "schema": 1, "updated_ts": time.time(), "db": str(db),
        "workers": [
            {"worker_id": "worker-1", **reserve},
            {"worker_id": "worker-1", **reserve},
            {"worker_id": "worker-99", **reserve},
        ],
    }), encoding="utf-8")
    monkeypatch.setenv("CTF_ROUTER_STATUS", str(status))
    monkeypatch.setenv("CTF_ROUTER_DB", str(db))

    rows = local_chat_router.read_status()["workers"]

    assert [row["worker_id"] for row in rows] == ["worker-1"]
    assert rows[0]["state"] == "reserve"


def test_legacy_reserve_backfill_is_bounded_to_unique_legal_slots(
        monkeypatch, tmp_path):
    status = tmp_path / "router_status.json"
    db = tmp_path / "router.sqlite3"
    _make_board(db)
    con = sqlite3.connect(db)
    for kind, payload, created_at in (
        ("worker_started", {
            "worker_id": "worker-2", "challenge_code": "C2",
            "mode": "scout", "intent_id": "scout:worker-2",
            "work_dir": str(tmp_path / "work" / "worker-2")}, 10.0),
        ("worker_stopped", {
            "worker_id": "worker-2", "reason": "task_finished"}, 20.0),
    ):
        con.execute(
            "INSERT INTO events(kind,payload_json,created_at) VALUES (?,?,?)",
            (kind, json.dumps(payload), created_at))
    con.commit()
    con.close()
    reserve = {
        "state": "reserve", "mode": "reserve", "work_dir": "",
        "alive": False, "pid": None,
    }
    status.write_text(json.dumps({
        "schema": 1, "pid": 123, "updated_ts": time.time(),
        "db": str(db), "max_workers": 2,
        "task_finished": True, "active_workers": 0,
        "workers": [
            {"worker_id": "worker-1", **reserve},
            {"worker_id": "worker-1", **reserve},
            {"worker_id": "worker-2", **reserve},
            {"worker_id": "worker-2", **reserve},
            {"worker_id": "worker-99", **reserve},
        ],
    }), encoding="utf-8")
    monkeypatch.setenv("CTF_ROUTER_STATUS", str(status))
    monkeypatch.setenv("CTF_ROUTER_DB", str(db))

    rows = local_chat_router.read_status()["workers"]

    assert [row["worker_id"] for row in rows] == ["worker-1", "worker-2"]
    assert len({row["worker_id"] for row in rows}) == len(rows) == 2
    assert rows[0]["state"] == "reserve"
    assert rows[1]["state"] == "stopped"
    assert rows[1]["work_dir"] == str(tmp_path / "work" / "worker-2")


@pytest.mark.parametrize(
    "updated_ts", [10**400, float("nan"), float("inf")])
def test_corrupt_updated_timestamp_does_not_raise(
        monkeypatch, tmp_path, updated_ts):
    status = tmp_path / "router_status.json"
    status.write_text(
        json.dumps({"schema": 1, "updated_ts": updated_ts, "workers": []}),
        encoding="utf-8")
    monkeypatch.setenv("CTF_ROUTER_STATUS", str(status))

    payload = local_chat_router.read_status()

    assert payload["running"] is False
    assert payload["age_seconds"] is None
    assert payload["reason"] == "router_status_stale"


def test_page_has_router_tab():
    from harness.tools.local_chat_page import PAGE
    assert 'data-view="router"' in PAGE
    assert 'id="routerView"' in PAGE
    assert "routerBoardBody" in PAGE
    assert "routerWorkerDetail" in PAGE
    assert "routerConversation" in PAGE
    assert "CTF Mode" in PAGE
    assert "routerExternal" in PAGE
    assert "routerDependencies" in PAGE
    assert 'id="routerThinkStream"' in PAGE
    assert 'id="workerThinkStream"' in PAGE
    assert 'id="ctfTraceSource"' in PAGE
    assert 'id="ctfTraceBody"' in PAGE
    assert 'id="ctfTraceBars"' in PAGE
    assert 'id="ctfTraceDetail"' in PAGE
    assert "轨迹流" in PAGE


def test_worker_slots_sit_in_the_ctf_header():
    from harness.tools.local_chat_page import PAGE
    header = PAGE.split('<header class="ctf-header">', 1)[1].split("</header>", 1)[0]
    assert 'id="routerWorkers"' in header
    assert PAGE.count('id="routerWorkers"') == 1
    assert 'id="ctfTraceWorker"' not in PAGE


def test_the_commander_stream_floats_in_the_chat_rail():
    from harness.tools.local_chat_page import PAGE
    rail = PAGE.split('<aside class="rail">', 1)[1].split("</aside>", 1)[0]
    router_view = PAGE.split('<section id="routerView"', 1)[1]
    assert 'id="routerThinkStream"' in rail
    assert 'id="routerThinkState"' in rail
    assert 'id="railDivider"' in rail
    assert "指挥官思考流" in rail
    # The worker stream belongs to the CTF Mode view.
    assert 'id="workerThinkStream"' in router_view
    assert 'id="workerThinkStream"' not in rail
    assert PAGE.count('id="routerThinkStream"') == 1


def test_only_the_worker_stream_waits_for_the_ctf_mode_view():
    from harness.tools.local_chat_page import CTF_THINK_JS
    poll = CTF_THINK_JS.split("async function ctfThinkPoll()", 1)[1]
    poll = poll.split("function startCtfThink", 1)[0]
    assert "ctfThinkPollRouter()" in poll
    assert "ctfThinkPollWorker()" in poll
    # The commander stream is in the rail, so it is read in every view.
    assert poll.index("ctfThinkPollRouter()") < poll.index('currentView === "router"')


def test_the_rail_divider_resizes_the_commander_stream():
    from harness.tools.local_chat_page import PAGE, PAGE_JS
    rail = PAGE.split('<aside class="rail">', 1)[1].split("</aside>", 1)[0]
    assert 'class="rail-divider"' in rail
    assert 'class="rail-think' in rail
    assert "#railDivider" in PAGE_JS
    assert "row-resize" in PAGE


def test_the_external_panel_scrolls_instead_of_clipping():
    from harness.tools.local_chat_page import PAGE
    body = PAGE.split(".ctf-external-body { flex", 1)[1].split("}", 1)[0]
    assert "overflow-y: auto" in body
    # Sharing the height equally squeezed every note into a clipped box: the
    # content stayed 1161px tall inside a 94px frame and could not be reached.
    details = PAGE.split(".ctf-external-body details {", 1)[1].split("}", 1)[0]
    assert "flex: 0 0 auto" in details
    assert "overflow: visible" in details
    pre = PAGE.split(".ctf-external-body pre {", 1)[1].split("}", 1)[0]
    assert "max-height: 38vh" in pre
    assert "overflow: auto" in pre


def test_decision_sidebar_blocks_are_removed():
    from harness.tools.local_chat_page import PAGE
    assert 'id="routerSidebar"' not in PAGE
    assert 'id="routerThought"' not in PAGE
    assert 'id="routerSidebarEvents"' not in PAGE
    assert 'id="routerDecisionModal"' not in PAGE


def test_solved_metric_uses_the_board_total_not_the_process_counter():
    from harness.tools.local_chat_page import ROUTER_JS
    assert 'routerMetric("题板已解", routerText((status.counts || {}).solved' \
        in ROUTER_JS
    assert 'routerMetric("本轮验证", routerText((status.metrics || {}).solved' \
        in ROUTER_JS


def test_router_metrics_move_into_the_top_bar():
    from harness.tools.local_chat_page import PAGE
    header = PAGE.split('<header class="topbar">', 1)[1].split("</header>", 1)[0]
    assert 'id="routerMetrics"' in header
    assert 'id="topMetrics"' in header
    assert 'class="router-metrics top-metrics-set" hidden' in header
    ctf = PAGE.split('<section id="routerView"', 1)[1]
    assert 'id="routerMetrics"' not in ctf
def test_ctf_mode_tab_is_pinned_to_the_right_of_the_header():
    from harness.tools.local_chat_page import PAGE
    header = PAGE.split('<header class="topbar">', 1)[1].split("</header>", 1)[0]
    assert 'class="view-tabs view-tabs-right"' in header
    right = header.split('class="view-tabs view-tabs-right"', 1)[1]
    assert 'data-view="router"' in right
    assert header.index('class="top-metrics"') < header.index("view-tabs-right")
    assert PAGE.count('data-view="router"') == 1


def test_trace_tab_lives_inside_the_chat_view():
    from harness.tools.local_chat_page import PAGE
    chat = PAGE.split('<section id="chatView"', 1)[1].split('<section id="routerView"', 1)[0]
    assert 'data-chat-view="chat"' in chat
    assert 'data-chat-view="trace"' in chat
    assert chat.index('id="chatPanel"') < chat.index('id="traceView"')
    assert PAGE.count('id="traceView"') == 1
    header = PAGE.split('<header class="topbar">', 1)[1].split("</header>", 1)[0]
    assert 'data-view="trace"' not in header


def test_the_chat_rail_holds_the_sessions_and_the_composer():
    from harness.tools.local_chat_page import PAGE
    assert '指挥官思考' in PAGE
    assert 'Worker 思考' in PAGE
    assert PAGE.count('id="routerThinkStream"') == 1
    assert PAGE.count('id="workerThinkStream"') == 1
    rail = PAGE.split('<aside class="rail">', 1)[1].split('</aside>', 1)[0]
    assert 'id="form"' in rail
    assert 'id="sessions"' in rail
    assert PAGE.index('id="form"') < PAGE.index('class="workspace"')
    rail_css = PAGE.split('.rail {', 1)[1].split('}', 1)[0]
    assert 'width: 20%' in rail_css
    stream = PAGE.split('\n  .ctf-think-stream {', 1)[1].split('}', 1)[0]
    assert 'overflow-y: auto' in stream
    assert 'max-height: 30vh' in stream


def test_think_pages_stream_router_and_worker_thoughts(monkeypatch, tmp_path):
    status = tmp_path / "router_status.json"
    db = tmp_path / "router.sqlite3"
    work = tmp_path / "work" / "C1"
    work.mkdir(parents=True)
    runtime = sqlite3.connect(work / "runtime.sqlite3")
    runtime.executescript(
        "CREATE TABLE sessions (id TEXT, updated_at REAL);"
        "CREATE TABLE events (session_id TEXT, sequence INTEGER, run_id TEXT, "
        "turn_id TEXT, kind TEXT, payload_json TEXT, created_at REAL, "
        "PRIMARY KEY(session_id, sequence));"
        "CREATE TABLE messages (session_id TEXT, ordinal INTEGER, run_id TEXT, "
        "source TEXT, message_json TEXT, created_at REAL, "
        "PRIMARY KEY(session_id, ordinal));")
    runtime.execute("INSERT INTO sessions VALUES ('s1', 2.0)")
    runtime.execute(
        "INSERT INTO events VALUES ('s1', 1, 'r1', 't1', 'model_started', ?, 1.0)",
        (json.dumps({"turn": 1}),))
    runtime.execute(
        "INSERT INTO messages VALUES ('s1', 1, 'r1', 'model', ?, 1.5)",
        (json.dumps({"role": "assistant",
                    "content": "先看目录\n\nDSML calls ..."}),))
    runtime.execute(
        "INSERT INTO messages VALUES ('s1', 2, 'r1', 'tool_result', ?, 2.0)",
        (json.dumps({"role": "tool", "content": "ls"}),))
    runtime.commit()
    runtime.close()
    _make_board(db)
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO events(kind,payload_json,created_at) VALUES (?,?,?)",
        ("commander_requested",
         json.dumps({"model": "m1", "challenge_codes": ["C1"]}), 3.0))
    con.execute(
        "INSERT INTO events(kind,payload_json,created_at) VALUES (?,?,?)",
        ("router_decision",
         json.dumps({"challenge_code": "C1", "action": "continue",
                     "reason": "within_budget", "source": "rules"}), 3.5))
    con.execute(
        "INSERT INTO events(kind,payload_json,created_at) VALUES (?,?,?)",
        ("router_commander",
         json.dumps({"thought": "先侦察", "reasoning": "理由", "decisions": []}), 4.0))
    con.commit()
    con.close()
    status.write_text(json.dumps({
        "schema": 1, "pid": 1, "updated_ts": time.time(),
        "workers": [{"worker_id": "worker-1", "state": "running",
                     "mode": "solve", "challenge_code": "C1",
                     "work_dir": str(work), "pid": 1}],
        "challenges": [],
    }), encoding="utf-8")
    monkeypatch.setenv("CTF_ROUTER_STATUS", str(status))
    monkeypatch.setenv("CTF_ROUTER_DB", str(db))
    monkeypatch.setattr(local_chat_router, "ROOT", tmp_path)

    router_page = local_chat_router.think_page(0, 10)
    assert router_page["available"] is True
    assert [entry["kind"] for entry in router_page["entries"]] == [
        "commander_requested", "router_commander"]
    assert router_page["entries"][1]["head"] == "先侦察"
    assert router_page["entries"][1]["text"] == "理由"
    assert router_page["streaming"] is False

    tail = local_chat_router.think_page(router_page["cursor"], 10)
    assert tail["entries"] == []

    worker_page = local_chat_router.worker_think_page("worker-1", 0, 10)
    assert worker_page["available"] is True
    assert [entry["text"] for entry in worker_page["entries"]] == ["先看目录"]
    assert worker_page["session_id"] == "s1"
    assert worker_page["streaming"] is True

    missing = local_chat_router.worker_think_page("worker-9", 0, 10)
    assert missing["available"] is False
    assert missing["reason"] == "worker_not_found"


def test_external_panel_is_height_capped_and_lets_each_note_grow():
    from harness.tools.local_chat_page import PAGE
    body = PAGE.split(".ctf-external-body { flex", 1)[1].split("}", 1)[0]
    assert "max-height: 64vh" in body
    assert "overflow-y: auto" in body
    # The sections used to share the height equally (flex: 1 1 0) and clip
    # their notes; they now size to their content and the panel scrolls.
    details = PAGE.split(".ctf-external-body details {", 1)[1].split("}", 1)[0]
    assert "flex: 0 0 auto" in details

def test_router_and_worker_trace_pages_share_one_envelope(monkeypatch, tmp_path):
    status = tmp_path / "router_status.json"
    db = tmp_path / "router.sqlite3"
    work = tmp_path / "work" / "C1"
    work.mkdir(parents=True)
    runtime = sqlite3.connect(work / "runtime.sqlite3")
    runtime.executescript(
        "CREATE TABLE sessions (id TEXT, updated_at REAL);"
        "CREATE TABLE events (session_id TEXT, sequence INTEGER, run_id TEXT, "
        "turn_id TEXT, kind TEXT, payload_json TEXT, created_at REAL, "
        "PRIMARY KEY(session_id, sequence));")
    runtime.execute("INSERT INTO sessions VALUES ('s1', 2.0)")
    runtime.execute(
        "INSERT INTO events VALUES ('s1', 1, 'r1', 't1', 'model_started', ?, 1.0)",
        (json.dumps({"turn": 1, "message_count": 3}),))
    runtime.execute(
        "INSERT INTO events VALUES ('s1', 2, 'r1', 't1', 'tool_started', ?, 2.0)",
        (json.dumps({"call_id": "c1", "name": "bash"}),))
    runtime.commit()
    runtime.close()
    _make_board(db)
    status.write_text(json.dumps({
        "schema": 1, "pid": 1, "updated_ts": time.time(),
        "workers": [{"worker_id": "worker-1", "state": "running",
                     "challenge_code": "C1", "work_dir": str(work)}],
        "challenges": [],
    }), encoding="utf-8")
    monkeypatch.setenv("CTF_ROUTER_STATUS", str(status))
    monkeypatch.setenv("CTF_ROUTER_DB", str(db))
    monkeypatch.setattr(local_chat_router, "ROOT", tmp_path)

    router_page = local_chat_router.trace_page(0, 10)
    assert router_page["available"] is True
    assert router_page["source"] == "router"
    assert router_page["events"][0]["type"] == "worker_started"

    worker_page = local_chat_router.worker_trace_page("worker-1", 0, 10)
    assert worker_page["available"] is True
    assert worker_page["source"] == "worker"
    assert worker_page["worker_id"] == "worker-1"
    assert [event["type"] for event in worker_page["events"]] == [
        "step/start", "tool/call"]
    assert worker_page["rows"][1]["kind"] == "tool"

    missing = local_chat_router.worker_trace_page("worker-9", 0, 10)
    assert missing["available"] is False
    assert missing["reason"] == "worker_not_found"


def test_worker_detail_aggregates_tool_and_latency_stats(monkeypatch, tmp_path):
    status = tmp_path / "router_status.json"
    db = tmp_path / "router.sqlite3"
    work = tmp_path / "work" / "C1"
    work.mkdir(parents=True)
    runtime = sqlite3.connect(work / "runtime.sqlite3")
    runtime.executescript(
        "CREATE TABLE runs (outcome_json TEXT);"
        "CREATE TABLE tool_invocations (name TEXT, arguments_json TEXT, "
        "result_json TEXT);"
        "CREATE TABLE events (kind TEXT, payload_json TEXT);")
    runtime.execute("INSERT INTO runs VALUES (?)", (json.dumps({
        "model_calls": 2, "tool_calls": 2, "input_tokens": 100,
        "output_tokens": 20, "compactions": 1}),))
    runtime.execute("INSERT INTO tool_invocations VALUES (?,?,?)",
                    ("bash", '{"command":"cat a"}', '{"error":"","output":"ok"}'))
    runtime.execute("INSERT INTO tool_invocations VALUES (?,?,?)",
                    ("bash", '{"command":"cat a"}',
                     '{"error":"Error: unexpected argument","output":""}'))
    runtime.execute("INSERT INTO events VALUES (?,?)", (
        "model_completed", json.dumps({"metrics": {"ttft_seconds": 1.5}}),))
    runtime.execute("INSERT INTO events VALUES (?,?)", (
        "model_started", json.dumps({"context_window_tokens": 262144,
                                     "estimated_request_tokens": 1234}),))
    runtime.commit()
    runtime.close()
    _make_board(db)
    status.write_text(json.dumps({
        "schema": 1, "pid": 1, "updated_ts": time.time(),
        "workers": [{"worker_id": "worker-1", "state": "running",
                     "mode": "solve", "challenge_code": "C1",
                     "work_dir": str(work), "pid": 1}],
        "challenges": [],
    }), encoding="utf-8")
    monkeypatch.setenv("CTF_ROUTER_STATUS", str(status))
    monkeypatch.setenv("CTF_ROUTER_DB", str(db))
    monkeypatch.setattr(local_chat_router, "ROOT", tmp_path)

    stats = local_chat_router.worker_detail("worker-1", "C1")["stats"]
    assert stats["attempts"] == 2
    assert stats["command_failures"] >= 1
    assert stats["retries"] == 1
    assert stats["input_tokens"] == 100
    assert stats["compressions"] == 1
    assert stats["ttft_seconds"] == 1.5
    assert stats["context_window_tokens"] == 262144
    assert stats["context_peak_tokens"] == 1234


@pytest.mark.parametrize("relative_document", [False, True])
@pytest.mark.parametrize("workers", [0, 12, 64])
def test_launch_archives_a_finished_status_before_watchdog_start(
        monkeypatch, tmp_path, relative_document, workers):
    status = tmp_path / "router_status.json"
    status.write_text(json.dumps({
        "schema": 1, "pid": 123, "updated_ts": time.time(),
        "stopped": True, "halted": "auth", "workers": [],
    }), encoding="utf-8")
    monkeypatch.setenv("CTF_ROUTER_STATUS", str(status))
    monkeypatch.setenv("CTF_ROUTER_DB", str(tmp_path / "router.sqlite3"))
    monkeypatch.setenv("CTF_ROUTER_WORK_ROOT", str(tmp_path / "work"))
    monkeypatch.setenv("CTFY_PLATFORM_URL", "https://ctfy.example")
    monkeypatch.setenv("CTFY_TOKEN", "token")
    monkeypatch.setenv("CTFY_COMPETITION_ID", "comp")
    document = tmp_path / "platform.md"
    document.write_text("platform API documentation\n", encoding="utf-8")
    if relative_document:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("CTF_PLATFORM_DOC", "platform.md")
    else:
        monkeypatch.setenv("CTF_PLATFORM_DOC", str(document))
    calls = []
    launch_environments = []

    class FakeProcess:
        pid = 4321

        def poll(self):
            return None

    def fake_popen(argv, **kwargs):
        calls.append(list(argv))
        launch_environments.append(kwargs["env"])
        return FakeProcess()

    clock = [0.0]
    monkeypatch.setattr(local_chat_router.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(local_chat_router.time, "time", lambda: clock[0])
    monkeypatch.setattr(
        local_chat_router.time, "sleep",
        lambda seconds: clock.__setitem__(0, clock[0] + float(seconds) + 1))

    result = local_chat_router.launch(
        [], workers=workers, active_slots=3, work_root=tmp_path / "work",
        max_multiflag_leases=3, priority_fill=True, keep_containers=True)

    assert result["ok"] is True
    assert result["watchdog_pid"] == 4321
    assert not status.exists()
    assert (tmp_path / "router_status.previous.json").exists()
    assert calls and "watchdog" in " ".join(calls[0])
    spec = json.loads(
        (tmp_path / "router_watchdog_spec.json").read_text(encoding="utf-8"))
    assert spec["status_path"] == str(status)
    assert spec["stale_seconds"] == local_chat_router.WATCHDOG_STALE_SECONDS
    worker_option = spec["argv"].index("--workers")
    assert spec["argv"][worker_option + 1] == str(workers)
    assert spec["argv"][spec["argv"].index("--max-multiflag-leases") + 1] == "3"
    assert "--priority-fill" in spec["argv"]
    assert "--keep-containers" in spec["argv"]
    assert launch_environments[0]["CTF_PLATFORM_DOC"] == str(document.resolve())
    assert launch_environments[0]["CTF_ROUTER_PRIORITY_FILL"] == "1"


@pytest.mark.parametrize("document_kind", ["missing", "nonexistent", "directory"])
def test_launch_rejects_missing_or_invalid_platform_document_without_starting(
        monkeypatch, tmp_path, document_kind):
    monkeypatch.setenv("CTF_ROUTER_STATUS", str(tmp_path / "router_status.json"))
    monkeypatch.setenv("CTF_ROUTER_DB", str(tmp_path / "router.sqlite3"))
    monkeypatch.setenv("CTF_ROUTER_WORK_ROOT", str(tmp_path / "work"))
    monkeypatch.setenv("CTFY_PLATFORM_URL", "https://ctfy.example")
    monkeypatch.setenv("CTFY_TOKEN", "token")
    monkeypatch.setenv("CTFY_COMPETITION_ID", "comp")
    if document_kind == "missing":
        monkeypatch.delenv("CTF_PLATFORM_DOC", raising=False)
    elif document_kind == "nonexistent":
        monkeypatch.setenv("CTF_PLATFORM_DOC", str(tmp_path / "missing.md"))
    else:
        document = tmp_path / "directory"
        document.mkdir()
        monkeypatch.setenv("CTF_PLATFORM_DOC", str(document))
    starts = []

    def fake_popen(*args, **kwargs):
        starts.append((args, kwargs))
        raise AssertionError("watchdog must not start without a readable document")

    monkeypatch.setattr(local_chat_router.subprocess, "Popen", fake_popen)

    result = local_chat_router.launch([])

    assert result == {"ok": False, "reason": "platform_document_not_configured"}
    assert starts == []


def test_a_worker_update_reads_as_a_sentence_not_telemetry(monkeypatch, tmp_path):
    db = tmp_path / "router.sqlite3"
    _make_board(db)
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO events(kind,payload_json,created_at) VALUES (?,?,?)",
        ("router_worker_message",
         json.dumps({"challenge_code": "AUTHORED-31FB487C",
                     "worker_id": "worker-3", "turn": 7, "tool_calls": 5,
                     "status": "max_turns",
                     "text": "turn=7 tools=5 status=max_turns "
                             "last=bash,bash_batch"}), 5.0))
    con.execute(
        "INSERT INTO events(kind,payload_json,created_at) VALUES (?,?,?)",
        ("router_worker_message",
         json.dumps({"challenge_code": "AUTHORED-6953BB87",
                     "worker_id": "worker-2", "turn": 2, "tool_calls": 1,
                     "status": "completed",
                     "text": "turn=2 tools=1 status=completed reply"}), 5.5))
    con.commit()
    con.close()
    monkeypatch.setenv("CTF_ROUTER_DB", str(db))

    entries = local_chat_router.think_page(0, 10)["entries"]
    tools_entry = entries[-2]["text"]
    reply_entry = entries[-1]["text"]

    assert "第 7 轮" in tools_entry
    assert "5 次工具" in tools_entry
    assert "已到轮次上限" in tools_entry
    assert "最后工具：bash、bash_batch" in tools_entry
    assert "turn=" not in tools_entry
    assert "本轮只回话，没有调用工具" in reply_entry


def test_related_events_skip_rule_level_continue(monkeypatch, tmp_path):
    db = tmp_path / "router.sqlite3"
    _make_board(db)
    con = sqlite3.connect(db)
    rows = [
        ("router_decision", {"challenge_code": "C1", "worker_id": "worker-1",
                             "action": "continue", "reason": "within_budget",
                             "source": "rules"}),
        ("router_decision", {"challenge_code": "C1", "worker_id": "worker-1",
                             "action": "continue", "reason": "inspect the parser",
                             "source": "model"}),
        ("router_decision", {"challenge_code": "C1", "worker_id": "worker-1",
                             "action": "handoff", "reason": "stagnated",
                             "source": "rules"}),
        ("router_worker_message", {"challenge_code": "C1",
                                   "worker_id": "worker-1",
                                   "text": "trying the parser"}),
    ]
    for kind, payload in rows:
        con.execute(
            "INSERT INTO events(kind,payload_json,created_at) VALUES (?,?,?)",
            (kind, json.dumps(payload), 5.0))
    con.commit()
    con.close()
    monkeypatch.setenv("CTF_ROUTER_DB", str(db))

    events = local_chat_router._related_events("C1", "worker-1")

    decisions = [item for item in events if item["kind"] == "router_decision"]
    assert [item["payload"]["action"] for item in decisions] == [
        "continue", "handoff"]
    assert decisions[0]["payload"]["source"] == "model"
    assert any(item["kind"] == "router_worker_message" for item in events)


def test_router_work_time_formats_seconds_minutes_and_hours(tmp_path):
    node = shutil.which("node")
    if node is None:
        return
    from harness.tools.local_chat_page import ROUTER_JS
    script = tmp_path / "router.js"
    script.write_text(ROUTER_JS, encoding="utf-8")
    harness = tmp_path / "harness.js"
    harness.write_text(
        """const fs = require('fs');
const vm = require('vm');
const context = vm.createContext({
  document: {querySelector: () => null},
  setInterval: () => 0, clearInterval: () => {},
  fetch: async () => ({ok: false}), console,
});
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), context);
const cases = [[0, '0 秒'], [45, '45 秒'], [90, '1 分 30 秒'],
  [600, '10 分'], [3720, '1 小时 2 分'], [7200, '2 小时']];
for (const [value, expected] of cases) {
  const actual = context.routerWorkTime(value);
  if (actual !== expected)
    throw new Error(value + ' -> ' + actual + ' expected ' + expected);
}
""",
        encoding="utf-8")
    result = subprocess.run([node, str(harness), str(script)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert '" · 累计 " + routerWorkTime(worker.work_seconds)' in ROUTER_JS
