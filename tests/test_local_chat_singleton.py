"""Real-process coverage for local web-console replacement."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import local_chat_singleton as singleton


def wait_for(predicate, timeout=25):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("timed out waiting for the test process")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def website_ready(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=0.4) as response:
            return response.status == 200
    except (OSError, urllib.error.URLError):
        return False


def kill_fixture(process):
    if process is not None and process.poll() is None:
        process.kill()
    if process is not None:
        process.wait(timeout=10)


class DeniedPsutil:
    """Stand-in for psutil on a host that refuses the connection table."""

    class Error(Exception):
        pass

    class AccessDenied(Error):
        pass

    CONN_LISTEN = "LISTEN"

    @staticmethod
    def net_connections(kind="inet"):
        raise DeniedPsutil.AccessDenied("denied")


class SingletonTests(unittest.TestCase):
    def test_old_project_process_detection_excludes_ctf_cli(self):
        root = Path(tempfile.gettempdir()) / "singleton-project"
        def process(args):
            return singleton.Process(100, 10, 123, "python.exe", tuple(args), str(root))

        self.assertTrue(singleton._project_process(process(["python", "main.py"]), root))
        self.assertTrue(singleton._project_process(
            process(["python", "main.py", "chat", "--web", "--port", "9000"]), root))
        self.assertFalse(singleton._project_process(process(["python", "main.py", "ctf"]), root))
        spec = str(root / "_temp" / "runs" / "one" / "router_watchdog_spec.json")
        self.assertTrue(singleton._project_process(process([
            "python", "-m", "agent_runtime.domains.ctf_router.watchdog", "--spec", spec]), root))

    def test_stale_registry_does_not_kill_a_reused_pid(self):
        with tempfile.TemporaryDirectory() as temporary:
            guard = singleton.WebStartupGuard(Path(temporary), "127.0.0.1", 0)
            guard.directory.mkdir()
            guard.registry.write_text(json.dumps({"pid": 12345, "started": 100}), encoding="utf-8")
            process = singleton.Process(12345, 1, 101, "python", ("other.py",))
            with mock.patch.object(singleton, "_processes", return_value={12345: process}), \
                    mock.patch.object(singleton, "_protected", return_value={os.getpid()}), \
                    mock.patch.object(singleton, "_looks_like_chat", return_value=False), \
                    mock.patch.object(singleton, "_listeners", return_value=set()), \
                    mock.patch.object(singleton, "_terminate") as terminate:
                guard._retire_previous()
            terminate.assert_not_called()

    def test_failure_to_clear_a_port_stops_startup(self):
        with tempfile.TemporaryDirectory() as temporary:
            guard = singleton.WebStartupGuard(Path(temporary), "127.0.0.1", 8766)
            with mock.patch.object(singleton, "_processes", return_value={}), \
                    mock.patch.object(singleton, "_looks_like_chat", return_value=False), \
                    mock.patch.object(singleton, "_listeners", return_value={12345}), \
                    mock.patch.object(singleton, "_terminate",
                                      side_effect=singleton.StartupError("拒绝访问")):
                with self.assertRaisesRegex(singleton.StartupError, "拒绝访问"):
                    guard._retire_previous()

    def test_previous_legacy_frontend_on_a_nearby_port_is_retired(self):
        with tempfile.TemporaryDirectory() as temporary:
            guard = singleton.WebStartupGuard(Path(temporary), "127.0.0.1", 8766)
            old = singleton.Process(12345, 1, 100, "python", ("python", "main.py"))
            def owners(port):
                return {12345} if port == 8767 else set()

            with mock.patch.object(singleton, "_processes", return_value={12345: old}), \
                    mock.patch.object(singleton, "_protected", return_value={os.getpid()}), \
                    mock.patch.object(singleton, "_looks_like_chat", side_effect=lambda port: port == 8767), \
                    mock.patch.object(singleton, "_listeners", side_effect=owners), \
                    mock.patch.object(singleton, "_terminate") as terminate:
                guard._retire_previous()
            terminate.assert_called_once_with(12345, tree=True, processes={12345: old})

    def test_new_port_owner_is_also_stopped_during_cleanup(self):
        with tempfile.TemporaryDirectory() as temporary:
            guard = singleton.WebStartupGuard(Path(temporary), "127.0.0.1", 8766)
            processes = {
                12345: singleton.Process(12345, 1, 100, "other", ("other",)),
                12346: singleton.Process(12346, 1, 101, "other", ("other",)),
            }
            owners = [{12345}, {12345}, {12345}, {12346}, {12346}, set()]
            with mock.patch.object(singleton, "_processes", return_value=processes), \
                    mock.patch.object(singleton, "_protected", return_value={os.getpid()}), \
                    mock.patch.object(singleton, "_looks_like_chat", return_value=False), \
                    mock.patch.object(singleton, "_listeners", side_effect=owners), \
                    mock.patch.object(singleton, "_terminate") as terminate:
                guard._retire_previous()
            self.assertEqual([call.args[0] for call in terminate.call_args_list], [12345, 12346])

    def test_linux_bound_socket_owner_is_identified(self):
        output = 'BOUND 0 0 127.0.0.1:8766 0.0.0.0:* users:(("python",pid=12345,fd=4))\n'
        with mock.patch.object(Path, "exists", return_value=True), \
                mock.patch.object(singleton.shutil, "which", return_value="ss"), \
                mock.patch.object(singleton.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 0, output)):
            self.assertEqual(singleton._linux_bound(8766), {12345})

    def test_registry_retires_a_detached_backend_process_tree(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            marker = root / "child.pid"
            code = (
                "import os, pathlib, subprocess, sys, time\n"
                "kwargs = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP | "
                "subprocess.DETACHED_PROCESS} if os.name == 'nt' else {'start_new_session': True}\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], "
                "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs)\n"
                "pathlib.Path(sys.argv[1]).write_text(str(child.pid))\n"
                "time.sleep(120)\n"
            )
            parent = subprocess.Popen([sys.executable, "-c", code, str(marker)],
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL)
            child_pid = None
            try:
                wait_for(marker.exists)
                child_pid = int(marker.read_text())
                info = singleton._processes()[parent.pid]
                guard = singleton.WebStartupGuard(root, "127.0.0.1", 0)
                guard.directory.mkdir()
                guard.registry.write_text(json.dumps({
                    "pid": -1, "started": 1,
                    "backend": {"pid": parent.pid, "started": info.started},
                }), encoding="utf-8")
                with mock.patch.object(singleton, "_looks_like_chat", return_value=False):
                    with guard:
                        pass
                wait_for(lambda: parent.poll() is not None)
                self.assertFalse(singleton._alive(child_pid))
            finally:
                kill_fixture(parent)
                if child_pid and singleton._alive(child_pid):
                    if os.name == "nt":
                        subprocess.run(["taskkill", "/PID", str(child_pid), "/F"],
                                       capture_output=True, check=False)
                    else:
                        os.kill(child_pid, 9)

    def test_port_owner_is_stopped_without_optional_psutil(self):
        with tempfile.TemporaryDirectory() as temporary:
            port = free_port()
            listen = "" if os.name == "nt" or shutil.which("ss") else "s.listen(); "
            code = ("import socket, sys, time; s=socket.socket(); "
                    "s.bind(('127.0.0.1', int(sys.argv[1]))); " + listen + "time.sleep(120)")
            blocker = subprocess.Popen([sys.executable, "-c", code, str(port)],
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
            try:
                wait_for(lambda: blocker.pid in singleton._listeners(port))
                with mock.patch.object(singleton, "psutil", None), \
                        mock.patch.object(singleton, "_looks_like_chat", return_value=False):
                    with singleton.WebStartupGuard(Path(temporary), "127.0.0.1", port):
                        pass
                wait_for(lambda: blocker.poll() is not None)
            finally:
                kill_fixture(blocker)

    def test_listeners_survive_a_denied_connection_table(self):
        with tempfile.TemporaryDirectory() as temporary:
            port = free_port()
            code = ("import socket, sys, time; s=socket.socket(); "
                    "s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen(); time.sleep(120)")
            blocker = subprocess.Popen([sys.executable, "-c", code, str(port)],
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
            try:
                wait_for(lambda: blocker.pid in singleton._listeners(port))
                with mock.patch.object(singleton, "psutil", DeniedPsutil):
                    owners = singleton._listeners(port)
                self.assertIn(blocker.pid, owners)
            finally:
                kill_fixture(blocker)

    @unittest.skipUnless(sys.platform == "darwin" and singleton.psutil is not None,
                         "macOS with psutil installed")
    def test_macos_never_reads_the_connection_table_through_psutil(self):
        port = free_port()
        with mock.patch.object(singleton.psutil, "net_connections") as query:
            singleton._listeners(port)
        query.assert_not_called()

    def test_real_main_replaces_a_port_owner_and_a_previous_web_instance(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            port = free_port()
            blocker_code = (
                "import socket, sys, time; s=socket.socket(); "
                "s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen(); time.sleep(120)"
            )
            blocker = subprocess.Popen([sys.executable, "-c", blocker_code, str(port)],
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
            first = second = None
            try:
                wait_for(lambda: blocker.pid in singleton._listeners(port))
                first = self._start_main(root, port, "first")
                wait_for(lambda: website_ready(port) and blocker.poll() is not None)
                second_port = free_port()
                second = self._start_main(root, second_port, "second")
                wait_for(lambda: first.poll() is not None and website_ready(second_port))
                self.assertIsNone(second.poll())
                self.assertEqual(singleton._listeners(port), set())
                self.assertEqual(singleton._listeners(second_port), {second.pid})
            finally:
                kill_fixture(second)
                kill_fixture(first)
                kill_fixture(blocker)

    def test_simultaneous_starts_serialize_until_the_first_binds(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            port = free_port()
            first = self._start_main(root, port, "first", delay=2)
            second = None
            try:
                wait_for((root / "first.locked").exists)
                second = self._start_main(root, port, "second")
                wait_for(lambda: first.poll() is not None and website_ready(port), timeout=35)
                self.assertIsNone(second.poll())
                self.assertEqual(singleton._listeners(port), {second.pid})
            finally:
                kill_fixture(second)
                kill_fixture(first)

    @staticmethod
    def _start_main(root, port, name, delay=0):
        # Only the lock directory and legacy-port probe are isolated. The real
        # entry point, argument parser, startup code, and HTTP server are used.
        code = r'''
import sys, time
from pathlib import Path
repo, temporary, port, name, delay = sys.argv[1:]
sys.path.insert(0, str(Path(repo) / "tools"))
sys.path.insert(0, repo)
import local_chat_singleton as singleton
import main
singleton._looks_like_chat = lambda _port: False
original = singleton.WebStartupGuard
class IsolatedGuard(original):
    def __init__(self, _root, host, port):
        super().__init__(Path(temporary), host, port)
    def __enter__(self):
        result = super().__enter__()
        Path(temporary, name + ".locked").write_text("locked")
        time.sleep(float(delay))
        return result
singleton.WebStartupGuard = IsolatedGuard
raise SystemExit(main.main(["chat", "--web", "--no-open", "--router", "off",
    "--port", port, "--work", str(Path(temporary, name)),
    "--runtime-db", str(Path(temporary, name + ".sqlite3"))]))
'''
        log = (root / (name + ".log")).open("w", encoding="utf-8")
        try:
            return subprocess.Popen([sys.executable, "-c", code, str(ROOT), str(root),
                                     str(port), name, str(delay)], cwd=ROOT,
                                    stdin=subprocess.DEVNULL, stdout=log,
                                    stderr=subprocess.STDOUT)
        finally:
            log.close()


if __name__ == "__main__":
    unittest.main()
