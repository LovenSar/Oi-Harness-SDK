"""Safe hardware-based sizing for the local CTF Worker pool."""
from __future__ import annotations

import ctypes
import os
import re
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Mapping

from adapters.ctf.ctf_router.contracts import MAX_WORKER_SLOTS

DEFAULT_WORKER_MEMORY_MB = 256
MIN_WORKER_MEMORY_MB = 64
MAX_WORKER_MEMORY_MB = 65_536
WORKER_MEMORY_ENV = "CTF_ROUTER_WORKER_MEMORY_MB"
_INTEGER = re.compile(r"[0-9]+\Z")


@dataclass(frozen=True)
class CapacityDecision:
    """Auditable, secret-free result of an explicit or automatic sizing run."""

    requested: int | None
    effective: int
    cpu: int
    memory_available_mb: int | None
    memory_per_worker_mb: int
    cpu_limit: int
    memory_limit: int | None
    safety_limit: int
    limiting_factor: str
    source: str
    cpu_source: str
    memory_source: str
    memory_config_source: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def parse_worker_memory_mb(value: str | None) -> int:
    """Validate the optional per-Worker reservation, in MB."""
    if value is None:
        return DEFAULT_WORKER_MEMORY_MB
    if not isinstance(value, str):
        raise ValueError(f"{WORKER_MEMORY_ENV} must be an integer in the safe range")
    normalized = value.strip()
    if not normalized:
        return DEFAULT_WORKER_MEMORY_MB
    if not _INTEGER.fullmatch(normalized):
        raise ValueError(f"{WORKER_MEMORY_ENV} must be an integer in the safe range")
    parsed = int(normalized)
    if not MIN_WORKER_MEMORY_MB <= parsed <= MAX_WORKER_MEMORY_MB:
        raise ValueError(f"{WORKER_MEMORY_ENV} must be between "
                         f"{MIN_WORKER_MEMORY_MB} and {MAX_WORKER_MEMORY_MB} MB")
    return parsed


