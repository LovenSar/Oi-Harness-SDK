"""Serialize web startup and retire the previous local console and router."""
from __future__ import annotations

import datetime
import http.client
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

try:
    import psutil
except ImportError:  # The local launcher also works without optional packages.
    psutil = None


class StartupError(OSError):
    """The previous instance or the requested port could not be cleared."""


@dataclass(frozen=True)
class Process:
    pid: int
    parent: int
    started: int
    name: str
    arguments: tuple[str, ...]
    cwd: str = ""


def _processes() -> dict[int, Process]:
    if psutil is not None:
        result = {}
        for item in psutil.process_iter(["pid", "ppid", "create_time", "name", "cmdline"]):
            try:
                info = item.info
                args = tuple(info["cmdline"] or ())
                cwd = ""
                if args and any(marker in arg.lower() for arg in args for marker in (
                        "main.py", "cli.py", "local_chat.py", "ctf_router", "ctf_worker_main.py")):
                    try:
                        cwd = item.cwd()
                    except (psutil.Error, OSError):
                        pass
                result[info["pid"]] = Process(
                    info["pid"], info["ppid"], int(info["create_time"] or 0),
                    info["name"] or "", args, cwd)
            except (psutil.Error, OSError, TypeError, KeyError):
                continue
        return result
    if os.name == "nt":
        return _windows_processes()
    return _posix_processes()


def _windows_powershell() -> str:
    found = shutil.which("powershell") or shutil.which("pwsh")
    if found:
        return found
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    bundled = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return str(bundled) if bundled.is_file() else "powershell"


def _windows_processes() -> dict[int, Process]:
    script = ("[Console]::OutputEncoding = [Text.UTF8Encoding]::new(); "
              "Get-CimInstance Win32_Process | "
              "Select-Object ProcessId,ParentProcessId,Name,CommandLine,CreationDate | "
              "ConvertTo-Json -Compress")
    try:
        run = subprocess.run([_windows_powershell(), "-NoProfile", "-Command", script],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=20, check=True)
        data = json.loads(run.stdout or "[]")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise StartupError("无法查询本机进程") from exc
    if isinstance(data, dict):
        data = [data]
    result = {}
    for item in data:
        try:
            created_text = item["CreationDate"]
            windows_date = re.fullmatch(r"/Date\((-?\d+)(?:[+-]\d{4})?\)/", created_text)
            if windows_date:
                started = int(windows_date.group(1)) // 1000
            else:
                started = int(datetime.datetime.fromisoformat(created_text).timestamp())
            args = tuple(arg.strip('"') for arg in shlex.split(
                item.get("CommandLine") or "", posix=False))
            process = Process(int(item["ProcessId"]), int(item["ParentProcessId"]),
                              started, item.get("Name") or "", args)
            result[process.pid] = process
        except (KeyError, TypeError, ValueError):
            continue
    return result


def _posix_processes() -> dict[int, Process]:
    try:
        run = subprocess.run(["ps", "-axo", "pid=,ppid=,lstart=,command="],
                             capture_output=True, text=True, timeout=10, check=True,
                             env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError) as exc:
        raise StartupError("无法查询本机进程") from exc
    result = {}
    for line in run.stdout.splitlines():
        fields = line.split(maxsplit=7)
        if len(fields) != 8:
            continue
        try:
            started = int(datetime.datetime.strptime(
                " ".join(fields[2:7]), "%a %b %d %H:%M:%S %Y").timestamp())
            args = tuple(shlex.split(fields[7]))
            pid = int(fields[0])
            try:
                cwd = os.readlink(f"/proc/{pid}/cwd")
            except OSError:
                cwd = ""
            result[pid] = Process(pid, int(fields[1]), started,
                                  Path(args[0]).name if args else "", args, cwd)
        except (ValueError, OSError):
            continue
    return result


