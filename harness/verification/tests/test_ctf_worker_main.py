"""Router Worker entrypoint contracts for the restored CTF adapter."""
from __future__ import annotations

import json
import os
import subprocess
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
    monkeypatch.setattr(
        worker, "import_champion_agent",
        lambda _authorized=None, **_kwargs: module)
    return module


def test_real_champion_adapter_imports_from_current_layout(monkeypatch):
    from oi_core.storage import atomic
    monkeypatch.setattr(atomic, "parse_env_file", lambda _path: {})
    module = worker.import_champion_agent()
    assert module.__name__ == "adapters.ctf.champion_agent"
    assert callable(module.run_agent)


def test_worker_environment_drops_platform_credentials_and_documents(
        tmp_path, monkeypatch):
    for key in (*worker.PLATFORM_ENV_KEYS, *worker.PLATFORM_CONFIG_ENV_KEYS,
                "CUSTOM_PLATFORM_TOKEN", "OLD_PLATFORM_URL"):
        monkeypatch.delenv(key, raising=False)
    document = tmp_path / "current-platform.md"
    document.write_text("platform API documentation\n", encoding="utf-8")
    platform_values = {
        "CTF_PLATFORM_AUTHORIZED": "1",
        "CTF_PLATFORM_API_STYLE": "legacy",
        "CTF_PLATFORM_BASE_ENV": "CUSTOM_BASE_SLOT",
        "CTF_PLATFORM_TOKEN_ENV": "CUSTOM_TOKEN_SLOT",
        "CTF_PLATFORM_DOC": str(document),
        "CUSTOM_BASE_SLOT": "https://current.example",
        "CUSTOM_TOKEN_SLOT": "DUMMY_CUSTOM_PLATFORM_TOKEN",
        "BENCHMARK_BASE_URL": "https://current.example",
        "BENCHMARK_TOKEN": "DUMMY_CURRENT_PLATFORM_TOKEN",
    }
    for key, value in platform_values.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("CTF_ROUTER_MANAGED_SUBMISSION", "1")
    monkeypatch.setenv("CTF_ROUTER_PRIVATE_MARKER", "private-value")
    monkeypatch.setenv("CTFY_TOKEN", "DUMMY_OLD_CTFY_TOKEN")
    monkeypatch.setenv("CORTEX_AGENT_URL", "https://old.example")
    captured = {}
    module = types.ModuleType("adapters.ctf.champion_agent")

    def import_module(name):
        captured["before_dotenv"] = dict(os.environ)
        os.environ["CTFY_TOKEN"] = "DUMMY_DOTENV_CTFY_TOKEN"
        os.environ["CORTEX_AGENT_URL"] = "https://dotenv.example"
        os.environ["OLD_PLATFORM_URL"] = "https://dotenv-old.example"
        os.environ["CUSTOM_TOKEN_SLOT"] = "DUMMY_DOTENV_CUSTOM_TOKEN"
        os.environ["CUSTOM_BASE_SLOT"] = "https://dotenv.example"
        return module

    monkeypatch.setattr(worker.importlib, "import_module", import_module)
    platform_env = worker.authorized_platform_environment()
    assert platform_env == {
        "CTF_PLATFORM_TOKEN_ENV": "CUSTOM_TOKEN_SLOT",
        "CTF_PLATFORM_BASE_ENV": "CUSTOM_BASE_SLOT",
    }
    worker.prepare_environment(
        tmp_path, authorized_platform_env=platform_env)
    imported = worker.import_champion_agent(platform_env)

    assert imported is module
    before = captured["before_dotenv"]
    assert "BENCHMARK_TOKEN" not in before
    assert "BENCHMARK_BASE_URL" not in before
    assert "CUSTOM_TOKEN_SLOT" not in before
    assert "CUSTOM_BASE_SLOT" not in before
    assert "CTF_PLATFORM_DOC" not in before
    assert before["CTF_ROUTER_MANAGED_SUBMISSION"] == "1"
    assert "CTF_ROUTER_PRIVATE_MARKER" not in before
    assert "CTFY_TOKEN" not in before
    assert "CORTEX_AGENT_URL" not in before
    assert "BENCHMARK_TOKEN" not in os.environ
    assert "CTF_PLATFORM_TOKEN_ENV" not in os.environ
    assert "CTF_PLATFORM_DOC" not in os.environ
    assert "CTFY_TOKEN" not in os.environ
    assert "CORTEX_AGENT_URL" not in os.environ
    assert "OLD_PLATFORM_URL" not in os.environ
    assert "CUSTOM_TOKEN_SLOT" not in os.environ
    assert "CUSTOM_BASE_SLOT" not in os.environ
    assert "CTF_ROUTER_PRIVATE_MARKER" not in os.environ


