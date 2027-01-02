from __future__ import annotations

from email.message import Message
import ast
import inspect
from io import BytesIO
import json
import sys
import threading
import time
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

import longhaul_driver as driver
from oi_core.contracts import ModelRequestContext
from oi_core.errors import ModelErrorKind, ModelRequestError


MESSAGES = [{"role": "user", "content": "Read a synthetic sample."}]
TEST_ENDPOINT = "http://offline.invalid/v1"
TEST_MODEL = "svip-test-model"
TEST_API_KEY = "test-only-placeholder"


def _set_svip_env(monkeypatch) -> None:
    monkeypatch.setenv("SVIP_BASE_URL", TEST_ENDPOINT)
    monkeypatch.setenv("SVIP_MODEL_NAME", TEST_MODEL)
    monkeypatch.setenv("SVIP_API_KEY", TEST_API_KEY)


def test_context_window_argument_defaults_and_overrides():
    default_args = driver._parse_args(["--run-dir", "unused"])
    assert default_args.context_window_tokens == driver.CONTEXT_WINDOW_TOKENS
    assert default_args.model_output_tokens == 4096
    assert default_args.minimum_context_output_tokens is None
    assert default_args.max_output_continuations == 2

    custom_args = driver._parse_args([
        "--run-dir", "unused", "--context-window-tokens", "4096",
        "--model-output-tokens", "8192",
        "--minimum-context-output-tokens", "256",
        "--max-output-continuations", "4",
    ])
    assert custom_args.context_window_tokens == 4096
    assert custom_args.model_output_tokens == 8192
    assert custom_args.minimum_context_output_tokens == 256
    assert custom_args.max_output_continuations == 4


@pytest.mark.parametrize("value", ["-1", "not-an-int"])
def test_max_output_continuations_rejects_invalid_values(value):
    with pytest.raises(SystemExit):
        driver._parse_args(["--run-dir", "unused",
                            "--max-output-continuations", value])


def test_run_driver_passes_continuations_to_parent_and_child_runtimes():
    tree = ast.parse(inspect.getsource(driver.run_driver))
    calls = [node for node in ast.walk(tree)
             if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name)
             and node.func.id == "AgentRuntime"]
    assert len(calls) == 2
    values = []
    for call in calls:
        keyword = next((item for item in call.keywords
                        if item.arg == "max_output_continuations"), None)
        assert keyword is not None
        assert isinstance(keyword.value, ast.Name)
        values.append(keyword.value.id)
    assert values == ["max_output_continuations", "max_output_continuations"]


def test_model_output_token_limit_is_sent_to_provider(monkeypatch):
    requests = _install_responses(monkeypatch, [
        {"choices": [{"message": {"content": "done"}}]},
    ])
    adapter = driver.LonghaulModelAdapter(
        "http://offline.invalid", "fixture", TEST_API_KEY,
        output_token_limit=8192)

    response = adapter.complete_with_context(
        MESSAGES, ModelRequestContext(_Cancellation(), None))

    assert response.text == "done"
    assert json.loads(requests[0][1])["max_tokens"] == 8192


def test_model_output_token_limit_rejects_non_positive():
    with pytest.raises(ValueError, match="positive integer"):
        driver.LonghaulModelAdapter(
            "http://offline.invalid", "fixture", TEST_API_KEY,
            output_token_limit=0)


def test_bash_timeout_kills_process_tree_without_hanging(tmp_path):
    executor = driver.LonghaulToolExecutor(tmp_path, None, None)
    command = f'"{sys.executable}" -c "import time; time.sleep(3)"'
    started = time.monotonic()
    result = executor.execute(driver.ToolCall(
        "timeout-call", "bash",
        {"command": command, "timeout": 1, "idle_timeout": 1},
    ))
    elapsed = time.monotonic() - started
    assert result.status == "failed"
    assert "timeout" in result.output.lower()
    assert elapsed < 5