def _listeners(port: int) -> set[int]:
    """Return the pids that listen on a port.

    Every probe returns None when it cannot answer on this platform, so the
    next one can try: psutil reads the system connection table but macOS only
    lets root read another process's descriptors, /proc/net/tcp only exists on
    Linux, and lsof covers the rest.
    """
    if not port:
        return set()
    if os.name == "nt":
        try:
            run = subprocess.run(["netstat", "-ano", "-q", "-p", "tcp"],
                                 capture_output=True, text=True, errors="replace",
                                 timeout=10, check=True)
        except (OSError, subprocess.SubprocessError) as exc:
            raise StartupError("无法查询端口占用") from exc
        owners = set()
        for line in run.stdout.splitlines():
            parts = line.split()
            if (len(parts) >= 5 and parts[0].upper() == "TCP"
                    and parts[-2].upper() in {"LISTENING", "BOUND"}
                    and parts[1].rsplit(":", 1)[-1] == str(port)
                    and parts[-1].isdigit()):
                owners.add(int(parts[-1]))
        return owners
    problems = []
    for probe in (_psutil_listeners, _proc_listeners, _lsof_listeners):
        try:
            owners = probe(port)
        except StartupError as exc:
            problems.append(str(exc))
            continue
        if owners is not None:
            return owners
    raise StartupError("；".join(problems) or "无法查询端口占用")


def _psutil_listeners(port: int) -> set[int] | None:
    if psutil is None:
        return None
    if sys.platform == "darwin" and os.geteuid() != 0:
        # psutil.net_connections() walks every process and reads its file
        # descriptors; macOS refuses that for any process it does not own.
        return None
    try:
        owners = {entry.pid for entry in psutil.net_connections(kind="tcp")
                  if entry.status == psutil.CONN_LISTEN and entry.laddr
                  and entry.laddr.port == port and entry.pid is not None}
    except psutil.AccessDenied:
        return None
    except psutil.Error as exc:
        raise StartupError(f"无法查询端口占用：{exc}") from exc
    return owners | _linux_bound(port)


def _proc_listeners(port: int) -> set[int] | None:
    if not Path("/proc/net/tcp").exists():
        return None
    return _linux_listeners(port) | _linux_bound(port)


def _lsof_listeners(port: int) -> set[int]:
    if not shutil.which("lsof"):
        raise StartupError("查询端口需要安装 lsof 或 psutil")
    try:
        run = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
                             capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise StartupError("无法查询端口占用") from exc
    if run.returncode not in (0, 1):
        raise StartupError("无法查询端口占用")
    return {int(line) for line in run.stdout.splitlines() if line.isdigit()}


def _linux_bound(port: int) -> set[int]:
    """Find Linux TCP sockets that have bound but have not called listen."""
    if not Path("/proc/net/tcp").exists() or not shutil.which("ss"):
        return set()
    try:
        run = subprocess.run(["ss", "-H", "-B", "-n", "-t", "-p"],
                             capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return set()
    if run.returncode != 0:
        return set()
    owners = set()
    for line in run.stdout.splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[3].rsplit(":", 1)[-1] != str(port):
            continue
        pids = re.findall(r"\bpid=(\d+)", line)
        if not pids:
            raise StartupError(f"无法确认端口 {port} 的绑定进程")
        owners.update(map(int, pids))
    return owners


def _linux_listeners(port: int) -> set[int]:
    inodes = set()
    try:
        for name in ("tcp", "tcp6"):
            path = Path("/proc/net") / name
            if not path.exists():
                continue
            for line in path.read_text(encoding="ascii").splitlines()[1:]:
                fields = line.split()
                if (len(fields) > 9 and fields[3] == "0A"
                        and int(fields[1].rsplit(":", 1)[1], 16) == port):
                    inodes.add(fields[9])
        if not inodes:
            return set()
        found = set()
        owners = set()
        for directory in Path("/proc").iterdir():
            if not directory.name.isdigit():
                continue
            try:
                descriptors = list((directory / "fd").iterdir())
            except OSError:
                continue
            for descriptor in descriptors:
                try:
                    target = os.readlink(descriptor)
                except OSError:
                    continue
                if target.startswith("socket:[") and target.endswith("]"):
                    inode = target[8:-1]
                    if inode in inodes:
                        found.add(inode)
                        owners.add(int(directory.name))
        if found != inodes:
            raise StartupError(f"无法确认端口 {port} 的全部占用进程")
        return owners
    except (OSError, ValueError, IndexError) as exc:
        raise StartupError("无法查询端口占用") from exc


def _same_path(left: str, right: Path) -> bool:
    if not left:
        return False
    return (os.path.normcase(os.path.realpath(left))
            == os.path.normcase(os.path.realpath(str(right))))


def _project_process(process: Process, root: Path) -> bool:
    if not process.name.lower().startswith(("python", "pypy")):
        return False
    args = process.arguments
    lowered = [arg.lower().replace("\\", "/") for arg in args]
    root_text = str(root.resolve()).lower().replace("\\", "/").rstrip("/")
    cwd_matches = _same_path(process.cwd, root)
    for index, arg in enumerate(lowered):
        is_main = arg in ("main.py", root_text + "/main.py", "harness/tools/cli.py", root_text + "/harness/tools/cli.py")
        is_chat = arg == "harness/tools/local_chat.py" or arg == root_text + "/tools/local_chat.py"
        if not (is_main or is_chat) or not (cwd_matches or arg.startswith(root_text + "/")):
            continue
        tail = lowered[index + 1:]
        return ((is_main and not tail) or
                (is_main and tail[0] == "chat" and "--web" in tail) or
                (is_chat and "--web" in tail))
    command = " ".join(lowered)
    if not cwd_matches and root_text + "/_temp/" not in command:
        return False
    return ("adapters.ctf.ctf_router" in lowered or
            "adapters.ctf.ctf_router.watchdog" in lowered or
            any(arg.endswith("/ctf_worker_main.py") for arg in lowered))


def _looks_like_chat(port: int) -> bool:
    try:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.3)
        try:
            connection.request("GET", "/")
            response = connection.getresponse()
            body = response.read(256 * 1024)
        finally:
            connection.close()
        return (response.status == 200 and b'id="sessions"' in body
                and b'id="traceTimeline"' in body and b'id="diagPanel"' in body)
    except (OSError, http.client.HTTPException):
        return False


