"""Router Worker entrypoint contracts for the restored CTF adapter."""
from __future__ import annotations

import json
import os
import sys
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "harness" / "tools"))
sys.path.insert(0, str(ROOT / "harness" / "src"))

import ctf_worker_main as worker  # noqa: E402


@pytest.fixture(autouse=True)
def _restore_environment():
    snapshot = dict(os.environ)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(snapshot)


def _write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def _task(work_dir: Path) -> dict:
    task = {
        "worker_id": "worker-1",
        "challenge_code": "web-1",
        "intent_id": "intent-1",
        "work_dir": str(work_dir),
        "container_addr": "127.0.0.1:9001",
        "budget_seconds": 60,
        "hypothesis": "upload bypass",
        "technique": "web",
        "fresh": True,
        "resume": False,
    }
    _write_json(work_dir / "task.json", task)
    _write_json(work_dir / "challenge.json", {
        "code": "web-1",
        "name": "Upload Bypass",
        "category": "web",
        "description": "Bypass the upload filter.",
        "tags": ["php", "upload"],
        "flag_count": 1,
        "questions": [{"id": "flag", "prompt": "Submit the flag."}],
    })
    return task


def _fake_champion(monkeypatch, *, result: dict, error: Exception | None = None):
    module = types.ModuleType("adapters.ctf.champion_agent")
    module.calls = []
    module.environ = {}
    module.redact = lambda text: text

    def run_agent(task, cancel_event=None):
        module.calls.append(task)
        module.environ = dict(os.environ)
        if callable(getattr(module, "run_bash", None)):
            module.run_bash("curl -s http://target/flag")
        if error is not None:
            raise error
        return dict(result)

    module.run_agent = run_agent
    module.run_bash = lambda command, timeout=60, **kwargs: (
        "HTTP/1.1 200 OK\nFLAG{real_flag_123}\n"
    )
    monkeypatch.setattr(worker, "import_champion_agent", lambda: module)
    return module


def test_real_champion_adapter_imports_from_current_layout():
    module = worker.import_champion_agent()
    assert module.__name__ == "adapters.ctf.champion_agent"
    assert callable(module.run_agent)


def test_success_writes_result_flags_evidence_and_purges_platform_credentials(
        tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    _task(work_dir)
    for key in ("BENCHMARK_TOKEN", "CTFY_TOKEN", "CORTEX_AGENT_TOKEN",
                "CTFY_PLATFORM_URL", "CORTEX_AGENT_URL"):
        monkeypatch.setenv(key, "platform-secret")
    monkeypatch.setenv("LLM_API_KEY", "llm-key")
    monkeypatch.setenv("CHAMPION_CONTEXT_WINDOW_TOKENS", "64000")
    fake = _fake_champion(monkeypatch, result={
        "answers": {"flag": "FLAG{real_flag_123}"},
        "solved": ["flag"],
        "fully_solved": True,
        "stop_reason": "done",
        "turns": 4,
        "tool_calls_made": 1,
        "input_tokens": 1234,
    })

    code = worker.main([
        "--work-dir", str(work_dir),
        "--worker-id", "worker-1",
        "--intent-id", "intent-1",
        "--timeout", "10",
    ])

    assert code == 0
    result = json.loads((work_dir / "result.json").read_text(encoding="utf-8"))
    flags = json.loads((work_dir / "flags.json").read_text(encoding="utf-8"))
    assert result["status"] == "solved"
    assert result["context_tokens"] == 1234
    assert result["commands"] == ["curl -s http://target/flag"]
    assert flags == {"flags": result["flags"]}
    flag = result["flags"][0]
    assert flag["value"] == "FLAG{real_flag_123}"
    assert flag["question_id"] == "flag"
    assert flag["evidence_ref"] == "evidence/flag.txt"
    assert flag["evidence_ref"] in result["artifacts"]
    evidence = (work_dir / flag["evidence_ref"]).read_text(encoding="utf-8")
    assert "FLAG{real_flag_123}" in evidence
    assert "curl -s http://target/flag" in evidence

    captured = fake.calls[0]
    assert captured["challenge"]["id"] == "web-1"
    assert captured["challenge"]["category"] == "web"
    assert captured["router_mission"] == {
        "hypothesis": "upload bypass", "technique": "web"}
    assert captured["attack_surface"] == {"container_addr": "127.0.0.1:9001"}
    for key in ("BENCHMARK_TOKEN", "CTFY_TOKEN", "CORTEX_AGENT_TOKEN",
                "CTFY_PLATFORM_URL", "CORTEX_AGENT_URL"):
        assert key not in fake.environ
    assert fake.environ["CTFY_WORK_DIR"] == str(work_dir.resolve())
    assert fake.environ["CTFY_WORKER_MODE"] == "1"
    assert fake.environ["LLM_API_KEY"] == "llm-key"


def test_exception_writes_error_result_for_router(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    _task(work_dir)
    _fake_champion(
        monkeypatch, result={}, error=RuntimeError("model unavailable"))

    code = worker.main(["--work-dir", str(work_dir), "--timeout", "10"])

    assert code == 1
    result = json.loads((work_dir / "result.json").read_text(encoding="utf-8"))
    assert result["status"] == "error"
    assert result["flags"] == []
    assert "RuntimeError: model unavailable" in result["output_summary"]


def test_timeout_writes_error_result_for_router(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    _task(work_dir)
    module = types.ModuleType("adapters.ctf.champion_agent")
    module.redact = lambda text: text
    module.run_agent = lambda task, cancel_event=None: (
        time.sleep(0.2) or {"answers": {}})
    monkeypatch.setattr(worker, "import_champion_agent", lambda: module)

    code = worker.main(["--work-dir", str(work_dir), "--timeout", "0.05"])

    assert code == 124
    result = json.loads((work_dir / "result.json").read_text(encoding="utf-8"))
    assert result["status"] == "error"
    assert "timed out" in result["output_summary"]
