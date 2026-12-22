"""本机 Web 验收用的固定五进程夹具；不得用于真实 Worker 或平台接入。"""
from __future__ import annotations

import json
import math
import os
import re
import site
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Mapping


SOURCE = "worker_smoke"
WORKER_IDS = tuple(f"worker-{index}" for index in range(1, 6))
CALL_ID = "smoke-fixed-call-id"
TOOL_NAME = "read_fixed_smoke_fixture"
FIXTURE_NAME = "fixture.txt"
RECEIPT_NAME = "receipt.json"
FAILURE_NAME = "failure.json"
PROGRESS_NAME = "progress.jsonl"
_PHASES = ("launch", "model_tool", "tool", "model_final", "receipt")
_HEX_DIGEST = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class ProgressInstruction:
    """合成指令的阶段检查节拍；数值是不同观测次数对应的延迟秒数。"""

    instruction_id: str
    phase_check_intervals: Mapping[str, tuple[float, ...]]

    def __post_init__(self) -> None:
        if not self.instruction_id or any(ch.isspace() for ch in self.instruction_id):
            raise ValueError("instruction_id 必须是非空标识符")
        normalized: dict[str, tuple[float, ...]] = {}
        for phase, intervals in self.phase_check_intervals.items():
            values = tuple(intervals)
            if not phase or not values:
                raise ValueError("每个阶段都必须提供至少一个检查间隔")
            if any(type(value) not in (int, float) or not math.isfinite(value)
                   or value <= 0 for value in values):
                raise ValueError("检查间隔必须是有限正数")
            normalized[phase] = tuple(float(value) for value in values)
        if not normalized:
            raise ValueError("至少需要一个阶段检查计划")
        object.__setattr__(self, "phase_check_intervals", MappingProxyType(normalized))


@dataclass(frozen=True)
class ProgressView:
    phase: str = ""
    watermark: int = 0
    fingerprint: str = ""
    consecutive_repeats: int = 0
    last_observation_sequence: int = 0
    last_kind: str = "not_observed"
    next_check_at: float | None = None


def next_progress_check_at(
    instruction: ProgressInstruction,
    phase: str,
    progress: ProgressView,
    now: float,
) -> float:
    """按该合成指令、阶段及连续重复数计算下一次检查时刻。"""
    try:
        intervals = instruction.phase_check_intervals[phase]
    except KeyError as exc:
        raise ValueError(f"指令未定义阶段 {phase!r} 的检查时机") from exc
    index = min(progress.consecutive_repeats, len(intervals) - 1)
    return now + intervals[index]


class ProgressMonitor:
    """区分新进展、不同事件上的重复状态、重读及暂时无新观测。"""

    def __init__(
        self,
        instruction: ProgressInstruction,
        *,
        clock: Callable[[], float] = time.monotonic,
        next_check: Callable[[ProgressInstruction, str, ProgressView, float], float]
        = next_progress_check_at,
    ) -> None:
        self._instruction = instruction
        self._clock = clock
        self._next_check = next_check
        self._view = ProgressView()
        self._initialized = False

    @property
    def view(self) -> ProgressView:
        return replace(self._view)

    def note_no_observation(self) -> ProgressView:
        """记录本次检查没有新证据，不改变重复计数或检查节拍。"""
        self._view = replace(self._view, last_kind="no_observation")
        return self.view

    def observe(
        self,
        observation_sequence: int,
        phase: str,
        watermark: int,
        fingerprint: str,
        *,
        observed_at: float | None = None,
    ) -> ProgressView:
        if type(observation_sequence) is not int or observation_sequence < 1:
            raise ValueError("观测序号必须是正整数")
        if phase not in self._instruction.phase_check_intervals:
            raise ValueError(f"指令未定义阶段 {phase!r}")
        if type(watermark) is not int or watermark < 0:
            raise ValueError("进度水位必须是非负整数")
        if not isinstance(fingerprint, str) or not fingerprint:
            raise ValueError("工作指纹必须是非空文本")
        now = self._clock() if observed_at is None else observed_at
        if not math.isfinite(now):
            raise ValueError("观测时刻必须是有限数")

        if observation_sequence <= self._view.last_observation_sequence:
            kind = ("duplicate_read" if observation_sequence ==
                    self._view.last_observation_sequence else "out_of_order")
            self._view = replace(self._view, last_kind=kind)
            return self.view
        if self._initialized and watermark < self._view.watermark:
            self._view = replace(self._view, last_kind="watermark_regressed")
            return self.view

        progressed = (
            not self._initialized
            or phase != self._view.phase
            or watermark > self._view.watermark
            or fingerprint != self._view.fingerprint
        )
        repeats = 0 if progressed else self._view.consecutive_repeats + 1
        kind = "progress" if progressed else "repeat"
        candidate = ProgressView(
            phase=phase,
            watermark=watermark,
            fingerprint=fingerprint,
            consecutive_repeats=repeats,
            last_observation_sequence=observation_sequence,
            last_kind=kind,
        )
        due = self._next_check(self._instruction, phase, candidate, now)
        if not math.isfinite(due) or due <= now:
            raise ValueError("下一次检查必须晚于当前时刻")
        self._view = replace(candidate, next_check_at=due)
        self._initialized = True
        return self.view