def test_工作进程清理边界在真实子进程中生效():
    tool_dir = ROOT / "harness" / "tools"
    source_dir = ROOT / "harness" / "src"
    environment = {
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "APPDATA": os.environ.get("APPDATA", ""),
        "USERPROFILE": os.environ.get("USERPROFILE", ""),
        "PYTHONPATH": os.pathsep.join((str(tool_dir), str(source_dir))),
        "PYTHONIOENCODING": "utf-8",
        "CTF_ROUTER_MANAGED_SUBMISSION": "1",
        "CTF_ROUTER_SUBMISSION_COMMAND": "DUMMY_COMMAND",
        "CTF_ROUTER_STATUS": "DUMMY_STATUS_PATH",
        "CTF_ROUTER_DB": "DUMMY_DATABASE_PATH",
        "CTF_ROUTER_WORKER_COMMAND": "DUMMY_WORKER_COMMAND",
        "CTF_ROUTER_PRIVATE_MARKER": "DUMMY_PRIVATE_MARKER",
        "CTF_PLATFORM_TOKEN_ENV": "CUSTOM_TOKEN_SLOT",
        "CTF_PLATFORM_BASE_ENV": "CUSTOM_BASE_SLOT",
        "CUSTOM_TOKEN_SLOT": "DUMMY_CUSTOM_PLATFORM_TOKEN",
        "CUSTOM_BASE_SLOT": "https://custom.example",
    }
    script = (
        "import json, os\n"
        "import ctf_worker_main as worker\n"
        "authorized = worker.authorized_platform_environment()\n"
        "worker.purge_platform_environment(authorized)\n"
        "print(json.dumps({"
        "'router_keys': sorted(key for key in os.environ "
        "if key.startswith('CTF_ROUTER_')) ,"
        "'custom_token_present': 'CUSTOM_TOKEN_SLOT' in os.environ,"
        "'custom_base_present': 'CUSTOM_BASE_SLOT' in os.environ}))")

    completed = subprocess.run(
        [sys.executable, "-c", script], cwd=ROOT, env=environment,
        check=True, capture_output=True, text=True, timeout=20)
    observed = json.loads(completed.stdout.strip())

    assert observed["router_keys"] == ["CTF_ROUTER_MANAGED_SUBMISSION"]
    assert observed["custom_token_present"] is False
    assert observed["custom_base_present"] is False
    assert "DUMMY_CUSTOM_PLATFORM_TOKEN" not in completed.stdout
    assert "https://custom.example" not in completed.stdout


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
    monkeypatch.delenv("CTF_PLATFORM_AUTHORIZED", raising=False)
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


@pytest.mark.parametrize(("run", "answers", "flags", "expected"), [
    ({"stop_reason": "max_turns"}, {}, [], "no_progress"),
    ({}, {}, [
        {"question_id": "q1", "value": "FLAG{one}"},
        {"question_id": "q2", "value": "FLAG{two}"},
    ], "progress"),
    ({}, {"q1": "a", "q2": "b"}, [], "progress"),
    ({"stop_reason": "done"}, {}, [], "progress"),
    ({"fully_solved": True}, {}, [], "progress"),
    ({"solved": ["q1"]}, {}, [], "progress"),
    ({"stop_reason": "runtime_error", "fully_solved": True},
     {"q1": "a", "q2": "b"}, [
         {"question_id": "q1", "value": "FLAG{one}"},
         {"question_id": "q2", "value": "FLAG{two}"},
     ], "error"),
])
def test_router_managed_status_never_reports_solved(
        monkeypatch, run, answers, flags, expected):
    monkeypatch.setenv("CTF_ROUTER_MANAGED_SUBMISSION", "1")

    status = worker._status_for(run, answers, ["q1", "q2"], flags)

    assert status == expected


