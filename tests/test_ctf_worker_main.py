from __future__ import annotations

import json
import os
import socket
import sys
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import ctf_worker_main as worker  # noqa: E402


@pytest.fixture(autouse=True)
def _restore_environment():
    snapshot = dict(os.environ)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(snapshot)


def install_fake_champion(monkeypatch, *, result=None, error=None,
                          delay=0.0, on_run=None):
    module = types.ModuleType("champion_agent")
    module.calls = []
    module.environ = {}
    module.redact = lambda text: text

    def run_agent(task, cancel_event=None):
        module.calls.append(task)
        module.environ = dict(os.environ)
        if on_run is not None:
            on_run(module, task)
        if delay:
            time.sleep(delay)
        if error is not None:
            raise error
        return dict(result or {})

    module.run_agent = run_agent
    monkeypatch.setitem(sys.modules, "champion_agent", module)
    return module


def test_resolve_timeout_prefers_the_router_override():
    assert worker.resolve_timeout(None, {"budget_seconds": 300,
                                         "timeout_seconds": 1800}) == 1800.0
    assert worker.resolve_timeout(600, {"timeout_seconds": 1800}) == 600.0
    assert worker.resolve_timeout(None, {"budget_seconds": 300}) == 300.0


def write_task(work_dir: Path, **overrides):
    task = {
        "worker_id": "worker-1",
        "challenge_code": "web-1",
        "intent_id": "intent-1",
        "work_dir": str(work_dir),
        "container_addr": "nc 127.0.0.1 9001",
        "budget_seconds": 60,
        "hypothesis": "upload bypass",
        "technique": "web",
        "dossier": None,
        "fresh": True,
        "resume": False,
    }
    task.update(overrides)
    (work_dir / "task.json").write_text(
        json.dumps(task, ensure_ascii=False), encoding="utf-8")
    return task