def test_bash_cancel_stops_active_process_and_preserves_tail(tmp_path):
    script = tmp_path / "sleep_and_tail.py"
    script.write_text(
        "import time\n"
        "print('cancel-tail', flush=True)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )

    class _Collector:
        def __init__(self):
            self.bash = []
            self.categories = []

        def record_bash(self, *args):
            self.bash.append(args)

        def record_category(self, *args):
            self.categories.append(args)

    collector = _Collector()
    executor = driver.LonghaulToolExecutor(tmp_path, None, collector)
    cancel_event = threading.Event()
    call = driver.ToolCall(
        "cancel-call", "bash",
        {"command": f'"{sys.executable}" "{script}"',
         "timeout": 20, "idle_timeout": 20},
    )
    result_holder = {}

    def run():
        result_holder["result"] = executor.execute_with_cancel(call, cancel_event)

    worker = threading.Thread(target=run, daemon=True)
    started = time.monotonic()
    worker.start()
    try:
        time.sleep(0.4)
        cancel_event.set()
        worker.join(timeout=5)
        elapsed = time.monotonic() - started
        assert not worker.is_alive()
        result = result_holder["result"]
        assert result.status == "cancelled"
        assert "cancel-tail" in result.output
        assert elapsed < 5
        assert len(collector.bash) == 1
        assert collector.bash[0][3] == "cancelled"
        assert len(collector.categories) == 1
        assert collector.categories[0][2] == "cancelled"
    finally:
        cancel_event.set()
        worker.join(timeout=1)


def test_context_window_argument_rejects_non_positive(monkeypatch, tmp_path):
    _set_svip_env(monkeypatch)
    run_dir = tmp_path / "invalid-window"
    args = driver._parse_args([
        "--run-dir", str(run_dir), "--context-window-tokens", "0",
    ])
    assert driver.run_driver(args) == 2
    assert not run_dir.exists()


def _rate_limit(retry_after: str | None) -> HTTPError:
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return HTTPError("http://offline.invalid", 429, "limited", headers, BytesIO())


class _Cancellation:
    def __init__(self, cancel_on_wait: bool = False):
        self.delays = []
        self.cancelled = False
        self.cancel_on_wait = cancel_on_wait

    def is_set(self) -> bool:
        return self.cancelled

    def wait(self, delay: float) -> bool:
        self.delays.append(delay)
        self.cancelled = self.cancel_on_wait
        return self.cancelled


def _install_responses(monkeypatch, responses):
    responses = iter(responses)
    requests = []

    def urlopen(request, *, timeout):
        requests.append((request.method, request.data, timeout))
        outcome = next(responses)
        if isinstance(outcome, HTTPError):
            raise outcome
        return BytesIO(json.dumps(outcome).encode())

    monkeypatch.setattr(driver.urllib.request, "urlopen", urlopen)
    return requests


def test_limited_model_call_retries_once_and_reserves_each_request(monkeypatch):
    requests = _install_responses(monkeypatch, [
        _rate_limit("2"), {"choices": [{"message": {"content": "done"}}]},
    ])
    clock = SimpleNamespace(monotonic=lambda: 100.0)
    monkeypatch.setattr(driver, "time", clock)
    cancel = _Cancellation()
    reservations = []

    def reserve() -> bool:
        reservations.append(len(requests))
        return True

    adapter = driver.LonghaulModelAdapter(
        "http://offline.invalid", "fixture", TEST_API_KEY)
    response = adapter.complete_with_context(
        MESSAGES, ModelRequestContext(cancel, reserve, deadline=110, max_output_tokens=64))

    assert response.text == "done"
    assert response.request_attempts == 2
    assert reservations == [0, 1]
    assert cancel.delays == [2.0]
    assert [json.loads(data)["max_tokens"] for _, data, _ in requests] == [64, 64]
    assert all(0 < timeout <= 10 for _, _, timeout in requests)


@pytest.mark.parametrize("retry_after,deadline,cancel_on_wait,budget,expected", [
    (None, None, False, [True], 1),
    ("invalid", None, False, [True], 1),
    ("31", None, False, [True], 1),
    ("2", 101, False, [True], 1),
    ("2", None, True, [True], 1),
    ("2", None, False, [True, False], 1),
    ("2", None, False, [True, True], 2),
])
def test_rate_limit_stops_at_retry_budget_or_cancellation(
        monkeypatch, retry_after, deadline, cancel_on_wait, budget, expected):
    requests = _install_responses(monkeypatch, [_rate_limit(retry_after), _rate_limit("2")])
    monkeypatch.setattr(driver, "time", SimpleNamespace(monotonic=lambda: 100.0))
    cancel = _Cancellation(cancel_on_wait)
    admissions = iter(budget)
    adapter = driver.LonghaulModelAdapter(
        "http://offline.invalid", "fixture", TEST_API_KEY)

    with pytest.raises(ModelRequestError) as raised:
        adapter.complete_with_context(
            MESSAGES, ModelRequestContext(cancel, lambda: next(admissions), deadline))

    assert raised.value.kind is ModelErrorKind.RATE_LIMIT
    assert raised.value.status_code == 429
    assert raised.value.request_attempts == expected == len(requests)


def test_unavailable_endpoint_writes_rate_limit_exit_record(monkeypatch, tmp_path):
    _set_svip_env(monkeypatch)
    requests = _install_responses(monkeypatch, [_rate_limit("3")])
    monkeypatch.setattr(driver, "build_workspace", lambda root: {"notes": root})
    args = driver._parse_args(["--run-dir", str(tmp_path)])

    assert driver.run_driver(args) != 0
    termination = json.loads((tmp_path / "termination.json").read_text(encoding="utf-8"))
    assert termination["reason"] == "endpoint_unavailable"
    assert termination["error_kind"] == "rate_limit"
    assert termination["status_code"] == 429
    assert termination["retry_after"] == 3
    assert len(requests) == 1


def test_formal_run_with_model_rate_limit_exits_nonzero(monkeypatch, tmp_path):
    # The kernel retries a transient failure a bounded number of times, so the
    # endpoint sees more than one POST. The rate-limit classification must
    # survive every attempt. Pin the retry budget so the response sequence is
    # independent of the production default, and skip backoff sleeps to keep
    # the classification check fast and deterministic.
    import oi_core.engine.loop as loop_module

    _set_svip_env(monkeypatch)
    monkeypatch.setenv("OI_MAX_TRANSIENT_RETRIES", "2")
    monkeypatch.setattr(loop_module, "_model_retry_delay", lambda *_: 0.0)
    requests = _install_responses(monkeypatch, [
        {"data": [{"id": TEST_MODEL}]},
        _rate_limit("300"), _rate_limit("300"), _rate_limit("300"),
    ])
    monkeypatch.setattr(driver, "build_workspace", lambda root: {"notes": root})
    monkeypatch.setattr(driver, "snapshot_tool_state", lambda: {})
    args = driver._parse_args(["--run-dir", str(tmp_path), "--calib-seconds", "0"])

    assert driver.run_driver(args) != 0
    termination = json.loads((tmp_path / "termination.json").read_text(encoding="utf-8"))
    assert termination["reason"] == "runtime_model_error"
    assert termination["error_kind"] == "rate_limit"
    assert termination["request_attempts"] == 3
    methods = [method for method, _, _ in requests]
    assert methods[0] == "GET"
    assert methods.count("POST") == 3


def test_explicit_run_deadline_also_bounds_model_retry(monkeypatch, tmp_path):
    _set_svip_env(monkeypatch)
    wall = time.time()
    monotonic = time.monotonic()
    clock = SimpleNamespace(time=lambda: wall, monotonic=lambda: monotonic)
    monkeypatch.setattr(driver, "time", clock)
    monkeypatch.setattr(driver, "build_workspace", lambda root: {"notes": root})
    monkeypatch.setattr(driver, "snapshot_tool_state", lambda: {})
    requests = []

    def urlopen(request, *, timeout):
        nonlocal monotonic
        requests.append(request.method)
        if request.method == "GET":
            return BytesIO(json.dumps({"data": [{"id": TEST_MODEL}]}).encode())
        assert 0 < timeout <= 1
        monotonic += 2
        raise _rate_limit("0")

    monkeypatch.setattr(driver.urllib.request, "urlopen", urlopen)
    args = driver._parse_args([
        "--run-dir", str(tmp_path), "--calib-seconds", "0", "--deadline", str(wall + 1),
    ])

    assert driver.run_driver(args) != 0
    termination = json.loads((tmp_path / "termination.json").read_text(encoding="utf-8"))
    # The deadline fires while the rate limit is still being retried, so the
    # run ends as a deadline rather than as a classified model error. The
    # request count must stay bounded by the deadline.
    assert termination["error_kind"] in {"rate_limit", "deadline_exceeded"}
    assert requests[0] == "GET"
    assert len(requests) <= 3