_EXECUTION_INSTRUCTION = ProgressInstruction(
    "synthetic-execution",
    {
        "launch": (0.04, 0.10, 0.20),
        "model_tool": (0.03, 0.08, 0.16),
        "tool": (0.02, 0.06, 0.12),
        "model_final": (0.03, 0.08, 0.16),
        "receipt": (0.02, 0.05, 0.10),
    },
)
_BACKUP_INSTRUCTION = ProgressInstruction(
    "synthetic-backup",
    {
        "launch": (0.07, 0.15, 0.30),
        "model_tool": (0.05, 0.12, 0.24),
        "tool": (0.04, 0.10, 0.20),
        "model_final": (0.05, 0.12, 0.24),
        "receipt": (0.04, 0.09, 0.18),
    },
)


@dataclass
class _WorkerSlot:
    worker_id: str
    index: int
    role: str
    state: str = "idle"
    process: subprocess.Popen | None = None
    pid: int | None = None
    returncode: int | None = None
    alive: bool = False
    launch_started_at: float | None = None
    launch_duration_seconds: float | None = None
    finished_at: float | None = None
    user_marker: str = ""
    session_id: str = ""
    intent_id: str = ""
    error: str = ""
    verified: bool = False
    receipt: dict | None = None
    progress_path: Path | None = None
    progress_offset: int = 0
    child_progress_sequence: int = 0
    observation_sequence: int = 0
    progress: ProgressMonitor | None = None