def write_challenge(work_dir: Path, **overrides):
    challenge = {
        "code": "web-1",
        "name": "Upload Bypass",
        "category": "web",
        "description": "Bypass the upload filter.",
        "tags": ["php", "upload"],
        "flag_count": 1,
        "target_instance": "inst-42",
        "questions": [{"id": "flag", "prompt": "Submit the flag."}],
    }
    challenge.update(overrides)
    (work_dir / "challenge.json").write_text(
        json.dumps(challenge, ensure_ascii=False), encoding="utf-8")
    return challenge


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_success_writes_result_flags_and_evidence(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    write_task(work_dir)
    write_challenge(work_dir)

    for key in ("BENCHMARK_TOKEN", "CTFY_TOKEN", "CORTEX_AGENT_TOKEN",
                "CTFY_PLATFORM_URL", "CORTEX_AGENT_URL"):
        monkeypatch.setenv(key, "platform-secret")
    monkeypatch.setenv("LLM_API_KEY", "llm-key")
    monkeypatch.setenv("LLM_MODEL", "model-x")
    monkeypatch.setenv("CHAMPION_CONTEXT_WINDOW_TOKENS", "64000")
    monkeypatch.setattr(
        socket, "create_connection",
        lambda *args, **kwargs: pytest.fail("worker attempted network access"))

    def fake_bash(command, timeout=60, **kwargs):
        return "HTTP/1.1 200 OK\nFLAG{real_flag_123}\n"

    def on_run(module, _task):
        module.run_bash("curl -s http://target/flag")

    fake = install_fake_champion(
        monkeypatch,
        result={
            "answers": {"flag": "FLAG{real_flag_123}"},
            "solved": ["flag"],
            "fully_solved": True,
            "stop_reason": "done",
            "turns": 4,
            "model_calls": 4,
            "tool_calls_made": 3,
            "input_tokens": 1234,
        },
        on_run=on_run,
    )
    fake.run_bash = fake_bash

    exit_code = worker.main([
        "--work-dir", str(work_dir),
        "--worker-id", "worker-1",
        "--intent-id", "intent-1",
        "--timeout", "10",
    ])

    assert exit_code == 0
    result = read_json(work_dir / "result.json")
    flags = read_json(work_dir / "flags.json")
    assert result["status"] == "solved"
    assert result["context_tokens"] == 1234
    assert result["elapsed_seconds"] >= 0
    assert result["commands"] == ["curl -s http://target/flag"]
    assert flags == {"flags": result["flags"]}
    assert len(result["flags"]) == 1
    flag = result["flags"][0]
    assert flag["value"] == "FLAG{real_flag_123}"
    assert flag["question_id"] == "flag"
    assert flag["evidence_ref"] == "evidence/flag.txt"
    assert flag["source_call_id"]
    assert flag["evidence_ref"] in result["artifacts"]
    assert result["facts"][0]["evidence_ref"] == flag["evidence_ref"]

    evidence_path = work_dir / flag["evidence_ref"]
    assert evidence_path.is_file()
    evidence = evidence_path.read_text(encoding="utf-8")
    assert "FLAG{real_flag_123}" in evidence
    assert "curl -s http://target/flag" in evidence

    captured = fake.calls[0]
    assert captured["challenge"]["id"] == "web-1"
    assert captured["challenge"]["name"] == "Upload Bypass"
    assert captured["challenge"]["category"] == "web"
    assert captured["challenge"]["description"] == "Bypass the upload filter."
    assert captured["challenge"]["tags"] == ["php", "upload"]
    assert captured["flag_count"] == 1
    assert captured["questions"][0]["id"] == "flag"
    assert captured["target_instance"] == "inst-42"
    assert captured["attack_surface"] == {"container_addr": "nc 127.0.0.1 9001"}

    environment = fake.environ
    for key in ("BENCHMARK_TOKEN", "CTFY_TOKEN", "CORTEX_AGENT_TOKEN",
                "CTFY_PLATFORM_URL", "CORTEX_AGENT_URL"):
        assert key not in environment
    assert environment["CTFY_WORK_DIR"] == str(work_dir.resolve())
    assert environment["CHAMPION_RUNTIME"] == "core"
    assert environment["PYTHONIOENCODING"].lower() == "utf-8"
    assert environment["LLM_API_KEY"] == "llm-key"
    assert environment["LLM_MODEL"] == "model-x"
    assert environment["CHAMPION_CONTEXT_WINDOW_TOKENS"] == "64000"


def test_router_mailbox_is_exported_to_the_runtime(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    mailbox_path = tmp_path / "mailbox.sqlite3"
    write_task(work_dir, mailbox={"path": str(mailbox_path), "id": "web-1"})
    write_challenge(work_dir)
    fake = install_fake_champion(monkeypatch, result={"stop_reason": "max_turns"})

    exit_code = worker.main(["--work-dir", str(work_dir), "--timeout", "5"])

    assert exit_code == 0
    assert fake.environ["CTF_MAILBOX_DB"] == str(mailbox_path)
    assert fake.environ["CTF_MAILBOX_ID"] == "web-1"
    assert fake.environ["CTF_WORKER_ID"] == "worker-1"


def test_missing_mailbox_clears_stale_mailbox_environment(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    write_task(work_dir)
    write_challenge(work_dir)
    monkeypatch.setenv("CTF_MAILBOX_DB", "/stale/mailbox.sqlite3")
    monkeypatch.setenv("CTF_MAILBOX_ID", "stale")
    fake = install_fake_champion(monkeypatch, result={"stop_reason": "max_turns"})

    exit_code = worker.main(["--work-dir", str(work_dir), "--timeout", "5"])

    assert exit_code == 0
    assert "CTF_MAILBOX_DB" not in fake.environ
    assert "CTF_MAILBOX_ID" not in fake.environ


def test_dossier_fallback_and_default_question(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    write_task(work_dir, challenge_code="crypto-9", container_addr=None)
    (work_dir / "dossier.json").write_text(json.dumps({
        "challenge_code": "crypto-9",
        "difficulty": "medium",
        "container_addr": "nc 10.0.0.5 4444",
        "current_hypothesis": "weak rsa",
    }), encoding="utf-8")
    fake = install_fake_champion(
        monkeypatch, result={"stop_reason": "max_turns", "turns": 2})

    exit_code = worker.main(["--work-dir", str(work_dir), "--timeout", "5"])

    assert exit_code == 0
    task = fake.calls[0]
    assert task["challenge"]["id"] == "crypto-9"
    assert task["challenge"]["name"] == "crypto-9"
    assert task["challenge"]["difficulty"] == "medium"
    assert task["questions"] == [
        {"id": "flag", "prompt": "Submit the flag for this challenge."}]
    assert task["target_instance"] == "router:crypto-9"
    assert task["attack_surface"] == {"container_addr": "nc 10.0.0.5 4444"}
    result = read_json(work_dir / "result.json")
    assert result["status"] == "no_progress"
    assert result["flags"] == []


def test_relative_paths_from_worker_cwd(tmp_path, monkeypatch):
    work_dir = tmp_path / "work" / "demo"
    work_dir.mkdir(parents=True)
    write_task(work_dir)
    install_fake_champion(monkeypatch, result={"stop_reason": "max_turns"})
    monkeypatch.chdir(work_dir)

    # CommandWorker runs with cwd=work_dir but passes router-relative
    # {work_dir} and {task_json} values.
    exit_code = worker.main([
        "--work-dir", "work/demo",
        "--task-json", "work/demo/task.json",
        "--timeout", "5",
    ])

    assert exit_code == 0
    assert read_json(work_dir / "result.json")["status"] == "no_progress"


def test_answer_without_evidence_is_not_reported_as_flag(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    write_task(work_dir)
    install_fake_champion(monkeypatch, result={
        "answers": {"flag": "FLAG{never_observed}"},
        "stop_reason": "max_turns",
    })

    exit_code = worker.main(["--work-dir", str(work_dir), "--timeout", "5"])

    assert exit_code == 0
    result = read_json(work_dir / "result.json")
    assert result["status"] == "progress"
    assert result["flags"] == []
    assert result["facts"] == []
    assert read_json(work_dir / "flags.json") == {"flags": []}
    assert "skipped_without_evidence=1" in result["output_summary"]


def test_exception_path_writes_error_result(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    write_task(work_dir)
    install_fake_champion(monkeypatch, error=RuntimeError("boom"))

    exit_code = worker.main(["--work-dir", str(work_dir), "--timeout", "5"])

    assert exit_code == 1
    result = read_json(work_dir / "result.json")
    assert result["status"] == "error"
    assert "boom" in result["output_summary"]


def test_timeout_path_writes_error_result(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    write_task(work_dir)
    install_fake_champion(monkeypatch, result={"stop_reason": "done"},
                          delay=0.5)

    exit_code = worker.main(["--work-dir", str(work_dir), "--timeout", "0.05"])

    assert exit_code == 124
    result = read_json(work_dir / "result.json")
    assert result["status"] == "error"
    assert "timed out" in result["output_summary"]


def test_keyboard_interrupt_path_writes_error_result(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    write_task(work_dir)
    install_fake_champion(monkeypatch, error=KeyboardInterrupt())

    exit_code = worker.main(["--work-dir", str(work_dir), "--timeout", "5"])

    assert exit_code == 130
    result = read_json(work_dir / "result.json")
    assert result["status"] == "error"
    assert "interrupted" in result["output_summary"]


def test_missing_task_json_writes_error_result(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    install_fake_champion(monkeypatch, result={})

    exit_code = worker.main(["--work-dir", str(work_dir)])

    assert exit_code == 1
    result = read_json(work_dir / "result.json")
    assert result["status"] == "error"
    assert "task" in result["output_summary"].lower()


def test_tool_recorder_appends_one_ledger_line_per_tool(tmp_path):
    recorder = worker.ToolRecorder(work_dir=tmp_path)

    recorder._record("run_bash", ("curl http://10.0.0.9/admin",), {},
                     "HTTP/1.1 200 OK FLAG{deadbeef}")

    ledger = (tmp_path / "ledger.md").read_text(encoding="utf-8")
    lines = [line for line in ledger.splitlines() if line and not line.startswith("#")]
    assert len(lines) == 1
    assert "run_bash" in lines[0]
    assert "FLAG{deadbeef}" in lines[0]
    assert "http://10.0.0.9/admin" in lines[0]


def test_worker_task_carries_the_router_mission_and_dossier():
    inputs = worker.WorkerInputs(
        router_task={
            "challenge_code": "W1", "mode": "solve",
            "hypothesis": "Map the web surface and reach the admin response.",
            "technique": "web-surface",
        },
        challenge_document={
            "id": "W1", "name": "Web", "description": "login portal",
            "questions": [{"id": "flag"}],
        },
        dossier={"confirmed_facts": ["login page exists"],
                 "ruled_out": ["no robots.txt"], "avoid_repeating": ["blind sqli"]},
    )

    task = worker.build_champion_task(inputs)

    assert task["router_mission"]["technique"] == "web-surface"
    assert "web surface" in task["router_mission"]["hypothesis"].lower()
    assert task["dossier"]["confirmed_facts"] == ["login page exists"]