def _descendants(root_pid: int, processes: dict[int, Process]) -> set[int]:
    found = {root_pid}
    while True:
        more = {p.pid for p in processes.values() if p.parent in found} - found
        if not more:
            return found
        found.update(more)


def _protected(processes: dict[int, Process]) -> set[int]:
    result = set()
    pid = os.getpid()
    while pid and pid not in result:
        result.add(pid)
        process = processes.get(pid)
        pid = process.parent if process else 0
    return result


def _process_state(pid: int) -> str:
    """Return the ps state code of a process, for hosts without /proc."""
    try:
        run = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return run.stdout.strip()


def _alive(pid: int) -> bool:
    if psutil is not None:
        try:
            process = psutil.Process(pid)
            return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return False
        except psutil.Error:
            return True
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5
        try:
            code = wintypes.DWORD()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value == 259)
        finally:
            kernel.CloseHandle(handle)
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        if stat.rsplit(")", 1)[1].split()[0] == "Z":
            return False
    except (OSError, IndexError):
        pass
    if _process_state(pid).startswith("Z"):
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _same_process(process: Process) -> bool:
    """Do not act on a PID that has been recycled since the snapshot."""
    if not process.started:
        raise StartupError(f"无法确认进程 {process.pid} 的身份")
    if psutil is not None:
        try:
            current = psutil.Process(process.pid)
            return int(current.create_time()) == process.started and _alive(process.pid)
        except psutil.NoSuchProcess:
            return False
        except psutil.Error as exc:
            raise StartupError(f"无法确认进程 {process.pid} 的身份") from exc
    current = _processes().get(process.pid)
    return bool(current and current.started == process.started and _alive(process.pid))