def calculate_worker_capacity(
        requested: int | None, *, cpu: int | None,
        memory_available_mb: int | None,
        memory_per_worker_mb: int = DEFAULT_WORKER_MEMORY_MB,
        safety_limit: int = MAX_WORKER_SLOTS,
        cpu_source: str = "provided",
        memory_source: str = "provided",
        memory_config_source: str = "default") -> CapacityDecision:
    """Purely calculate a bounded capacity from CPU and available memory."""
    if (isinstance(memory_per_worker_mb, bool)
            or not isinstance(memory_per_worker_mb, int)
            or not MIN_WORKER_MEMORY_MB <= memory_per_worker_mb <= MAX_WORKER_MEMORY_MB):
        raise ValueError("memory_per_worker_mb is outside the safe range")
    if (isinstance(safety_limit, bool) or not isinstance(safety_limit, int)
            or not 1 <= safety_limit <= MAX_WORKER_SLOTS):
        raise ValueError("safety_limit must be between 1 and MAX_WORKER_SLOTS")
    if requested is not None:
        if isinstance(requested, bool) or not isinstance(requested, int):
            raise ValueError("requested must be an integer, zero, or None")
        if requested < 0 or requested > safety_limit:
            raise ValueError(f"requested must be zero or between 1 and {safety_limit}")

    safe_cpu = (cpu if isinstance(cpu, int) and not isinstance(cpu, bool) and cpu > 0
                else 1)
    safe_memory = (memory_available_mb
                   if isinstance(memory_available_mb, int)
                   and not isinstance(memory_available_mb, bool)
                   and memory_available_mb >= 0 else None)
    cpu_limit = min(safe_cpu, safety_limit)
    memory_limit = (min(safety_limit,
                        max(1, safe_memory // memory_per_worker_mb))
                    if safe_memory is not None else None)

    if requested not in (None, 0):
        effective = requested
        limiting_factor = "explicit"
        source = "explicit"
    else:
        effective = min(cpu_limit, memory_limit or safety_limit, safety_limit)
        source = "auto"
        if (effective == safety_limit and safe_cpu >= safety_limit
                and (memory_limit is None or memory_limit >= safety_limit)):
            limiting_factor = "safety_limit"
        elif cpu_limit == effective and (memory_limit is None
                                         or cpu_limit <= memory_limit):
            limiting_factor = "cpu"
        else:
            limiting_factor = "memory"

    return CapacityDecision(
        requested=requested, effective=max(1, effective), cpu=safe_cpu,
        memory_available_mb=safe_memory,
        memory_per_worker_mb=memory_per_worker_mb, cpu_limit=cpu_limit,
        memory_limit=memory_limit, safety_limit=safety_limit,
        limiting_factor=limiting_factor, source=source,
        cpu_source=cpu_source, memory_source=memory_source,
        memory_config_source=memory_config_source)


def _probe_cpu_count() -> tuple[int, str]:
    process_cpu_count = getattr(os, "process_cpu_count", None)
    if callable(process_cpu_count):
        try:
            value = process_cpu_count()
            if isinstance(value, int) and value > 0:
                return value, "os.process_cpu_count"
        except Exception:
            pass
    try:
        value = os.cpu_count()
        if isinstance(value, int) and value > 0:
            return value, "os.cpu_count"
    except Exception:
        pass
    try:
        import psutil

        value = psutil.cpu_count(logical=True)
        if isinstance(value, int) and value > 0:
            return value, "psutil.cpu_count"
    except Exception:
        pass
    return 1, "fallback"


def _probe_windows_available_memory() -> int | None:
    class MemoryStatus(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        function = kernel32.GlobalMemoryStatusEx
        function.argtypes = [ctypes.POINTER(MemoryStatus)]
        function.restype = ctypes.c_int
        status = MemoryStatus()
        status.dwLength = ctypes.sizeof(status)
        if not function(ctypes.byref(status)):
            return None
        return int(status.ullAvailPhys // (1024 * 1024))
    except Exception:
        return None


def _probe_proc_available_memory() -> int | None:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return int(parts[1]) // 1024
                return None
    except Exception:
        return None
    return None


def _probe_available_memory() -> tuple[int | None, str]:
    try:
        import psutil

        available = psutil.virtual_memory().available
        if isinstance(available, int) and available >= 0:
            return available // (1024 * 1024), "psutil.available"
    except Exception:
        pass
    if os.name == "nt":
        available = _probe_windows_available_memory()
        if available is not None:
            return available, "GlobalMemoryStatusEx"
    if os.name == "posix":
        available = _probe_proc_available_memory()
        if available is not None:
            return available, "/proc/meminfo.MemAvailable"
    return None, "unavailable"


def resolve_worker_capacity(
        requested: int | None = 0, *,
        environ: Mapping[str, str] | None = None) -> CapacityDecision:
    """Probe hardware defensively and fall back to a safe one-Worker pool."""
    env = os.environ if environ is None else environ
    memory_config_source = "default"
    try:
        raw_memory_config = env.get(WORKER_MEMORY_ENV)
        configured_memory = parse_worker_memory_mb(raw_memory_config)
        if raw_memory_config is not None and raw_memory_config.strip():
            memory_config_source = "environment"
    except (AttributeError, TypeError, ValueError):
        configured_memory = DEFAULT_WORKER_MEMORY_MB
        memory_config_source = "invalid_environment_defaulted"

    try:
        cpu, cpu_source = _probe_cpu_count()
    except Exception:
        cpu, cpu_source = 1, "fallback"
    try:
        available_memory_mb, memory_source = _probe_available_memory()
    except Exception:
        available_memory_mb, memory_source = None, "unavailable"
    try:
        decision = calculate_worker_capacity(
            requested, cpu=cpu, memory_available_mb=available_memory_mb,
            memory_per_worker_mb=configured_memory, cpu_source=cpu_source,
            memory_source=memory_source,
            memory_config_source=memory_config_source)
        if requested in (None, 0) and available_memory_mb is None:
            return replace(decision, effective=1, limiting_factor="probe_fallback")
        return decision
    except Exception:
        # Hardware inspection must never prevent Router startup. Invalid
        # explicit values remain an input error; the probes themselves fail
        # closed above, so only normalize pathological probe results here.
        if requested not in (None, 0):
            raise
        return calculate_worker_capacity(
            0, cpu=1, memory_available_mb=None,
            memory_per_worker_mb=DEFAULT_WORKER_MEMORY_MB,
            cpu_source="fallback", memory_source="unavailable",
            memory_config_source=memory_config_source)


__all__ = [
    "CapacityDecision", "DEFAULT_WORKER_MEMORY_MB", "MAX_WORKER_MEMORY_MB",
    "MIN_WORKER_MEMORY_MB", "WORKER_MEMORY_ENV", "calculate_worker_capacity",
    "parse_worker_memory_mb", "resolve_worker_capacity",
]