def test_dummy_platform_token_is_absent_from_worker_artifacts(
        tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    _task(work_dir)
    for key in (*worker.PLATFORM_ENV_KEYS, *worker.PLATFORM_CONFIG_ENV_KEYS):
        monkeypatch.delenv(key, raising=False)
    token = "DUMMY_CURRENT_PLATFORM_TOKEN"
    document = tmp_path / "current-platform.md"
    document.write_text("platform API documentation\n", encoding="utf-8")
    for key, value in {
            "CTF_ROUTER_MANAGED_SUBMISSION": "1",
            "CTF_PLATFORM_AUTHORIZED": "1",
            "CTF_PLATFORM_API_STYLE": "legacy",
            "CTF_PLATFORM_BASE_ENV": "BENCHMARK_BASE_URL",
            "CTF_PLATFORM_TOKEN_ENV": "BENCHMARK_TOKEN",
            "CTF_PLATFORM_DOC": str(document),
            "BENCHMARK_BASE_URL": "https://current.example",
            "BENCHMARK_TOKEN": token,
    }.items():
        monkeypatch.setenv(key, value)
    fake = _fake_champion(monkeypatch, result={
        "answers": {"flag": "FLAG{real_flag_123}"},
        "turns": 1,
        "tool_calls_made": 1,
    })
    fake.redact = lambda value: str(value).replace(token, "[REDACTED]")
    fake.run_bash = lambda *_args, **_kwargs: (
        f"FLAG{{real_flag_123}} response contained {token}")

    assert worker.main(["--work-dir", str(work_dir), "--timeout", "10"]) == 0
    assert fake.environ["CTF_ROUTER_MANAGED_SUBMISSION"] == "1"
    assert "BENCHMARK_TOKEN" not in fake.environ
    assert "CTF_PLATFORM_DOC" not in fake.environ

    result = json.loads((work_dir / "result.json").read_text(encoding="utf-8"))
    flags = json.loads((work_dir / "flags.json").read_text(encoding="utf-8"))
    assert result["flags"][0]["value"] == "FLAG{real_flag_123}"
    assert result["status"] == "progress"
    assert flags == {"flags": result["flags"]}
    files = [path for path in work_dir.rglob("*") if path.is_file()]
    for path in files:
        assert token.encode() not in path.read_bytes(), path.relative_to(work_dir)
    assert (work_dir / "task.json").is_file()
    assert (work_dir / result["flags"][0]["evidence_ref"]).is_file()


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


def _write_recovery_artifacts(work_dir: Path, secret: str) -> None:
    _write_json(work_dir / "blackboard.json", {
        "claims": [
            {"text": f"admin endpoint reachable with {secret}",
             "verdict": "confirmed", "turn": 3},
            {"text": "default password rejected", "verdict": "ruled_out",
             "turn": 4},
            {"text": "try debug route next", "verdict": "open", "turn": 5},
        ],
        "failed_paths": [
            {"value": f"GET /missing?token={secret}", "reason": "HTTP 404",
             "turn": 6},
        ],
    })
    (work_dir / "notes.md").write_text(
        "\n".join([
            "# notes",
            f"CONFIRMED: source leaked {secret} in header",
            "RULED_OUT: anonymous upload endpoint",
            "Next: audit /debug after provisioning",
        ]) + "\n",
        encoding="utf-8",
    )
    notes = work_dir / "notes"
    notes.mkdir()
    (notes / "worker-1.md").write_text(
        "- [confirmed] route /health responds 200\n"
        "- HYPOTHESIS: path traversal may expose logs\n",
        encoding="utf-8",
    )


def test_deadline_error_recovers_persisted_facts_and_redacts_secrets(
        tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    _task(work_dir)
    secret = "DUMMY_RECOVERY_SECRET"
    _write_recovery_artifacts(work_dir, secret)
    fake = _fake_champion(monkeypatch, result={
        "stop_reason": "deadline_exceeded",
        "next_hypothesis": "",
    })
    fake.redact = lambda value: str(value).replace(secret, "[REDACTED]")

    code = worker.main(["--work-dir", str(work_dir), "--timeout", "10"])

    assert code == 0
    result_text = (work_dir / "result.json").read_text(encoding="utf-8")
    assert secret not in result_text
    result = json.loads(result_text)
    assert result["status"] == "error"
    assert result["next_hypothesis"] == "path traversal may expose logs"
    by_statement = {item["statement"]: item for item in result["facts"]}
    assert by_statement[
        "admin endpoint reachable with [REDACTED]"
    ]["evidence_ref"] == "file:blackboard.json#claims[0]"
    assert by_statement["default password rejected"]["kind"] == "ruled_out"
    assert by_statement[
        "GET /missing?token=[REDACTED] -> HTTP 404"
    ]["evidence_ref"] == "file:blackboard.json#failed_paths[0]"
    assert by_statement["source leaked [REDACTED] in header"]["kind"] == (
        "confirmed")
    assert by_statement["source leaked [REDACTED] in header"][
        "evidence_ref"] == "file:notes.md#L2"
    assert by_statement["route /health responds 200"]["kind"] == "confirmed"
    assert all(item.get("evidence_ref") for item in result["facts"])
    assert {"blackboard.json", "notes.md", "notes/worker-1.md"}.issubset(
        set(result["artifacts"]))


def test_deadline_error_redacts_platform_token_without_champion_knowledge(
        tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    _task(work_dir)
    secret = "DUMMY_PLATFORM_TOKEN_ONLY"
    _write_recovery_artifacts(work_dir, secret)
    monkeypatch.setenv("CTF_ROUTER_MANAGED_SUBMISSION", "1")
    monkeypatch.setenv("CTF_PLATFORM_TOKEN_ENV", "BENCHMARK_TOKEN")
    monkeypatch.setenv("BENCHMARK_TOKEN", secret)
    fake = _fake_champion(monkeypatch, result={
        "stop_reason": "deadline_exceeded",
        "next_hypothesis": f"retry with {secret}",
    })
    fake.redact = lambda value: str(value)

    assert worker.main(["--work-dir", str(work_dir), "--timeout", "10"]) == 0

    result_text = (work_dir / "result.json").read_text(encoding="utf-8")
    assert secret not in result_text
    result = json.loads(result_text)
    assert result["status"] == "error"
    assert "[REDACTED]" in result["output_summary"] or "[REDACTED]" in (
        result["next_hypothesis"] + json.dumps(result["facts"]))
    assert secret not in json.dumps(result["facts"])


def test_worker_timeout_exception_recovers_persisted_facts(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    _task(work_dir)
    secret = "DUMMY_TIMEOUT_SECRET"
    _write_recovery_artifacts(work_dir, secret)
    fake = _fake_champion(monkeypatch, result={})
    fake.redact = lambda value: str(value).replace(secret, "[REDACTED]")
    fake.run_agent = lambda _task, cancel_event=None: time.sleep(0.5)

    code = worker.main(["--work-dir", str(work_dir), "--timeout", "0.05"])

    assert code == 124
    result_text = (work_dir / "result.json").read_text(encoding="utf-8")
    assert secret not in result_text
    result = json.loads(result_text)
    assert result["status"] == "error"
    assert result["next_hypothesis"] == "path traversal may expose logs"
    assert result["facts"]
    assert all(item.get("evidence_ref") for item in result["facts"])


def test_failure_before_champion_import_redacts_purged_platform_token(
        tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    _task(work_dir)
    secret = "DUMMY_PREIMPORT_PLATFORM_TOKEN"
    monkeypatch.setenv("CTF_ROUTER_MANAGED_SUBMISSION", "1")
    monkeypatch.setenv("CTF_PLATFORM_TOKEN_ENV", "BENCHMARK_TOKEN")
    monkeypatch.setenv("BENCHMARK_TOKEN", secret)

    def fail_import(_authorized=None, **_kwargs):
        raise RuntimeError(f"import failed with {secret}")

    monkeypatch.setattr(worker, "import_champion_agent", fail_import)

    code = worker.main(["--work-dir", str(work_dir), "--timeout", "10"])

    assert code == 1
    result_text = (work_dir / "result.json").read_text(encoding="utf-8")
    assert secret not in result_text
    assert "[REDACTED]" in result_text


def test_import_time_injected_platform_token_is_captured_before_purge(
        tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    _task(work_dir)
    secret = "DUMMY_DOTENV_PLATFORM_TOKEN"

    def fail_import(_name):
        os.environ["custom_platform_token"] = secret
        raise RuntimeError(f"import failed with {secret}")

    monkeypatch.setattr(worker.importlib, "import_module", fail_import)

    assert worker.main(["--work-dir", str(work_dir), "--timeout", "10"]) == 1

    result_text = (work_dir / "result.json").read_text(encoding="utf-8")
    assert secret not in result_text
    assert "[REDACTED]" in result_text
    assert "custom_platform_token" not in os.environ
    assert "CUSTOM_PLATFORM_TOKEN" not in os.environ


def test_recovery_prefers_newest_claims_before_older_entries(tmp_path):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    claims = [
        {"text": f"claim {index}", "verdict": "confirmed"}
        for index in range(20)
    ]
    _write_json(work_dir / "blackboard.json", {"claims": claims})

    facts, _hypothesis = worker.recover_persisted_facts(work_dir)

    assert len(facts) == 16
    assert facts[0]["statement"] == "claim 19"
    assert facts[-1]["statement"] == "claim 4"
    assert all(fact["evidence_ref"].startswith("file:blackboard.json#claims[")
               for fact in facts)


def test_timeout_writes_error_result_for_router(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    _task(work_dir)
    module = types.ModuleType("adapters.ctf.champion_agent")
    module.redact = lambda text: text
    module.run_agent = lambda task, cancel_event=None: (
        time.sleep(0.2) or {"answers": {}})
    monkeypatch.setattr(
        worker, "import_champion_agent",
        lambda _authorized=None, **_kwargs: module)

    code = worker.main(["--work-dir", str(work_dir), "--timeout", "0.05"])

    assert code == 124
    result = json.loads((work_dir / "result.json").read_text(encoding="utf-8"))
    assert result["status"] == "error"
    assert "timed out" in result["output_summary"]
