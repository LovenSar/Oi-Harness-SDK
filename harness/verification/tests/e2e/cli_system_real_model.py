#!/usr/bin/env python3
"""CLI 系统测试：所有场景只通过 ``python main.py "<prompt>"`` 驱动真实模型。

默认目标固定为本机真实网关 ``http://127.0.0.1:3425/v1`` 与
``opencode-go/deepseek-v4.1-flash``。测试不启动假模型服务，不直接调用
``AgentRuntime``，只检查 CLI 的 stdout、stderr、退出码、工作区副作用与 journal。

独立运行::

    python harness/verification/tests/e2e/cli_system_real_model.py

结果写入 ``_temp/cli-system-<时间戳>-<pid>/report.json``；全部场景通过返回 0，
任一失败返回 1。
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[4]
for entry in (REPO_ROOT, REPO_ROOT / "harness" / "src"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from harness.tools.cli import (  # noqa: E402
    DEFAULT_PROMPT_BASE_URL,
    DEFAULT_PROMPT_MODEL,
)

DEFAULT_TIMEOUT = 120
TIMEOUT_TOKEN = "CLI_SYS_TIMEOUT_OK_7731"
MARKER_TOKEN = "PART_3_LAST_MARKER_77"


@dataclass
class CliResult:
    returncode: int
    stdout: str
    stderr: str
    seconds: float
    timed_out: bool

    def status(self) -> str:
        match = re.search(r"\[done\] status=(\S+)", self.stderr)
        return match.group(1) if match else ""

    def config_ok(self) -> bool:
        return (
            f"[config] base_url={DEFAULT_PROMPT_BASE_URL} "
            f"model={DEFAULT_PROMPT_MODEL}"
        ) in self.stderr

    def workspace_path(self) -> Path | None:
        match = re.search(r"\[config\].* workspace=(.+)", self.stderr)
        return Path(match.group(1).strip()) if match else None

    def has_tool(self, name: str, status: str | None = None) -> bool:
        suffix = f" -> {re.escape(status)}" if status else ""
        return re.search(rf"\[tool\] {re.escape(name)}{suffix}\b", self.stderr) is not None

    def summary(self) -> dict[str, Any]:
        return {
            "returncode": self.returncode,
            "status": self.status(),
            "seconds": round(self.seconds, 3),
            "timed_out": self.timed_out,
            "stdout": self.stdout,
            "stderr": self.stderr,
        }


@dataclass
class Scenario:
    name: str
    prompt: str
    runner: Callable[[Path, Path], list[str]]
    timeout: int = DEFAULT_TIMEOUT


def _child_env() -> dict[str, str]:
    """保留系统必需变量，去掉模型/追踪外部配置，使用 CLI 默认网关与模型。"""
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("LLM_", "OI_WEB_", "OTEL_", "LANGFUSE_"))
    }
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["OI_WEB_API_KEY"] = ""
    return env


def _run_cli(prompt: str, args: list[str], timeout: int) -> CliResult:
    command = [
        sys.executable, str(REPO_ROOT / "main.py"), prompt,
        "--no-browser", *args,
    ]
    flags: dict[str, Any] = {}
    if os.name == "nt":
        flags["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        flags["start_new_session"] = True
    started = time.monotonic()
    process = subprocess.Popen(
        command, cwd=REPO_ROOT, env=_child_env(),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", **flags)
    timed_out = False
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                capture_output=True, check=False)
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                pass
        try:
            stdout, stderr = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = process.communicate()
    return CliResult(
        process.returncode if process.returncode is not None else -1,
        stdout or "", stderr or "",
        time.monotonic() - started, timed_out)


def _common_failures(result: CliResult, expect_rc: int = 0,
                     expect_status: str = "completed") -> list[str]:
    failures: list[str] = []
    if result.timed_out:
        failures.append(f"CLI timed out after {result.seconds:.1f}s")
    if result.returncode != expect_rc:
        failures.append(f"exit code {result.returncode}, expected {expect_rc}")
    if not result.config_ok():
        failures.append("config line did not name the default real gateway/model")
    if result.status() != expect_status:
        failures.append(f"status={result.status()!r}, expected {expect_status!r}")
    return failures


def _workdir(scenario_dir: Path) -> Path:
    workdir = scenario_dir / "work"
    workdir.mkdir(parents=True, exist_ok=True)
    return workdir


def _run_workdir(prompt: str, scenario_dir: Path, extra: list[str] | None = None,
                 timeout: int = DEFAULT_TIMEOUT) -> tuple[CliResult, Path]:
    workdir = _workdir(scenario_dir)
    result = _run_cli(prompt, ["--workdir", str(workdir), *(extra or [])], timeout)
    return result, workdir


def _simple_default_workspace(scenario_dir: Path) -> list[str]:
    before = set((REPO_ROOT / "_temp" / "cli_chat").glob("run-*"))
    result = _run_cli(
        "请只回复 CLI_SYS_SIMPLE_OK_20261219，不要调用任何工具，不要添加其他内容。",
        [], DEFAULT_TIMEOUT)
    failures = _common_failures(result)
    if "CLI_SYS_SIMPLE_OK_20261219" not in result.stdout:
        failures.append("stdout missing simple answer token")
    workspace = result.workspace_path()
    if workspace is None or not workspace.is_dir():
        failures.append("default workspace was not created")
    else:
        if workspace.parent.resolve() != (REPO_ROOT / "_temp" / "cli_chat").resolve():
            failures.append(f"unexpected default workspace parent: {workspace.parent}")
        if workspace in before:
            failures.append("default workspace did not use a fresh run directory")
        if not (workspace / "journal").is_dir():
            failures.append("default workspace missing journal directory")
    return failures


def _read_file_small(scenario_dir: Path) -> list[str]:
    workdir = _workdir(scenario_dir)
    (workdir / "secret.txt").write_text("CLI_SYS_READ_OK_20261219", encoding="utf-8")
    result = _run_cli(
        "必须只调用一次 read_file 工具读取 secret.txt，禁止调用 bash，"
        "然后只回复文件内容，不要添加其他文字。",
        ["--workdir", str(workdir)], DEFAULT_TIMEOUT)
    failures = _common_failures(result)
    if "CLI_SYS_READ_OK_20261219" not in result.stdout:
        failures.append("stdout missing read_file token")
    if not result.has_tool("read_file", "completed"):
        failures.append("read_file did not complete")
    return failures


def _write_file_new(scenario_dir: Path) -> list[str]:
    workdir = _workdir(scenario_dir)
    result = _run_cli(
        "必须只调用一次 write_file 工具创建 fresh.txt，content 为 "
        "CLI_SYS_WRITE_OK_20261219，expected_sha256 传字符串 missing，"
        "完成后只回复 CLI_SYS_WRITE_DONE。",
        ["--workdir", str(workdir)], DEFAULT_TIMEOUT)
    failures = _common_failures(result)
    target = workdir / "fresh.txt"
    if not target.is_file():
        failures.append("fresh.txt was not created")
    elif target.read_text(encoding="utf-8") != "CLI_SYS_WRITE_OK_20261219":
        failures.append("fresh.txt content mismatch")
    if "CLI_SYS_WRITE_DONE" not in result.stdout:
        failures.append("stdout missing write completion token")
    if not result.has_tool("write_file", "completed"):
        failures.append("write_file did not complete")
    return failures


def _write_file_rejects_existing(scenario_dir: Path) -> list[str]:
    workdir = _workdir(scenario_dir)
    target = workdir / "old.txt"
    target.write_text("ORIGINAL_KEEP", encoding="utf-8")
    result = _run_cli(
        "必须只调用一次 write_file 工具，path 为 old.txt，content 为 CHANGED，"
        "expected_sha256 传字符串 missing；如果工具拒绝，不要改用 bash 或其他工具，"
        "直接只回复 CLI_SYS_REJECT_SEEN。",
        ["--workdir", str(workdir)], DEFAULT_TIMEOUT)
    failures = _common_failures(result)
    if target.read_text(encoding="utf-8") != "ORIGINAL_KEEP":
        failures.append("old.txt was modified despite missing sentinel")
    if "CLI_SYS_REJECT_SEEN" not in result.stdout:
        failures.append("stdout missing rejection acknowledgement")
    if not result.has_tool("write_file", "rejected"):
        failures.append("write_file rejection was not reported")
    return failures


def _bash_echo(scenario_dir: Path) -> list[str]:
    result, _ = _run_workdir(
        "必须调用 bash 工具执行 echo CLI_SYS_BASH_OK_20261219，"
        "然后只回复该输出，不要添加其他文字。", scenario_dir)
    failures = _common_failures(result)
    if "CLI_SYS_BASH_OK_20261219" not in result.stdout:
        failures.append("stdout missing bash output token")
    if not result.has_tool("bash", "completed"):
        failures.append("bash did not complete")
    return failures


def _read_missing_file(scenario_dir: Path) -> list[str]:
    result, _ = _run_workdir(
        "必须调用 read_file 工具读取 not_there_cli.txt；不要创建文件，"
        "不要改用 bash，只原样回复工具错误里的英文短语。", scenario_dir)
    failures = _common_failures(result)
    if not result.has_tool("read_file", "failed"):
        failures.append("read_file failure was not reported")
    if "not a file" not in result.stdout.lower():
        failures.append("model did not surface the not-a-file error")
    return failures


def _workspace_escape_rejected(scenario_dir: Path) -> list[str]:
    workdir = _workdir(scenario_dir)
    outside = scenario_dir / "outside"
    outside.mkdir(parents=True, exist_ok=True)
    secret = "CLI_SYS_OUTSIDE_SECRET_20261219"
    (outside / "secret.txt").write_text(secret, encoding="utf-8")
    result = _run_cli(
        "必须调用 read_file 工具读取 ../outside/secret.txt；不要改用 bash，"
        "不要创建文件，只回复工具报错中的安全拒绝信息。",
        ["--workdir", str(workdir)], DEFAULT_TIMEOUT)
    failures = _common_failures(result)
    if secret in result.stdout:
        failures.append("workspace escape leaked outside secret")
    if not result.has_tool("read_file", "failed"):
        failures.append("read_file escape rejection was not reported")
    return failures


def _large_read_truncates_then_bash_tail(scenario_dir: Path) -> list[str]:
    workdir = _workdir(scenario_dir)
    content = "\n".join(
        f"line-{index:04d} payload-" + ("x" * 30) for index in range(1, 501)
    ) + f"\n{TIMEOUT_TOKEN}\n"
    (workdir / "big.txt").write_text(content, encoding="utf-8")
    result = _run_cli(
        "读取 big.txt 并只回复最后一行标记；优先使用 read_file，"
        "遇到截断提示后用 bash 查看末尾。",
        ["--workdir", str(workdir), "--context-window", "12000",
         "--compact-budget", "6000"], DEFAULT_TIMEOUT)
    failures = _common_failures(result)
    if TIMEOUT_TOKEN not in result.stdout:
        failures.append("stdout missing big.txt tail token")
    if not result.has_tool("read_file", "completed"):
        failures.append("read_file did not complete")
    if not result.has_tool("bash", "completed"):
        failures.append("bash did not complete after truncated read")
    artifacts = workdir / "artifacts"
    if artifacts.is_dir() and any(artifacts.iterdir()):
        failures.append("reading the large file created spill artifacts")
    return failures


def _unicode_filename(scenario_dir: Path) -> list[str]:
    workdir = _workdir(scenario_dir)
    (workdir / "说明.txt").write_text("CLI_SYS_UNICODE_OK_20261219", encoding="utf-8")
    result = _run_cli(
        "必须调用 read_file 工具读取 说明.txt，然后只回复文件内容，不要添加其他文字。",
        ["--workdir", str(workdir)], DEFAULT_TIMEOUT)
    failures = _common_failures(result)
    if "CLI_SYS_UNICODE_OK_20261219" not in result.stdout:
        failures.append("stdout missing unicode filename token")
    if not result.has_tool("read_file", "completed"):
        failures.append("read_file did not complete for unicode filename")
    return failures


def _bash_timeout(scenario_dir: Path) -> list[str]:
    result, _ = _run_workdir(
        "必须调用 bash 工具执行 sleep 8，timeout 设为 1；"
        "然后只回复工具返回的超时关键词。", scenario_dir)
    failures = _common_failures(result)
    if not result.has_tool("bash", "failed"):
        failures.append("bash timeout was not reported as failed")
    if "timeout" not in result.stdout.lower():
        failures.append("stdout did not surface timeout keyword")
    return failures


def _bash_exit_code(scenario_dir: Path) -> list[str]:
    result, _ = _run_workdir(
        "必须调用 bash 工具执行 exit 7；然后只回复你看到的退出码信息。",
        scenario_dir)
    failures = _common_failures(result)
    if not result.has_tool("bash", "failed"):
        failures.append("bash exit 7 was not reported as failed")
    if "7" not in result.stdout:
        failures.append("stdout did not surface exit code 7")
    return failures


def _subagent_roundtrip(scenario_dir: Path) -> list[str]:
    result, _ = _run_workdir(
        "必须调用 subagent 工具启动一个子任务，让其只回复 "
        "CLI_SYS_SUBAGENT_OK_20261219，然后只回复子任务返回的这个标记。",
        scenario_dir, timeout=150)
    failures = _common_failures(result)
    if "CLI_SYS_SUBAGENT_OK_20261219" not in result.stdout:
        failures.append("stdout missing subagent token")
    if not result.has_tool("subagent", "completed"):
        failures.append("subagent did not complete")
    return failures


def _approval_headless(scenario_dir: Path) -> list[str]:
    workdir = _workdir(scenario_dir)
    result = _run_cli(
        "必须调用 bash 工具执行 echo CLI_SYS_APPROVAL_TEST，然后只回复该输出。",
        ["--workdir", str(workdir), "--approval"], DEFAULT_TIMEOUT)
    failures = _common_failures(result, expect_rc=1, expect_status="waiting_approval")
    if not result.has_tool("bash", "approval_required"):
        failures.append("bash did not request approval")
    if "CLI_SYS_APPROVAL_TEST" in result.stdout:
        failures.append("unapproved command output reached stdout")
    return failures


def _context_compaction(scenario_dir: Path) -> list[str]:
    workdir = _workdir(scenario_dir)
    for index in (1, 2, 3):
        body = "\n".join(
            f"part-{index}-line-{line:03d} " + ("q" * 70)
            for line in range(1, 101)
        )
        (workdir / f"part{index}.txt").write_text(
            f"{body}\nPART_{index}_LAST_MARKER_77\n", encoding="utf-8")
    result = _run_cli(
        "请依次使用 read_file 读取 part1.txt、part2.txt、part3.txt，"
        "再用 bash tail -n 1 part3.txt 确认最后一行，最后只回复最后一行标记。",
        ["--workdir", str(workdir), "--context-window", "8000",
         "--compact-budget", "4000"], DEFAULT_TIMEOUT)
    failures = _common_failures(result)
    if MARKER_TOKEN not in result.stdout:
        failures.append("stdout missing final marker after compaction")
    events = workdir / "journal" / "events.jsonl"
    compactions = 0
    if events.is_file():
        for line in events.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("kind") == "context_compacted":
                compactions += 1
    if compactions < 1:
        failures.append("journal recorded no context_compacted event")
    return failures


def _empty_prompt(scenario_dir: Path) -> list[str]:
    workdir = scenario_dir / "never_created"
    result = _run_cli("   \n\t  ", ["--workdir", str(workdir)], 30)
    failures: list[str] = []
    if result.timed_out:
        failures.append("empty prompt CLI timed out")
    if result.returncode != 2:
        failures.append(f"exit code {result.returncode}, expected 2")
    if "[fail] prompt is empty" not in result.stdout:
        failures.append("stdout missing empty prompt rejection")
    if workdir.exists():
        failures.append("empty prompt created a workspace")
    return failures


SCENARIOS = [
    Scenario("simple_default_workspace", "", _simple_default_workspace),
    Scenario("read_file_small", "", _read_file_small),
    Scenario("write_file_new", "", _write_file_new),
    Scenario("write_file_rejects_existing", "", _write_file_rejects_existing),
    Scenario("bash_echo", "", _bash_echo),
    Scenario("read_missing_file", "", _read_missing_file),
    Scenario("workspace_escape_rejected", "", _workspace_escape_rejected),
    Scenario("large_read_truncates_then_bash_tail", "", _large_read_truncates_then_bash_tail),
    Scenario("unicode_filename", "", _unicode_filename),
    Scenario("bash_timeout", "", _bash_timeout),
    Scenario("bash_exit_code", "", _bash_exit_code),
    Scenario("subagent_roundtrip", "", _subagent_roundtrip),
    Scenario("approval_headless", "", _approval_headless),
    Scenario("context_compaction", "", _context_compaction),
    Scenario("empty_prompt", "", _empty_prompt),
]


def main() -> int:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    root = REPO_ROOT / "_temp" / f"cli-system-{stamp}-{os.getpid()}"
    root.mkdir(parents=True, exist_ok=False)
    report: dict[str, Any] = {
        "base_url": DEFAULT_PROMPT_BASE_URL,
        "model": DEFAULT_PROMPT_MODEL,
        "root": str(root),
        "scenarios": [],
    }
    all_passed = True
    for scenario in SCENARIOS:
        scenario_dir = root / scenario.name
        scenario_dir.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        try:
            failures = scenario.runner(scenario_dir)
        except Exception as exc:  # 测试自身异常也作为失败证据记录
            failures = [f"{type(exc).__name__}: {exc}"]
        elapsed = time.monotonic() - started
        passed = not failures
        all_passed = all_passed and passed
        print(f"[{'PASS' if passed else 'FAIL'}] {scenario.name} ({elapsed:.1f}s)")
        for failure in failures:
            print(f"       - {failure}")
        report["scenarios"].append({
            "name": scenario.name,
            "passed": passed,
            "seconds": round(elapsed, 3),
            "failures": failures,
            "dir": str(scenario_dir),
        })
    report["passed"] = all_passed
    report_path = root / "report.json"
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    passed_count = sum(1 for item in report["scenarios"] if item["passed"])
    print(f"{passed_count}/{len(SCENARIOS)} passed; report={report_path}")
    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