def _terminate(pid: int, *, tree: bool, processes: dict[int, Process]) -> None:
    process = processes.get(pid)
    if process is None and os.name == "nt":
        process = _windows_processes().get(pid)
    if process is None:
        raise StartupError(f"无法确认进程 {pid} 的身份")
    if not _same_process(process):
        return
    if pid not in processes:
        processes = {**processes, pid: process}
    targets = _descendants(pid, processes) if tree else {pid}
    if targets & _protected(processes):
        raise StartupError(f"进程 {pid} 与当前启动进程存在父子关系，无法安全结束")
    if os.name == "nt":
        command = ["taskkill", "/PID", str(pid), "/F"]
        if tree:
            command.append("/T")
        try:
            subprocess.run(command, capture_output=True, timeout=15, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise StartupError(f"无法结束进程 {pid}") from exc
    else:
        # Stop the supervisor first so that it cannot respawn its workers.
        for target in [pid, *sorted(targets - {pid})]:
            target_process = processes.get(target)
            if target_process is None or not _same_process(target_process):
                continue
            try:
                os.kill(target, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError as exc:
                raise StartupError(f"无法结束进程 {target}") from exc
    def remaining_targets():
        return [target for target in targets if target in processes
                and _same_process(processes[target])]

    deadline = time.monotonic() + (2 if os.name == "nt" else 5)
    while time.monotonic() < deadline and remaining_targets():
        time.sleep(0.05)
    remaining = remaining_targets()
    if remaining and os.name == "nt":
        for target in remaining:
            if _same_process(processes[target]):
                try:
                    subprocess.run(["taskkill", "/PID", str(target), "/F"],
                                   capture_output=True, timeout=15, check=False)
                except (OSError, subprocess.SubprocessError) as exc:
                    raise StartupError(f"无法结束进程 {target}") from exc
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and remaining_targets():
            time.sleep(0.05)
        remaining = remaining_targets()
    if remaining:
        raise StartupError(f"无法结束进程 {', '.join(map(str, remaining))}")


class WebStartupGuard:
    """Hold the startup lock until the new console is listening."""

    def __init__(self, root: Path, host: str, port: int):
        self.root = Path(root).resolve()
        self.host = host
        self.port = port
        self.directory = self.root / "_temp"
        self.registry = self.directory / "local_chat_instance.json"
        self.lock = None
        self.backend_pid = None

    def __enter__(self):
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            self.lock = (self.directory / "local_chat_startup.lock").open("a+b")
            self.lock.seek(0, os.SEEK_END)
            if not self.lock.tell():
                self.lock.write(b"\0")
                self.lock.flush()
            deadline = time.monotonic() + 30
            while True:
                try:
                    self.lock.seek(0)
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(self.lock.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(self.lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise StartupError("另一个实例仍在启动") from exc
                    time.sleep(0.1)
            self._retire_previous()
            return self
        except OSError as exc:
            self.release()
            if isinstance(exc, StartupError):
                raise
            raise StartupError(f"无法准备启动锁：{exc}") from exc
        except BaseException:
            self.release()
            raise

    def __exit__(self, *_args):
        self.release()

    def release(self) -> None:
        if self.lock is not None:
            self.lock.close()
            self.lock = None

    def started(self, actual_port: int) -> None:
        processes = _processes()
        process = processes.get(os.getpid())
        if process is None or not process.started:
            raise StartupError("无法确认当前进程身份")
        record = {"pid": process.pid, "started": process.started, "port": actual_port}
        backend = processes.get(self.backend_pid)
        if backend and backend.started:
            record["backend"] = {"pid": backend.pid, "started": backend.started}
        try:
            temporary = self.registry.with_suffix(".tmp")
            temporary.write_text(json.dumps(record), encoding="utf-8")
            temporary.replace(self.registry)
        except OSError as exc:
            raise StartupError("无法记录当前实例") from exc
        self.release()

    def _retire_previous(self) -> None:
        processes = _processes()
        protected = _protected(processes)
        old = {p.pid for p in processes.values()
               if p.pid not in protected and _project_process(p, self.root)}
        try:
            record = json.loads(self.registry.read_text(encoding="utf-8"))
            if not isinstance(record, dict):
                raise ValueError("invalid instance record")
            records = [record, record.get("backend") or {}]
            for item in records:
                try:
                    process = processes.get(int(item["pid"]))
                    if (process and process.started and process.started == int(item["started"])
                            and process.pid not in protected):
                        old.add(process.pid)
                except (ValueError, KeyError, TypeError):
                    continue
        except (OSError, ValueError, KeyError, TypeError):
            pass
        for port in range(8766, 8776):
            if port == self.port or not _looks_like_chat(port):
                continue
            for pid in _listeners(port):
                process = processes.get(pid)
                if (process and pid not in protected and
                        (not process.cwd or _same_path(process.cwd, self.root))):
                    old.add(pid)
        owners = _listeners(self.port)
        if owners & protected:
            raise StartupError(f"端口 {self.port} 被当前启动进程或其父进程占用")
        roots = {pid for pid in old if not any(
            pid != other and pid in _descendants(other, processes) for other in old)}
        for pid in sorted(roots):
            print(f"正在结束旧实例及后台进程：{pid}", flush=True)
            _terminate(pid, tree=True, processes=processes)
        deadline = time.monotonic() + 10
        while self.port:
            owners = _listeners(self.port)
            if not owners:
                break
            if time.monotonic() >= deadline:
                raise StartupError(f"端口 {self.port} 仍被占用")
            processes = _processes()
            if owners & _protected(processes):
                raise StartupError(f"端口 {self.port} 被当前启动进程或其父进程占用")
            for pid in sorted(owners):
                if pid in _listeners(self.port):
                    print(f"正在结束占用端口 {self.port} 的进程：{pid}", flush=True)
                    _terminate(pid, tree=False, processes=processes)