_CHILD_SOURCE = r'''
import hashlib
import json
import os
import sys
import time
from pathlib import Path

WORKERS = tuple("worker-%d" % i for i in range(1, 6))
TOOL_NAME = "read_fixed_smoke_fixture"
CALL_ID = "smoke-fixed-call-id"

def write_json_once(path, value):
    with open(path, "x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=True, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())

def main():
    config = json.load(sys.stdin)
    worker_id = config["worker_id"]
    generation_id = config["generation_id"]
    run_root = Path(config["run_root"]).resolve()
    cwd = Path.cwd().resolve()
    if worker_id not in WORKERS or cwd != (run_root / worker_id).resolve():
        raise RuntimeError("worker scope mismatch")
    if config["slot"] != WORKERS.index(worker_id) + 1:
        raise RuntimeError("worker slot mismatch")
    source_root = Path(config["source_root"]).resolve()
    if source_root.name != "src" or source_root.parent.name != "harness":
        raise RuntimeError("runtime import root mismatch")
    package_root = Path(config["package_root"]).resolve()
    if package_root.name not in ("site-packages", "dist-packages"):
        raise RuntimeError("runtime dependency root mismatch")
    sys.path.insert(0, str(source_root))
    if package_root.is_dir():
        sys.path.insert(1, str(package_root))

    failure_path = cwd / "failure.json"
    progress_path = cwd / "progress.jsonl"
    receipt_path = cwd / "receipt.json"
    sequence = 0
    user_marker = config["user_marker"]

    def emit(phase, detail):
        nonlocal sequence
        sequence += 1
        digest = hashlib.sha256(
            (phase + "\0" + user_marker + "\0" + detail).encode("utf-8")
        ).hexdigest()
        event = {
            "generation_id": generation_id,
            "worker_id": worker_id,
            "event_id": "%s:%s:%d" % (generation_id, worker_id, sequence),
            "sequence": sequence,
            "watermark": sequence,
            "phase": phase,
            "fingerprint": digest,
        }
        with open(progress_path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(event, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    # Import before announcing readiness so every worker crosses the barrier
    # with imports done; otherwise one fast worker can finish its runtime
    # before a slower sibling even reaches runtime_started_ns.
    from oi_core import AgentRuntime, ModelResponse, ToolCall, ToolEffect, ToolResult, ToolSpec
    from oi_core.policy import AllowAllPolicy

    try:
        with open(progress_path, "x", encoding="utf-8"):
            pass
        ready_path = run_root / (worker_id + ".ready")
        with open(ready_path, "x", encoding="ascii") as stream:
            stream.write("ready")
        gate_path = run_root / "launch.gate"
        deadline = time.monotonic() + 8.0
        while not gate_path.is_file():
            if time.monotonic() >= deadline:
                raise TimeoutError("launch gate timeout")
            time.sleep(0.005)
        while not all((run_root / (name + ".ready")).is_file() for name in WORKERS):
            if time.monotonic() >= deadline:
                raise TimeoutError("worker barrier timeout")
            time.sleep(0.005)

        emit("launch", "all-workers-ready")

        class ScriptModel:
            def __init__(self):
                self.calls = 0
                self.elapsed = 0.0
                self.user_marker = ""
                self.tool_marker = ""
                self.tool_result_call_id = ""
                self.final_text = ""

            def complete(self, messages):
                start = time.perf_counter()
                self.calls += 1
                try:
                    time.sleep(0.02)
                    if self.calls == 1:
                        users = [message for message in messages
                                 if message.get("role") == "user"]
                        self.user_marker = str(users[-1].get("content", ""))
                        if self.user_marker != user_marker:
                            raise RuntimeError("user marker mismatch")
                        emit("model_tool", self.user_marker)
                        call = ToolCall(id=CALL_ID, name=TOOL_NAME, arguments={})
                        history = ({
                            "role": "assistant",
                            "content": "requesting fixed local fixture",
                            "tool_calls": [{
                                "id": CALL_ID,
                                "type": "function",
                                "function": {"name": TOOL_NAME, "arguments": "{}"},
                            }],
                        },)
                        return ModelResponse(
                            text="requesting fixed local fixture",
                            tool_calls=(call,), history_items=history,
                            finish_reason="tool_calls",
                        )
                    if self.calls != 2:
                        raise RuntimeError("unexpected model call count")
                    tool_messages = [message for message in messages
                                     if message.get("role") == "tool"]
                    if len(tool_messages) != 1:
                        raise RuntimeError("tool result missing or duplicated")
                    self.tool_result_call_id = str(
                        tool_messages[0].get("tool_call_id", ""))
                    if self.tool_result_call_id != CALL_ID:
                        raise RuntimeError("tool result call id mismatch")
                    self.tool_marker = str(tool_messages[0].get("content", ""))
                    if self.tool_marker != "tool:" + user_marker:
                        raise RuntimeError("tool marker mismatch")
                    emit("model_final", self.tool_marker)
                    self.final_text = "assistant:%s|%s" % (
                        self.user_marker, self.tool_marker)
                    return ModelResponse(
                        text=self.final_text,
                        history_items=({"role": "assistant", "content": self.final_text},),
                    )
                finally:
                    self.elapsed += time.perf_counter() - start

            @staticmethod
            def format_tool_results(results):
                return tuple({
                    "role": "tool",
                    "tool_call_id": result.call_id,
                    "name": result.name,
                    "content": result.output,
                } for result in results)

        class FixedReadTool:
            def __init__(self):
                self.calls = 0
                self.elapsed = 0.0
                self.output = ""

            def execute(self, call):
                start = time.perf_counter()
                self.calls += 1
                try:
                    if call.id != CALL_ID or call.name != TOOL_NAME or dict(call.arguments):
                        raise RuntimeError("unexpected fixed-tool call")
                    if Path.cwd().resolve() != cwd:
                        raise RuntimeError("tool cwd mismatch")
                    fixture = (cwd / "fixture.txt").read_text(encoding="utf-8")
                    if fixture != user_marker:
                        raise RuntimeError("fixture marker mismatch")
                    self.output = "tool:" + fixture
                    emit("tool", self.output)
                    return ToolResult(call_id=call.id, name=call.name, output=self.output)
                finally:
                    self.elapsed += time.perf_counter() - start

        model = ScriptModel()
        tool = FixedReadTool()
        spec = ToolSpec(
            name=TOOL_NAME,
            read_only=True,
            effect=ToolEffect.READ,
            retry_safe=True,
            max_output_chars=512,
        )
        runtime = AgentRuntime(
            model,
            tool,
            [{"role": "user", "content": user_marker}],
            tool_specs={TOOL_NAME: spec},
            policy=AllowAllPolicy(),
            max_turns=3,
            session_id=config["session_id"],
            task_id=config["task_id"],
            start_input_id=config["intent_id"],
            workspace=str(cwd),
        )
        runtime_started_ns = time.monotonic_ns()
        runtime_started = time.perf_counter()
        result = runtime.run()
        runtime_elapsed = time.perf_counter() - runtime_started
        runtime_finished_ns = time.monotonic_ns()
        assistant_messages = [message for message in result.messages
                              if message.get("role") == "assistant"
                              and message.get("content")]
        if not assistant_messages or assistant_messages[-1].get("content") != model.final_text:
            raise RuntimeError("assistant marker absent from runtime result")
        if result.status.value != "completed" or model.calls != 2 or tool.calls != 1:
            raise RuntimeError("runtime did not complete the fixed model/tool/model cycle")

        emit("receipt", model.final_text)
        receipt = {
            "schema_version": 1,
            "source": "worker_smoke",
            "generation_id": generation_id,
            "worker_id": worker_id,
            "slot": config["slot"],
            "role": config["role"],
            "pid": os.getpid(),
            "cwd": str(cwd),
            "session_id": config["session_id"],
            "intent_id": config["intent_id"],
            "task_id": config["task_id"],
            "run_status": result.status.value,
            "markers": {
                "user": model.user_marker,
                "tool": tool.output,
                "assistant": assistant_messages[-1]["content"],
            },
            "tool_call_ids": [CALL_ID],
            "tool_result_call_ids": [model.tool_result_call_id],
            "counts": {"model": model.calls, "tool": tool.calls},
            "timings": {
                "runtime_seconds": runtime_elapsed,
                "model_seconds": model.elapsed,
                "tool_seconds": tool.elapsed,
                "runtime_started_monotonic_ns": runtime_started_ns,
                "runtime_finished_monotonic_ns": runtime_finished_ns,
            },
            "token_usage": {
                "input": None,
                "output": None,
                "note": "脚本模型未提供 token 用量",
            },
        }
        write_json_once(receipt_path, receipt)
    except BaseException as exc:
        try:
            write_json_once(failure_path, {
                "schema_version": 1,
                "generation_id": generation_id,
                "worker_id": worker_id,
                "slot": config["slot"],
                "error_type": type(exc).__name__,
                "error_name": getattr(exc, "name", ""),
                "error_key": str(exc.args[0]) if isinstance(exc, KeyError)
                and exc.args else "",
                "error_detail": str(exc)[:200],
            })
        except BaseException:
            pass
        raise

main()
'''


