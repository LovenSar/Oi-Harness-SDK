from __future__ import annotations

import os
import json
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from adapters.ctf import champion_agent
from adapters.ctf.ctf_tools import shell as ctf_shell
from adapters.ctf.ctf_router.worker import CommandWorker, WorkerTask


def _boundary(command: str) -> str:
    with patch.dict(os.environ, {"CTFY_WORKER_MODE": "1"}):
        return champion_agent._worker_command_boundary(
            command, Path("E:/work/challenge"))


def test_blocks_local_parent_directory_escape():
    assert "parent-of-parent" in _boundary("cd ../../ && cat flag")
    assert "outside" in _boundary("cd /tmp && id")


def test_router_worker_cannot_use_fleet_status():
    assert "fleet_status" in _boundary("fleet_status")


def test_allows_traversal_payloads_in_urls_and_queries():
    assert _boundary(
        'curl "http://10.0.0.1/?lang=../../../../etc/passwd"') == ""
    assert _boundary(
        'B=http://10.0.0.1; curl "$B/?lang=../../etc/passwd"') == ""
    assert _boundary(
        "for q in 'lang=../../etc/passwd'; do curl \"$B/?$q\"; done") == ""


def test_still_blocks_a_local_file_read_with_parent_paths():
    assert "parent-of-parent" in _boundary("cat ../../etc/passwd")


def test_recursive_search_commands_are_recognized():
    assert champion_agent._is_recursive_search("grep -ral e3-03 /opt /root /tmp")
    assert champion_agent._is_recursive_search("grep -R secret .")
    assert champion_agent._is_recursive_search("find / -maxdepth 6 -name flag")
    assert champion_agent._is_recursive_search("rg -n password .")
    assert not champion_agent._is_recursive_search("grep -i error app.log")
    assert not champion_agent._is_recursive_search("curl http://target/")


def test_blocks_local_console_and_other_challenge_workspaces():
    assert "local infrastructure" in _boundary(
        "curl -s http://127.0.0.1:8766/api/router/status")
    assert "local infrastructure" in _boundary(
        "cat C:/work/Oi-CTF-Harness/_temp/runs/x/work/SAMPLE-005/flags.json")
    assert "parent paths" in _boundary("cat ../SAMPLE-005/flags.json")


def test_allows_ssrf_and_local_service_poc_while_blocking_harness_ports():
    # Legitimate SSRF & local target service PoCs should pass
    assert _boundary("curl http://127.0.0.1/admin") == ""
    assert _boundary("curl http://127.0.0.1:8080/flag") == ""
    assert _boundary("curl http://localhost:5000/login") == ""
    assert _boundary("curl -g http://[::1]:8000/api") == ""
    assert _boundary('curl "http://10.0.0.1/fetch?url=http://127.0.0.1/secret"') == ""
    assert _boundary("curl http://127.0.0.1:87650/") == ""

    # Harness infrastructure ports & routes must be blocked
    for port in (8765, 8766, 8767, 8780, 3425, 18080):
        assert "local infrastructure" in _boundary(f"curl http://127.0.0.1:{port}/health")
        assert "local infrastructure" in _boundary(f"curl http://localhost:{port}/")
        assert "local infrastructure" in _boundary(f"curl http://[::1]:{port}/")
    assert "local infrastructure" in _boundary("curl http://127.0.0.1:5000/api/router/status")

    # Dynamic harness ports from env vars must also be blocked
    with patch.dict(os.environ, {
        "OI_WEB_PORT": "9101",
        "CORTEX_AGENT_URL": "http://127.0.0.1:9102/v1",
        "CTFY_ROUTER_URL": "http://localhost:9103",
    }):
        for dyn_port in (9101, 9102, 9103):
            assert "local infrastructure" in _boundary(f"curl http://127.0.0.1:{dyn_port}/")
        assert _boundary("curl http://127.0.0.1:9104/") == ""

    with patch.dict(os.environ, {"CORTEX_AGENT_URL": "http://localhost"}):
        assert "local infrastructure" in _boundary("curl http://localhost/agent/llm")
        assert "local infrastructure" in _boundary("curl http://localhost:80/agent/llm")


def _make_shell_ctx(work_dir: Path, tool_history: list[str] | None = None):
    services = SimpleNamespace(
        log=lambda _msg: None,
        redact=lambda value: value,
        worker_mode=lambda: False,
    )
    return SimpleNamespace(
        work_dir=work_dir,
        services=services,
        tool_history=tool_history if tool_history is not None else [],
    )


def test_bash_tool_and_batch_honor_deadline():
    with tempfile.TemporaryDirectory() as tmp:
        ctx = _make_shell_ctx(Path(tmp))
        expired = time.monotonic() - 1.0
        assert ctf_shell.bash_tool(
            ctx, {"command": "echo should-not-run"}, deadline=expired
        ) == "Error: [not started] deadline exceeded"
        assert ctf_shell.bash_batch_tool(
            ctx, {"commands": ["echo a", "echo b"]}, deadline=expired
        ) == "Error: [not started] deadline exceeded"

        # Near-term sub-second deadline stops a sleeping command quickly
        started = time.monotonic()
        python_bin = shlex.quote(Path(sys.executable).as_posix())
        res = ctf_shell.bash_tool(
            ctx,
            {"command": f"{python_bin} -c 'import time; time.sleep(10)'", "timeout": 30},
            deadline=started + 0.3,
        )
        elapsed = time.monotonic() - started
        assert "[TIMEOUT" in res
        assert elapsed < 3.0


