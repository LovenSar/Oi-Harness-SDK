"""Keep Windows shell descendants tied to the tool invocation."""
from __future__ import annotations

import ctypes
import os
from ctypes import wintypes


# The gate keeps the shell from starting descendants before its job is set up.
# If the owner exits before releasing it, EOF makes the gate exit as well.
WINDOWS_SHELL_GATE = (
    "import subprocess,sys\n"
    "if sys.stdin.buffer.read(1) != b'\\n': sys.exit(125)\n"
    "raise SystemExit(subprocess.call([sys.argv[1], '-c', sys.argv[2]], "
    "stdin=subprocess.DEVNULL, "
    "creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)))\n"
)


_KERNEL32: object | None = None
_KERNEL32_FACTORY: object | None = None


def _windows_kernel32():
    """Load and configure kernel32 once; tests patching WinDLL get a fresh fake."""
    global _KERNEL32, _KERNEL32_FACTORY
    factory = ctypes.WinDLL
    if _KERNEL32 is not None and _KERNEL32_FACTORY is factory:
        return _KERNEL32
    kernel = factory("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel.SetInformationJobObject.restype = wintypes.BOOL
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.TerminateJobObject.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    _KERNEL32 = kernel
    _KERNEL32_FACTORY = factory
    return kernel


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("per_process_user_time", ctypes.c_longlong),
        ("per_job_user_time", ctypes.c_longlong),
        ("flags", wintypes.DWORD),
        ("minimum_working_set", ctypes.c_size_t),
        ("maximum_working_set", ctypes.c_size_t),
        ("active_process_limit", wintypes.DWORD),
        ("affinity", ctypes.c_size_t),
        ("priority_class", wintypes.DWORD),
        ("scheduling_class", wintypes.DWORD),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in (
        "read_operations", "write_operations", "other_operations",
        "read_bytes", "write_bytes", "other_bytes")]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", _BasicLimits),
        ("io", _IoCounters),
        ("process_memory_limit", ctypes.c_size_t),
        ("job_memory_limit", ctypes.c_size_t),
        ("peak_process_memory", ctypes.c_size_t),
        ("peak_job_memory", ctypes.c_size_t),
    ]


class WindowsProcessJob:
    """Close the shell's entire job, even if its parent exited first."""

    def __init__(self, kernel, handle):
        self._kernel = kernel
        self._handle = handle

    @classmethod
    def attach(cls, pid: int, *, process_handle=None) -> WindowsProcessJob | None:
        if os.name != "nt":
            return None
        kernel = _windows_kernel32()
        job = kernel.CreateJobObjectW(None, None)
        if not job:
            return None
        attached = False
        owned_process_handle = process_handle is None
        handle = process_handle
        try:
            limits = _ExtendedLimits()
            limits.basic.flags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel.SetInformationJobObject(
                    job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                return None
            if owned_process_handle:
                handle = kernel.OpenProcess(0x0101, False, int(pid))
            if not handle or not kernel.AssignProcessToJobObject(job, handle):
                return None
            attached = True
            return cls(kernel, job)
        finally:
            if owned_process_handle and handle:
                kernel.CloseHandle(handle)
            if not attached:
                kernel.CloseHandle(job)

    @classmethod
    def attach_process(cls, process) -> WindowsProcessJob | None:
        """Attach using multiprocessing's stable process handle, not a PID lookup."""
        if os.name != "nt":
            return None
        popen = getattr(process, "_popen", None)
        handle = getattr(popen, "_handle", None)
        pid = getattr(process, "pid", None)
        if handle is None or pid is None:
            return None
        return cls.attach(int(pid), process_handle=handle)

    def close(self, timeout_ms: int = 5000) -> bool:
        """Terminate remaining members and retain the handle if wait timed out."""
        if not self._handle:
            return True
        handle = self._handle
        completed = self._kernel.WaitForSingleObject(handle, 0) == 0
        if not completed:
            self._kernel.TerminateJobObject(handle, 125)
            completed = self._kernel.WaitForSingleObject(
                handle, max(0, int(timeout_ms))) == 0
        if not completed:
            return False
        if not self._kernel.CloseHandle(handle):
            return False
        self._handle = None
        return True