class WorkerSmoke:
    """固定五进程的本机合成夹具，不接受命令、任务文本、URL 或平台配置。

    参数仅用于限制本夹具的单槽运行上限与关闭等待时间。
    每个实例只启动一个代次；证据保存在 ``run_dir``，close 不删除它。
    """

    def __init__(
        self,
        *,
        timeout_seconds: float = 20.0,
        shutdown_grace_seconds: float = 0.5,
    ) -> None:
        if (type(timeout_seconds) not in (int, float)
                or not math.isfinite(timeout_seconds)
                or not 0.05 <= timeout_seconds <= 300):
            raise ValueError("timeout_seconds 必须在 0.05 到 300 秒之间")
        if (type(shutdown_grace_seconds) not in (int, float)
                or not math.isfinite(shutdown_grace_seconds)
                or not 0 <= shutdown_grace_seconds <= 10):
            raise ValueError("shutdown_grace_seconds 必须在 0 到 10 秒之间")
        self.timeout_seconds = float(timeout_seconds)
        self.shutdown_grace_seconds = float(shutdown_grace_seconds)
        self._lock = threading.RLock()
        self._generation_id: str | None = None
        self._run_dir: Path | None = None
        self._started = False
        self._closed = False
        self._state = "idle"
        self._start_time_utc: str | None = None
        self._finish_time_utc: str | None = None
        self._terminal_override: str | None = None
        self._slots = {
            worker_id: _WorkerSlot(
                worker_id=worker_id,
                index=index,
                role="execution" if index <= 3 else "backup",
            )
            for index, worker_id in enumerate(WORKER_IDS, start=1)
        }

    @property
    def run_dir(self) -> Path | None:
        with self._lock:
            return self._run_dir

    def start(self) -> dict:
        """建立独占运行目录，并启动固定的 worker-1 至 worker-5。"""
        with self._lock:
            if self._started or self._closed:
                raise RuntimeError("WorkerSmoke 实例只能 start 一次")
            self._started = True
            self._generation_id = uuid.uuid4().hex
            self._start_time_utc = _utc_now()
            self._state = "starting"
            try:
                self._run_dir = Path(tempfile.mkdtemp(prefix="oi-worker-smoke-"))
                try:
                    os.chmod(self._run_dir, 0o700)
                except OSError:
                    pass
                self._prepare_slots_locked()
                self._launch_slots_locked()
                if self._state != "failed":
                    gate = self._run_dir / "launch.gate"
                    with gate.open("xb"):
                        pass
                    self._state = "running"
            except Exception as exc:
                if self._state != "failed":
                    slot = next((item for item in self._slots.values()
                                 if item.state in ("preparing", "idle")),
                                self._slots[WORKER_IDS[0]])
                    self._fail_start_locked(slot, exc)
            self._recompute_state_locked()
            return self._snapshot_locked()

    def poll(self) -> dict:
        """刷新子进程退出、回执和进度事件；只回收本实例持有的进程。"""
        with self._lock:
            if self._state != "running" or self._closed:
                return self._snapshot_locked()
            now = time.monotonic()
            for slot in self._slots.values():
                if slot.state != "running" or slot.process is None:
                    continue
                self._consume_progress_locked(slot, now)
                if slot.state != "running":
                    self._terminate_slot_locked(slot)
                    continue
                returncode = slot.process.poll()
                if returncode is None:
                    slot.alive = True
                    if (slot.launch_started_at is not None
                            and now - slot.launch_started_at >= self.timeout_seconds):
                        slot.state = "timed_out"
                        slot.error = "runtime_timeout"
                        slot.finished_at = now
                        slot.alive = False
                        self._terminate_slot_locked(slot)
                    else:
                        self._check_live_progress_locked(slot, now)
                    continue

                slot.returncode = returncode
                slot.alive = False
                slot.finished_at = now
                if returncode == 0:
                    try:
                        receipt = self._load_and_validate_receipt_locked(slot)
                    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
                        slot.state = "failed"
                        slot.error = f"invalid_receipt:{type(exc).__name__}"
                    else:
                        slot.receipt = receipt
                        slot.verified = True
                        slot.state = "completed"
                else:
                    slot.state = "failed"
                    slot.error = self._read_child_failure_locked(slot, returncode)
            self._recompute_state_locked()
            return self._snapshot_locked()

    def snapshot(self) -> dict:
        """返回缓存状态副本；不轮询进程、不读取文件，也不推进进度。"""
        with self._lock:
            return self._snapshot_locked()

    def close(self) -> dict:
        """终止并回收本实例启动的进程句柄，保留全部合成证据。"""
        with self._lock:
            if self._closed:
                return self._snapshot_locked()
            self._closed = True
            if self._state in ("running", "starting"):
                for slot in self._slots.values():
                    if slot.process is not None and slot.state == "running":
                        slot.state = "cancelled"
                        slot.error = "closed_by_owner"
                        slot.alive = False
                        slot.finished_at = time.monotonic()
                        self._terminate_slot_locked(slot)
                    elif slot.process is None and slot.state in ("idle", "preparing"):
                        slot.state = "not_started"
                self._terminal_override = "cancelled"
                self._state = "cancelled"
                self._finish_time_utc = _utc_now()
            return self._snapshot_locked()

    def _prepare_slots_locked(self) -> None:
        assert self._run_dir is not None and self._generation_id is not None
        for slot in self._slots.values():
            slot_dir = self._run_dir / slot.worker_id
            slot.state = "preparing"
            slot_dir.mkdir()
            slot.user_marker = (
                f"synthetic-user:{self._generation_id}:{slot.worker_id}:{uuid.uuid4().hex}"
            )
            slot.session_id = f"session:{self._generation_id}:{slot.worker_id}"
            slot.intent_id = f"intent:{self._generation_id}:{slot.worker_id}:{uuid.uuid4().hex}"
            with (slot_dir / FIXTURE_NAME).open("x", encoding="utf-8") as stream:
                stream.write(slot.user_marker)
            slot.progress_path = slot_dir / PROGRESS_NAME

    def _launch_slots_locked(self) -> None:
        assert self._run_dir is not None and self._generation_id is not None
        source_root = Path(__file__).resolve().parents[2] / "src"
        for slot in self._slots.values():
            slot_dir = self._run_dir / slot.worker_id
            config = {
                "generation_id": self._generation_id,
                "worker_id": slot.worker_id,
                "slot": slot.index,
                "role": slot.role,
                "user_marker": slot.user_marker,
                "session_id": slot.session_id,
                "intent_id": slot.intent_id,
                "task_id": f"task:{self._generation_id}:{slot.worker_id}",
                "run_root": str(self._run_dir),
                "source_root": str(source_root),
                "package_root": str(Path(site.getusersitepackages()).resolve()),
            }
            launch_started = time.monotonic()
            slot.launch_started_at = launch_started
            slot.progress = ProgressMonitor(
                _EXECUTION_INSTRUCTION if slot.role == "execution"
                else _BACKUP_INSTRUCTION,
            )
            try:
                process = subprocess.Popen(
                    [sys.executable, "-I", "-B", "-X", "utf8", "-c", _CHILD_SOURCE],
                    cwd=str(slot_dir),
                    env=self._child_environment(slot_dir),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    close_fds=True,
                )
                slot.process = process
                slot.pid = process.pid
                slot.state = "running"
                slot.alive = True
                assert process.stdin is not None
                process.stdin.write(json.dumps(config, ensure_ascii=True))
                process.stdin.close()
                slot.launch_duration_seconds = time.monotonic() - launch_started
            except Exception as exc:
                self._fail_start_locked(slot, exc)
                return

    @staticmethod
    def _child_environment(slot_dir: Path) -> dict[str, str]:
        environment: dict[str, str] = {}
        if os.name == "nt":
            system_root = os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR")
            for name in ("SYSTEMROOT", "WINDIR"):
                value = os.environ.get(name)
                if value:
                    environment[name] = value
            if system_root:
                environment["PATH"] = os.pathsep.join((
                    str(Path(system_root) / "System32"), system_root,
                ))
            environment["TEMP"] = str(slot_dir)
            environment["TMP"] = str(slot_dir)
        else:
            environment["TMPDIR"] = str(slot_dir)
            environment["PATH"] = ""
        return environment

    def _fail_start_locked(self, slot: _WorkerSlot, exc: BaseException) -> None:
        slot.state = "failed"
        slot.error = f"process_start_failed:{type(exc).__name__}"
        slot.alive = False
        slot.finished_at = time.monotonic()
        for other in self._slots.values():
            if other is slot:
                continue
            if other.process is not None and other.state == "running":
                other.state = "cancelled"
                other.error = "sibling_start_failed"
                other.alive = False
                other.finished_at = time.monotonic()
                self._terminate_slot_locked(other)
            elif other.process is None and other.state in ("idle", "preparing"):
                other.state = "not_started"
        if slot.process is not None:
            self._terminate_slot_locked(slot)
        self._terminal_override = "failed"
        self._state = "failed"
        self._finish_time_utc = _utc_now()

    def _terminate_slot_locked(self, slot: _WorkerSlot) -> None:
        process = slot.process
        if process is None:
            return
        if process.stdin is not None and not process.stdin.closed:
            try:
                process.stdin.close()
            except OSError:
                pass
        try:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=self.shutdown_grace_seconds)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.wait(timeout=max(self.shutdown_grace_seconds, 0.1))
            except subprocess.TimeoutExpired:
                pass
        except OSError:
            pass
        slot.returncode = process.poll()

    def _consume_progress_locked(self, slot: _WorkerSlot, now: float) -> bool:
        if slot.progress_path is None or slot.progress is None:
            return False
        try:
            with slot.progress_path.open("rb") as stream:
                stream.seek(slot.progress_offset)
                chunk = stream.read()
        except FileNotFoundError:
            return False
        complete = 0
        found = False
        for line in chunk.splitlines(keepends=True):
            if not line.endswith(b"\n"):
                break
            try:
                event = json.loads(line.decode("utf-8"))
                expected_sequence = slot.child_progress_sequence + 1
                if (
                    event.get("generation_id") != self._generation_id
                    or event.get("worker_id") != slot.worker_id
                    or event.get("sequence") != expected_sequence
                    or event.get("watermark") != expected_sequence
                    or event.get("event_id") !=
                    f"{self._generation_id}:{slot.worker_id}:{expected_sequence}"
                    or event.get("phase") not in _PHASES
                    or not isinstance(event.get("fingerprint"), str)
                    or not _HEX_DIGEST.fullmatch(event["fingerprint"])
                ):
                    raise ValueError("progress evidence mismatch")
            except (UnicodeDecodeError, json.JSONDecodeError, AttributeError, ValueError, TypeError):
                slot.state = "failed"
                slot.error = "invalid_progress_evidence"
                slot.finished_at = now
                return found
            slot.observation_sequence += 1
            slot.progress.observe(
                slot.observation_sequence,
                event["phase"],
                event["watermark"],
                event["fingerprint"],
                observed_at=now,
            )
            slot.child_progress_sequence = expected_sequence
            found = True
            complete += len(line)
        slot.progress_offset += complete
        return found

    @staticmethod
    def _check_live_progress_locked(slot: _WorkerSlot, now: float) -> None:
        if slot.progress is None:
            return
        current = slot.progress.view
        if current.next_check_at is not None and now >= current.next_check_at:
            slot.observation_sequence += 1
            phase = current.phase or "launch"
            fingerprint = current.fingerprint or "process-alive"
            slot.progress.observe(
                slot.observation_sequence,
                phase,
                current.watermark,
                fingerprint,
                observed_at=now,
            )
        else:
            slot.progress.note_no_observation()

    def _load_and_validate_receipt_locked(self, slot: _WorkerSlot) -> dict:
        assert self._run_dir is not None and self._generation_id is not None
        receipt_path = self._run_dir / slot.worker_id / RECEIPT_NAME
        with receipt_path.open("r", encoding="utf-8") as stream:
            receipt = json.load(stream)
        marker = slot.user_marker
        expected_assistant = f"assistant:{marker}|tool:{marker}"
        if (
            receipt.get("schema_version") != 1
            or receipt.get("source") != SOURCE
            or receipt.get("generation_id") != self._generation_id
            or receipt.get("worker_id") != slot.worker_id
            or receipt.get("slot") != slot.index
            or receipt.get("role") != slot.role
            or receipt.get("pid") != slot.pid
            or receipt.get("cwd") != str((self._run_dir / slot.worker_id).resolve())
            or receipt.get("session_id") != slot.session_id
            or receipt.get("intent_id") != slot.intent_id
            or receipt.get("run_status") != "completed"
            or receipt.get("markers") != {
                "user": marker,
                "tool": f"tool:{marker}",
                "assistant": expected_assistant,
            }
            or receipt.get("tool_call_ids") != [CALL_ID]
            or receipt.get("tool_result_call_ids") != [CALL_ID]
            or receipt.get("counts") != {"model": 2, "tool": 1}
            or receipt.get("token_usage") != {
                "input": None,
                "output": None,
                "note": "脚本模型未提供 token 用量",
            }
        ):
            raise ValueError("receipt identity, marker, or count mismatch")
        timings = receipt.get("timings")
        if not isinstance(timings, dict):
            raise ValueError("receipt timings missing")
        for key in ("runtime_seconds", "model_seconds", "tool_seconds"):
            value = timings.get(key)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError(f"invalid timing {key}")
        started = timings.get("runtime_started_monotonic_ns")
        finished = timings.get("runtime_finished_monotonic_ns")
        if type(started) is not int or type(finished) is not int or finished < started:
            raise ValueError("invalid runtime interval")
        return receipt

    def _read_child_failure_locked(self, slot: _WorkerSlot, returncode: int) -> str:
        assert self._run_dir is not None
        path = self._run_dir / slot.worker_id / FAILURE_NAME
        try:
            with path.open("r", encoding="utf-8") as stream:
                failure = json.load(stream)
            if (
                failure.get("generation_id") == self._generation_id
                and failure.get("worker_id") == slot.worker_id
                and failure.get("slot") == slot.index
                and isinstance(failure.get("error_type"), str)
            ):
                module_name = failure.get("error_name") or ""
                error_key = failure.get("error_key") or ""
                detail_value = module_name or error_key
                detail = f":{detail_value}" if detail_value else ""
                return f"child_failed:{failure['error_type']}{detail}:exit_{returncode}"
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass
        return f"child_exit:{returncode}:receipt_missing"

    def _recompute_state_locked(self) -> None:
        if self._terminal_override is not None:
            self._state = self._terminal_override
            return
        states = [slot.state for slot in self._slots.values()]
        terminal = {"completed", "failed", "timed_out", "cancelled", "not_started"}
        if not all(state in terminal for state in states):
            self._state = "running" if self._started else "idle"
            return
        if any(state == "timed_out" for state in states):
            self._state = "timed_out"
        elif any(state == "failed" for state in states):
            self._state = "failed"
        elif any(state == "cancelled" for state in states):
            self._state = "cancelled"
        elif all(state == "completed" for state in states):
            self._state = "completed"
        else:
            self._state = "failed"
        self._finish_time_utc = self._finish_time_utc or _utc_now()

    def _snapshot_locked(self) -> dict:
        now = time.monotonic()
        workers = []
        for slot in self._slots.values():
            elapsed = None
            if slot.launch_started_at is not None:
                end = slot.finished_at if slot.finished_at is not None else now
                elapsed = max(0.0, end - slot.launch_started_at)
            progress = slot.progress.view if slot.progress is not None else ProgressView()
            evidence_path = f"{slot.worker_id}/{RECEIPT_NAME}"
            workers.append({
                "worker_id": slot.worker_id,
                "state": slot.state,
                "mode": "synthetic_execution" if slot.role == "execution"
                else "synthetic_backup",
                "alive": slot.alive,
                "pid": slot.pid,
                "challenge_code": f"synthetic-{slot.worker_id}",
                "intent_id": slot.intent_id or None,
                "context_tokens": None,
                "context_tokens_note": "脚本模型未提供 token 用量",
                "elapsed_seconds": elapsed,
                "launch_seconds": slot.launch_duration_seconds,
                "summary": slot.error or (
                    "五进程合成回归已校验" if slot.verified else slot.state
                ),
                "verified": slot.verified,
                "verified_markers": dict(slot.receipt["markers"])
                if slot.receipt is not None else None,
                "model_calls": slot.receipt["counts"]["model"]
                if slot.receipt is not None else None,
                "tool_calls": slot.receipt["counts"]["tool"]
                if slot.receipt is not None else None,
                "exit_code": slot.returncode,
                "evidence_path": evidence_path,
                "failure_evidence_path": f"{slot.worker_id}/{FAILURE_NAME}",
                "progress": {
                    "phase": progress.phase or None,
                    "watermark": progress.watermark,
                    "fingerprint": progress.fingerprint or None,
                    "consecutive_repeats": progress.consecutive_repeats,
                    "observation_sequence": progress.last_observation_sequence,
                    "diagnostic": progress.last_kind,
                    "next_check_at_monotonic": progress.next_check_at,
                },
            })
        return {
            "source": SOURCE,
            "state": self._state,
            "generation_id": self._generation_id,
            "run_dir": str(self._run_dir) if self._run_dir is not None else None,
            "started_at": self._start_time_utc,
            "completed_at": self._finish_time_utc,
            "closed": self._closed,
            "workers": workers,
        }


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