def test_worker_bash_never_inherits_platform_credentials_or_document():
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "CTF_PLATFORM_AUTHORIZED": "1",
            "CTF_PLATFORM_DOC": "private-doc-path",
            "CTF_PLATFORM_TOKEN_ENV": "BENCHMARK_TOKEN",
            "BENCHMARK_TOKEN": "DUMMY_PLATFORM_TOKEN",
    }, clear=False):
        probe = ("import os; print(any(name in os.environ for name in "
                 "('CTF_PLATFORM_AUTHORIZED','CTF_PLATFORM_DOC',"
                 "'CTF_PLATFORM_TOKEN_ENV','BENCHMARK_TOKEN'))) ")
        command = f"{shlex.quote(sys.executable)} -c {shlex.quote(probe)}"
        output = ctf_shell.run_bash(
            command, timeout=5, work_dir=tmp, is_worker=True)

    assert output.strip() == "False"


def test_command_worker_child_filters_exact_parent_and_extra_env_names(
        tmp_path, monkeypatch):
    monkeypatch.setenv("CTF_PLATFORM_TOKEN_ENV", "PARENT_TOKEN_SLOT")
    monkeypatch.setenv("CTF_PLATFORM_BASE_ENV", "PARENT_BASE_SLOT")
    monkeypatch.setenv("PARENT_TOKEN_SLOT", "DUMMY_PARENT_TOKEN")
    monkeypatch.setenv("PARENT_BASE_SLOT", "https://parent.example")
    monkeypatch.setenv("CTF_ROUTER_PRIVATE_MARKER", "private-value")
    script = (
        "import json, os; print(json.dumps({"
        "'parent_token': 'PARENT_TOKEN_SLOT' in os.environ,"
        "'parent_base': 'PARENT_BASE_SLOT' in os.environ,"
        "'extra_token': 'EXTRA_TOKEN_SLOT' in os.environ,"
        "'extra_base': 'EXTRA_BASE_SLOT' in os.environ,"
        "'private_router_env': 'CTF_ROUTER_PRIVATE_MARKER' in os.environ,"
        "'managed_marker': os.environ.get('CTF_ROUTER_MANAGED_SUBMISSION'),"
        "'token_setting': os.environ.get('CTF_PLATFORM_TOKEN_ENV'),"
        "'base_setting': os.environ.get('CTF_PLATFORM_BASE_ENV')}))")
    worker = CommandWorker(
        [sys.executable, "-c", script], work_root=tmp_path,
        extra_env={
            "CTF_PLATFORM_TOKEN_ENV": "EXTRA_TOKEN_SLOT",
            "CTF_PLATFORM_BASE_ENV": "EXTRA_BASE_SLOT",
            "EXTRA_TOKEN_SLOT": "DUMMY_EXTRA_TOKEN",
            "EXTRA_BASE_SLOT": "https://extra.example",
            "CTF_ROUTER_EXTRA_PRIVATE": "private-value",
        },
        platform_env={"CTF_ROUTER_MANAGED_SUBMISSION": "1"})
    task = WorkerTask(
        worker_id="worker-1", challenge_code="C1", intent_id="intent-1",
        work_dir=tmp_path / "worker")

    handle = worker.start(task)
    handle.process.wait(timeout=10)
    handle.poll()
    child = json.loads((task.work_dir / "worker.log").read_text(
        encoding="utf-8").strip())

    assert child == {
        "parent_token": False, "parent_base": False,
        "extra_token": False, "extra_base": False,
        "private_router_env": False, "managed_marker": "1",
        "token_setting": "EXTRA_TOKEN_SLOT",
        "base_setting": "EXTRA_BASE_SLOT",
    }


def test_run_bash_wait_timeout_preserves_captured_output():
    with tempfile.TemporaryDirectory() as tmp:
        real_popen = subprocess.Popen

        class SlowWaitPopen:
            def __init__(self, *args, **kwargs):
                self._inner = real_popen(*args, **kwargs)
                self._waited = False

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def wait(self, timeout=None):
                if not self._waited and timeout == 5:
                    self._waited = True
                    raise subprocess.TimeoutExpired(self._inner.args, timeout)
                return self._inner.wait(timeout=timeout)

        with patch("adapters.ctf.ctf_tools.shell.subprocess.Popen",
                   side_effect=SlowWaitPopen):
            out = ctf_shell.run_bash("printf 'captured-before-wait-timeout\\n'",
                                     timeout=5, work_dir=tmp)
        assert "captured-before-wait-timeout" in out
        assert "[wait timeout]" in out


def test_run_bash_batch_tool_history_is_thread_safe():
    with tempfile.TemporaryDirectory() as tmp:
        history: list[str] = []
        commands = [f"echo item-{i}" for i in range(8)]
        errors: list[BaseException] = []

        def worker(batch_cmds):
            try:
                ctf_shell.run_bash_batch(
                    batch_cmds, timeout=10, work_dir=tmp,
                    max_parallel=4, tool_history=history)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        t1 = threading.Thread(target=worker, args=(commands[:4],))
        t2 = threading.Thread(target=worker, args=(commands[4:],))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

        assert not errors
        assert len(history) == 8
        assert set(history) == {f"bash:echo item-{i}" for i in range(8)}
