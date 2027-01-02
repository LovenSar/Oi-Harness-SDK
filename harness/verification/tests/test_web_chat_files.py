"""离线 Web 文件编辑后端契约测试。"""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import threading
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from oi_core.storage import SQLiteRuntimeStore
from harness.tools.web_chat.server import EventHub, serve
from harness.tools.web_chat.tools import FileConflictError, WebToolExecutor


def _write_view_race_worker(root: str, expected: str, index: int, queue) -> None:
    executor = WebToolExecutor(Path(root), allow_write=True)
    try:
        result = executor.write_file_view("shared.txt", f"writer-{index}", expected)
        queue.put({"status": "ok", "index": index, "sha256": result["sha256"]})
    except Exception as exc:
        queue.put({"status": type(exc).__name__, "index": index})


def _event_hub_wait_worker(db_path: str, session_id: str, queue) -> None:
    store = SQLiteRuntimeStore(db_path)
    hub = EventHub(store=store, session_id=session_id)
    try:
        event = hub.wait(0, timeout=5.0)
        queue.put({
            "events": event,
            "cursor": hub.cursor(),
        })
    finally:
        store.close()


def _event_hub_append_worker(db_path: str, session_id: str) -> None:
    store = SQLiteRuntimeStore(db_path)
    try:
        store.append_ui_event(session_id, {
            "kind": "cross_process_sse_probe",
            "text": "from-process-a",
        })
    finally:
        store.close()


def _ui_event_transaction_kill_worker(db_path: str, session_id: str) -> None:
    """Leave an uncommitted ui event in a transaction, then terminate abruptly."""
    store = SQLiteRuntimeStore(db_path)
    store._db.execute("BEGIN IMMEDIATE")
    store._append_ui_event_tx(
        store._db,
        session_id,
        {"kind": "transaction_probe", "marker": "uncommitted-seq2"},
        time.time(),
    )
    os._exit(137)


def _goal_event_append_worker(db_path: str, session_id: str) -> None:
    store = SQLiteRuntimeStore(db_path)
    try:
        store.append_ui_event(session_id, {
            "kind": "goal_state",
            "session_id": session_id,
            "goal": {"goal_id": "cross-process-goal", "status": "running"},
            "marker": "from-goal-process-a",
        })
    finally:
        store.close()


def _goal_sse_server_worker(
    db_path: str, root: str, session_id: str, ready_queue,
) -> None:
    """在独立OS进程中启动Goal SSE服务，并报告监听端口。"""
    store = SQLiteRuntimeStore(db_path)
    session = _OfflineSession(Path(root))
    session.session_id = session_id
    session.store = store
    session.hub = EventHub()
    session.hub.bind_store(store, session_id)
    server = serve(session, "127.0.0.1", 0)
    ready_queue.put(server.server_address[1])
    try:
        server.serve_forever()
    finally:
        server.shutdown()
        server.server_close()
        store.close()


def _goal_event_concurrent_writer(db_path: str, session_id: str, index: int) -> None:
    store = SQLiteRuntimeStore(db_path)
    try:
        store.append_ui_event(session_id, {
            "kind": "goal_state",
            "goal": {"goal_id": "concurrent-goal", "status": "running"},
            "marker": f"concurrent-goal-{index}",
        })
    finally:
        store.close()


class _OfflineSession:
    def __init__(self, workspace: Path, *, allow_write: bool = True) -> None:
        self.workspace = workspace
        self.session_id = "session-files"
        self.executor = WebToolExecutor(workspace, allow_write=allow_write)
        self.hub = EventHub()

    def goal_snapshot(self) -> dict:
        return {"goal": None}


class WebChatFileContractTests(unittest.TestCase):
    def _request(self, base: str, path: str, *, method: str = "GET",
                 payload: dict | None = None) -> tuple[int, dict]:
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            base + path, data=data, headers=headers, method=method)
        try:
            response = urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        return response.status, json.loads(response.read().decode("utf-8"))

    def _server(self, session: _OfflineSession):
        server = serve(session, "127.0.0.1", 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}"
        finally:
            server.shutdown()
            server.server_close()

    def test_public_tree_and_read_reuse_relative_metadata_and_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "nested").mkdir()
            (root / "a.txt").write_text("abcdef", encoding="utf-8")
            (root / "nested" / "b.txt").write_text("子文件", encoding="utf-8")
            (root / "journal").mkdir()
            (root / "journal" / "secret.txt").write_text("hidden", encoding="utf-8")
            executor = WebToolExecutor(root)

            tree = executor.list_files_view(".", depth=2)
            self.assertEqual(tree["path"], ".")
            self.assertEqual(tree["type"], "directory")
            paths = {item["path"] for item in tree["items"]}
            self.assertIn("a.txt", paths)
            self.assertIn("nested", paths)
            self.assertIn("nested/b.txt", paths)
            self.assertNotIn("journal", " ".join(paths))
            file_item = next(item for item in tree["items"] if item["path"] == "a.txt")
            self.assertEqual(file_item["sha256"], hashlib.sha256(b"abcdef").hexdigest())
            self.assertIsNone(next(item for item in tree["items"]
                                   if item["path"] == "nested")["sha256"])
            self.assertNotIn(str(root), json.dumps(tree))

            view = executor.read_file_view("a.txt", max_chars=5)
            self.assertEqual(view["path"], "a.txt")
            self.assertTrue(view["truncated"])
            self.assertLessEqual(len(view["content"]), 5)
            self.assertEqual(view["size"], 6)
            self.assertEqual(view["sha256"], file_item["sha256"])

    def test_tree_has_five_hundred_item_cap_and_finite_depth(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for index in range(505):
                (root / f"f-{index:03d}.txt").write_text("x", encoding="utf-8")
            tree = WebToolExecutor(root).list_files_view(".", depth=1)
            self.assertEqual(len(tree["items"]), 500)
            self.assertTrue(tree["truncated"])
            with self.assertRaises(ValueError):
                WebToolExecutor(root).list_files_view(".", depth=9)

    def test_public_write_missing_matching_and_conflicting_hashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            executor = WebToolExecutor(root)
            created = executor.write_file_view("new.txt", "新内容", "missing")
            self.assertEqual(created["path"], "new.txt")
            self.assertEqual((root / "new.txt").read_text(encoding="utf-8"), "新内容")
            current = created["sha256"]
            updated = executor.write_file_view("new.txt", "覆盖", current)
            self.assertEqual(updated["sha256"], hashlib.sha256("覆盖".encode()).hexdigest())
            with self.assertRaises(FileConflictError) as conflict:
                executor.write_file_view("new.txt", "不应覆盖", current)
            self.assertEqual(conflict.exception.path, "new.txt")
            self.assertEqual(conflict.exception.current_sha256, updated["sha256"])
            self.assertEqual((root / "new.txt").read_text(encoding="utf-8"), "覆盖")
            with self.assertRaises(ValueError):
                executor.write_file_view("other.txt", "x", None)
            (root / "directory").mkdir()
            with self.assertRaises(ValueError):
                executor.write_file_view("directory", "x", "missing")

    def test_public_write_same_hash_has_one_cross_process_winner(self):
        """The expected SHA check and replacement must share one file lock."""
        context = multiprocessing.get_context("spawn")
        for _ in range(5):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = root / "shared.txt"
                path.write_text("base", encoding="utf-8")
                expected = hashlib.sha256(b"base").hexdigest()
                queue = context.Queue()
                workers = [context.Process(
                    target=_write_view_race_worker,
                    args=(str(root), expected, index, queue),
                ) for index in range(8)]
                for worker in workers:
                    worker.start()
                for worker in workers:
                    worker.join(20)
                rows = [queue.get(timeout=5) for _ in workers]
                self.assertTrue(all(worker.exitcode == 0 for worker in workers))
                winners = [row for row in rows if row["status"] == "ok"]
                conflicts = [row for row in rows
                             if row["status"] == "FileConflictError"]
                self.assertEqual(len(winners), 1)
                self.assertEqual(len(conflicts), 7)
                self.assertEqual(path.read_text(encoding="utf-8"),
                                 f"writer-{winners[0]['index']}")

    def test_event_hub_sse_poll_imports_event_committed_by_other_process(self):
        """A live hub sees a SQLite event without being recreated."""
        context = multiprocessing.get_context("spawn")
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "runtime.sqlite3")
            session_id = "session-cross-process-events"
            writer = SQLiteRuntimeStore(db_path)
            writer.create_session(session_id, {"kind": "cross-process-test"})
            reader = context.Queue()
            process = context.Process(
                target=_event_hub_wait_worker,
                args=(db_path, session_id, reader),
            )
            process.start()
            try:
                time.sleep(0.2)
                writer.append_ui_event(session_id, {
                    "kind": "cross_process_probe",
                    "text": "from-process-a",
                })
                process.join(8)
                self.assertEqual(process.exitcode, 0)
                result = reader.get(timeout=2)
                events = result["events"]
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["kind"], "cross_process_probe")
                self.assertEqual(events[0]["text"], "from-process-a")
                self.assertEqual(events[0]["seq"], 1)
                self.assertTrue(result["cursor"].endswith(":1"))
            finally:
                if process.is_alive():
                    process.terminate()
                    process.join(2)
                writer.close()

    def test_ui_event_transaction_kill_does_not_leak_uncommitted_sequence(self):
        """OS-level termination inside a transaction leaves only committed rows."""
        context = multiprocessing.get_context("spawn")
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "runtime.sqlite3")
            session_id = "session-ui-event-transaction-kill"
            store = SQLiteRuntimeStore(db_path)
            store.create_session(session_id, {"kind": "transaction-kill"})
            store.append_ui_event(session_id, {
                "kind": "transaction_probe",
                "marker": "committed-seq1",
            })
            store.close()

            process = context.Process(
                target=_ui_event_transaction_kill_worker,
                args=(db_path, session_id),
            )
            process.start()
            try:
                process.join(8)
                self.assertFalse(process.is_alive())
                self.assertEqual(process.exitcode, 137)

                reader = SQLiteRuntimeStore(db_path)
                try:
                    page = reader.ui_events_after(session_id, 0)
                    self.assertEqual(
                        [(event["sequence"], event["marker"])
                         for event in page["events"]],
                        [(1, "committed-seq1")],
                    )
                    next_event = reader.append_ui_event(session_id, {
                        "kind": "transaction_probe",
                        "marker": "committed-after-kill",
                    })
                    self.assertEqual(next_event["sequence"], 2)
                    page = reader.ui_events_after(session_id, 0)
                    self.assertEqual(
                        [event["sequence"] for event in page["events"]],
                        [1, 2],
                    )
                finally:
                    reader.close()
            finally:
                if process.is_alive():
                    process.terminate()
                    process.join(2)

    def test_http_sse_stream_receives_event_from_other_process(self):
        """The HTTP SSE endpoint observes a durable event written elsewhere."""
        context = multiprocessing.get_context("spawn")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = str(root / "runtime.sqlite3")
            session_id = "session-cross-process-sse"
            store = SQLiteRuntimeStore(db_path)
            store.create_session(session_id, {"kind": "cross-process-sse-test"})
            session = _OfflineSession(root)
            session.session_id = session_id
            session.store = store
            session.hub = EventHub(store=store, session_id=session_id)
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            response = None
            writer = None
            try:
                cursor = session.hub.cursor()
                url = (f"http://127.0.0.1:{server.server_address[1]}"
                       f"/api/events?cursor={urllib.parse.quote(cursor, safe='')}")
                response = urllib.request.urlopen(url, timeout=8)
                writer = context.Process(
                    target=_event_hub_append_worker,
                    args=(db_path, session_id),
                )
                writer.start()
                event_id = None
                event = None
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    line = response.readline().decode("utf-8").rstrip("\r\n")
                    if not line:
                        continue
                    if line.startswith("id: "):
                        event_id = line[4:].strip()
                    elif line.startswith("data: "):
                        candidate = json.loads(line[6:])
                        if candidate.get("kind") == "cross_process_sse_probe":
                            event = candidate
                            break
                writer.join(8)
                self.assertEqual(writer.exitcode, 0)
                self.assertIsNotNone(event)
                self.assertEqual(event["text"], "from-process-a")
                self.assertTrue(event_id and event_id.endswith(":1"))
            finally:
                if response is not None:
                    response.close()
                if writer is not None and writer.is_alive():
                    writer.terminate()
                    writer.join(2)
                server.shutdown()
                server.server_close()
                store.close()

    def test_http_goal_sse_stream_receives_goal_event_from_other_process(self):
        """The Goal-only SSE endpoint imports a durable event from another process."""
        context = multiprocessing.get_context("spawn")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = str(root / "runtime.sqlite3")
            session_id = "session-cross-process-goal-sse"
            store = SQLiteRuntimeStore(db_path)
            store.create_session(session_id, {"kind": "cross-process-goal-sse-test"})
            session = _OfflineSession(root)
            session.session_id = session_id
            session.store = store
            session.hub = EventHub(store=store, session_id=session_id)
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            response = None
            writer = None
            try:
                cursor = session.hub.cursor()
                url = (f"http://127.0.0.1:{server.server_address[1]}"
                       f"/api/goal/events?cursor={urllib.parse.quote(cursor, safe='')}")
                response = urllib.request.urlopen(url, timeout=8)
                writer = context.Process(
                    target=_goal_event_append_worker,
                    args=(db_path, session_id),
                )
                writer.start()
                event_id = None
                event = None
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    line = response.readline().decode("utf-8").rstrip("\r\n")
                    if not line:
                        continue
                    if line.startswith("id: "):
                        event_id = line[4:].strip()
                    elif line.startswith("data: "):
                        candidate = json.loads(line[6:])
                        if candidate.get("marker") == "from-goal-process-a":
                            event = candidate
                            break
                writer.join(8)
                self.assertEqual(writer.exitcode, 0)
                self.assertIsNotNone(event)
                self.assertEqual(event["kind"], "goal_state")
                self.assertEqual(event["goal"]["goal_id"], "cross-process-goal")
                self.assertTrue(event_id and event_id.endswith(":1"))
            finally:
                if response is not None:
                    response.close()
                if writer is not None and writer.is_alive():
                    writer.terminate()
                    writer.join(2)
                server.shutdown()
                server.server_close()
                store.close()

    def test_http_goal_sse_restart_resumes_after_last_event_id(self):
        """Goal SSE重启后使用Last-Event-ID只投递未消费事件。"""
        context = multiprocessing.get_context("spawn")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = str(root / "runtime.sqlite3")
            session_id = "session-goal-sse-restart"
            store = SQLiteRuntimeStore(db_path)
            store.create_session(session_id, {"kind": "goal-sse-restart"})
            store.append_ui_event(session_id, {
                "kind": "goal_state",
                "goal": {"goal_id": "restart-goal", "status": "running"},
                "marker": "before-restart",
            })
            session = _OfflineSession(root)
            session.session_id = session_id
            session.store = store
            session.hub = EventHub()
            session.hub.bind_store(store, session_id)
            first_server = serve(session, "127.0.0.1", 0)
            first_thread = threading.Thread(
                target=first_server.serve_forever, daemon=True)
            first_thread.start()
            first_response = None
            second_server = None
            second_response = None
            writer = None

            def read_event(response):
                event_id = data = None
                while True:
                    line = response.readline().decode("utf-8").rstrip("\r\n")
                    if not line:
                        return event_id, data
                    if line.startswith("id: "):
                        event_id = line[4:].strip()
                    elif line.startswith("data: "):
                        data = json.loads(line[6:])

            try:
                first_url = (
                    f"http://127.0.0.1:{first_server.server_address[1]}"
                    f"/api/goal/events?cursor="
                    f"{urllib.parse.quote(session.hub.event_id(0), safe='')}"
                )
                first_response = urllib.request.urlopen(first_url, timeout=8)
                first_id, first_event = read_event(first_response)
                self.assertEqual(first_event["marker"], "before-restart")
                self.assertEqual(first_event["seq"], 1)
                self.assertTrue(first_id and first_id.endswith(":1"))
            finally:
                if first_response is not None:
                    first_response.close()
                first_server.shutdown()
                first_server.server_close()

            restarted = _OfflineSession(root)
            restarted.session_id = session_id
            restarted.store = store
            restarted.hub = EventHub()
            restarted.hub.bind_store(store, session_id)
            second_server = serve(restarted, "127.0.0.1", 0)
            second_thread = threading.Thread(
                target=second_server.serve_forever, daemon=True)
            second_thread.start()
            try:
                second_url = (
                    f"http://127.0.0.1:{second_server.server_address[1]}"
                    "/api/goal/events"
                )
                request = urllib.request.Request(
                    second_url, headers={"Last-Event-ID": first_id})
                second_response = urllib.request.urlopen(request, timeout=8)
                writer = context.Process(
                    target=_goal_event_append_worker,
                    args=(db_path, session_id),
                )
                writer.start()
                second_id, second_event = read_event(second_response)
                self.assertEqual(second_event["marker"], "from-goal-process-a")
                self.assertEqual(second_event["seq"], 2)
                self.assertTrue(second_id and second_id.endswith(":2"))
            finally:
                if second_response is not None:
                    second_response.close()
                if writer is not None:
                    writer.join(8)
                    if writer.is_alive():
                        writer.terminate()
                        writer.join(2)
                second_server.shutdown()
                second_server.server_close()
                store.close()

    def test_http_goal_sse_window_gap_reloads_history_from_old_cursor(self):
        """Goal SSE窗口溢出先报告缺口，再从最老Goal事件恢复。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = str(root / "runtime.sqlite3")
            session_id = "session-goal-sse-window-gap"
            store = SQLiteRuntimeStore(db_path)
            store.create_session(session_id, {"kind": "goal-sse-window-gap"})
            for sequence in range(1, 4):
                store.append_ui_event(session_id, {
                    "kind": "goal_state",
                    "goal": {"goal_id": "window-gap-goal", "status": "running"},
                    "marker": f"goal-{sequence}",
                })
            session = _OfflineSession(root)
            session.session_id = session_id
            session.store = store
            session.hub = EventHub(limit=2)
            session.hub.bind_store(store, session_id)
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            response = None

            def read_event():
                event_id = event = None
                while True:
                    line = response.readline().decode("utf-8").rstrip("\r\n")
                    if not line:
                        return event_id, event
                    if line.startswith("id: "):
                        event_id = line[4:].strip()
                    elif line.startswith("data: "):
                        event = json.loads(line[6:])

            try:
                old_cursor = session.hub.event_id(0)
                url = (
                    f"http://127.0.0.1:{server.server_address[1]}"
                    f"/api/goal/events?cursor={urllib.parse.quote(old_cursor, safe='')}"
                )
                response = urllib.request.urlopen(url, timeout=8)
                gap_id, gap = read_event()
                recovered_id, recovered = read_event()
                self.assertEqual(gap["kind"], "event_gap")
                self.assertEqual(gap_id, session.hub.event_id(1))
                self.assertTrue(gap["event_gap"])
                self.assertEqual(gap["recovery"], "history_reload")
                self.assertEqual(gap["oldest_sequence"], 2)
                self.assertEqual(recovered_id, session.hub.event_id(2))
                self.assertEqual(recovered["kind"], "goal_state")
                self.assertEqual(recovered["seq"], 2)
                self.assertEqual(recovered["marker"], "goal-2")
                self.assertEqual(
                    [int(gap_id.rsplit(":", 1)[1]),
                     int(recovered_id.rsplit(":", 1)[1])],
                    [1, 2],
                )

                response.fp.raw._sock.settimeout(0.5)
                store.append_ui_event(session_id, {
                    "kind": "log",
                    "marker": "ordinary-must-not-mix",
                })
                ordinary = []
                deadline = time.monotonic() + 1.5
                while time.monotonic() < deadline:
                    try:
                        _, event = read_event()
                    except TimeoutError:
                        break
                    if event is not None:
                        ordinary.append(event)
                self.assertTrue(ordinary)
                self.assertNotIn("ordinary-must-not-mix", {
                    event.get("marker") for event in ordinary
                })
                self.assertTrue(all(event.get("kind") == "goal_state"
                                    for event in ordinary))
            finally:
                if response is not None:
                    response.close()
                server.shutdown()
                server.server_close()
                thread.join(2)
                self.assertFalse(thread.is_alive())
                store.close()


    def test_http_goal_sse_service_interruption_reconnects_after_external_write(self):
        """模拟服务中断并重启后，旧游标重连首帧为外部进程写入的seq2。"""
        context = multiprocessing.get_context("spawn")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = str(root / "runtime.sqlite3")
            session_id = "session-goal-sse-service-interruption"
            store = SQLiteRuntimeStore(db_path)
            store.create_session(session_id, {"kind": "goal-sse-service-interruption"})
            store.append_ui_event(session_id, {
                "kind": "goal_state",
                "goal": {"goal_id": "strong-reconnect-goal", "status": "running"},
                "marker": "before-interruption",
            })
            first_session = _OfflineSession(root)
            first_session.session_id = session_id
            first_session.store = store
            first_session.hub = EventHub()
            first_session.hub.bind_store(store, session_id)
            first_server = serve(first_session, "127.0.0.1", 0)
            first_thread = threading.Thread(
                target=first_server.serve_forever, daemon=True)
            first_thread.start()
            first_response = None
            second_server = None
            second_thread = None
            second_response = None
            writer = None

            def read_event(response):
                event_id = data = None
                while True:
                    line = response.readline().decode("utf-8").rstrip("\r\n")
                    if not line:
                        return event_id, data
                    if line.startswith("id: "):
                        event_id = line[4:].strip()
                    elif line.startswith("data: "):
                        data = json.loads(line[6:])
                        return event_id, data

            try:
                first_url = (
                    f"http://127.0.0.1:{first_server.server_address[1]}"
                    f"/api/goal/events?cursor="
                    f"{urllib.parse.quote(first_session.hub.event_id(0), safe='')}"
                )
                first_response = urllib.request.urlopen(first_url, timeout=8)
                first_id, first_event = read_event(first_response)
                self.assertEqual(first_event["marker"], "before-interruption")
                self.assertEqual(first_event["seq"], 1)
                self.assertTrue(first_id and first_id.endswith(":1"))

                # 立即关闭旧服务并断开响应，模拟服务中断后重启。
                first_response.close()
                first_response = None
                first_server.shutdown()
                first_server.server_close()
                first_thread.join(2)

                writer = context.Process(
                    target=_goal_event_append_worker,
                    args=(db_path, session_id),
                )
                writer.start()
                writer.join(8)
                self.assertEqual(writer.exitcode, 0)

                second_session = _OfflineSession(root)
                second_session.session_id = session_id
                second_session.store = store
                second_session.hub = EventHub()
                second_session.hub.bind_store(store, session_id)
                second_server = serve(second_session, "127.0.0.1", 0)
                second_thread = threading.Thread(
                    target=second_server.serve_forever, daemon=True)
                second_thread.start()
                second_url = (
                    f"http://127.0.0.1:{second_server.server_address[1]}"
                    "/api/goal/events"
                )
                request = urllib.request.Request(
                    second_url, headers={"Last-Event-ID": first_id})
                second_response = urllib.request.urlopen(request, timeout=8)
                second_id, second_event = read_event(second_response)
                self.assertEqual(second_event["marker"], "from-goal-process-a")
                self.assertEqual(second_event["seq"], 2)
                self.assertTrue(second_id and second_id.endswith(":2"))
                self.assertEqual([first_event["seq"], second_event["seq"]], [1, 2])
            finally:
                if first_response is not None:
                    first_response.close()
                if second_response is not None:
                    second_response.close()
                if writer is not None and writer.is_alive():
                    writer.terminate()
                    writer.join(2)
                first_server.shutdown()
                first_server.server_close()
                first_thread.join(2)
                if second_server is not None:
                    second_server.shutdown()
                    second_server.server_close()
                if second_thread is not None:
                    second_thread.join(2)
                store.close()

    def test_http_goal_sse_independent_process_kill_reconnects_after_external_write(self):
        """独立HTTP服务强杀后，Last-Event-ID重连首帧为seq2。"""
        context = multiprocessing.get_context("spawn")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = str(root / "runtime.sqlite3")
            session_id = "session-goal-sse-independent-kill"
            store = SQLiteRuntimeStore(db_path)
            store.create_session(session_id, {"kind": "goal-sse-independent-kill"})
            store.append_ui_event(session_id, {
                "kind": "goal_state",
                "goal": {"goal_id": "independent-kill-goal", "status": "running"},
                "marker": "before-kill",
            })
            first_ready = context.Queue()
            first_process = context.Process(
                target=_goal_sse_server_worker,
                args=(db_path, str(root), session_id, first_ready),
            )
            second_process = None
            writer = None
            first_response = second_response = None

            def read_event(response):
                event_id = event = None
                while True:
                    line = response.readline().decode("utf-8").rstrip("\r\n")
                    if not line:
                        return event_id, event
                    if line.startswith("id: "):
                        event_id = line[4:].strip()
                    elif line.startswith("data: "):
                        event = json.loads(line[6:])
                        return event_id, event

            try:
                first_process.start()
                first_port = first_ready.get(timeout=8)
                first_cursor = EventHub(store=store, session_id=session_id).event_id(0)
                first_url = (
                    f"http://127.0.0.1:{first_port}/api/goal/events?cursor="
                    f"{urllib.parse.quote(first_cursor, safe='')}"
                )
                first_response = urllib.request.urlopen(first_url, timeout=8)
                first_id, first_event = read_event(first_response)
                self.assertEqual(first_event["seq"], 1)
                self.assertTrue(first_id and first_id.endswith(":1"))
                first_response.close()
                first_response = None

                first_process.terminate()
                first_process.join(5)
                self.assertIsNotNone(first_process.exitcode)

                writer = context.Process(
                    target=_goal_event_append_worker,
                    args=(db_path, session_id),
                )
                writer.start()
                writer.join(8)
                self.assertEqual(writer.exitcode, 0)

                second_ready = context.Queue()
                second_process = context.Process(
                    target=_goal_sse_server_worker,
                    args=(db_path, str(root), session_id, second_ready),
                )
                second_process.start()
                second_port = second_ready.get(timeout=8)
                request = urllib.request.Request(
                    f"http://127.0.0.1:{second_port}/api/goal/events",
                    headers={"Last-Event-ID": first_id},
                )
                second_response = urllib.request.urlopen(request, timeout=8)
                second_id, second_event = read_event(second_response)
                self.assertEqual(second_event["seq"], 2)
                self.assertEqual(second_event["marker"], "from-goal-process-a")
                self.assertTrue(second_id and second_id.endswith(":2"))
            finally:
                if first_response is not None:
                    first_response.close()
                if second_response is not None:
                    second_response.close()
                if writer is not None and writer.is_alive():
                    writer.terminate()
                if writer is not None:
                    writer.join(5)
                for process in (first_process, second_process):
                    if process is not None and process.is_alive():
                        process.terminate()
                    if process is not None:
                        process.join(5)
                store.close()

    def test_http_goal_sse_stream_preserves_sequence_under_concurrent_writers(self):
        """Concurrent external Goal writers retain every durable SSE sequence."""
        context = multiprocessing.get_context("spawn")
        writer_count = 8
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = str(root / "runtime.sqlite3")
            session_id = "session-concurrent-goal-sse"
            store = SQLiteRuntimeStore(db_path)
            store.create_session(session_id, {"kind": "concurrent-goal-sse-test"})
            session = _OfflineSession(root)
            session.session_id = session_id
            session.store = store
            session.hub = EventHub()
            session.hub.bind_store(store, session_id)
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            response = None
            writers = []
            try:
                url = (f"http://127.0.0.1:{server.server_address[1]}"
                       f"/api/goal/events?cursor={urllib.parse.quote(session.hub.cursor(), safe='')}")
                response = urllib.request.urlopen(url, timeout=10)
                writers = [context.Process(
                    target=_goal_event_concurrent_writer,
                    args=(db_path, session_id, index),
                ) for index in range(writer_count)]
                for writer in writers:
                    writer.start()
                received = []
                deadline = time.monotonic() + 10.0
                while len(received) < writer_count and time.monotonic() < deadline:
                    line = response.readline().decode("utf-8").rstrip("\r\n")
                    if not line:
                        continue
                    if not line.startswith("data: "):
                        continue
                    candidate = json.loads(line[6:])
                    if candidate.get("kind") == "goal_state":
                        received.append(candidate)
                for writer in writers:
                    writer.join(10)
                self.assertTrue(all(writer.exitcode == 0 for writer in writers))
                self.assertEqual(len(received), writer_count)
                self.assertEqual(
                    {event["marker"] for event in received},
                    {f"concurrent-goal-{index}" for index in range(writer_count)},
                )
                self.assertEqual(
                    [event["seq"] for event in received],
                    list(range(1, writer_count + 1)),
                )
            finally:
                if response is not None:
                    response.close()
                for writer in writers:
                    if writer.is_alive():
                        writer.terminate()
                        writer.join(2)
                server.shutdown()
                server.server_close()
                store.close()


    def test_http_files_reads_writes_conflicts_session_and_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "read.txt").write_text("hello", encoding="utf-8")
            session = _OfflineSession(root)
            for base in self._server(session):
                query = urllib.parse.urlencode({"path": ".", "depth": 1,
                                                "session_id": session.session_id})
                status, tree = self._request(base, "/api/files?" + query)
                self.assertEqual(status, 200)
                self.assertEqual(tree["session_id"], session.session_id)
                self.assertNotIn(str(root), json.dumps(tree))

                query = urllib.parse.urlencode({"path": "read.txt", "max_chars": 4,
                                                "session_id": session.session_id})
                status, read = self._request(base, "/api/file?" + query)
                self.assertEqual(status, 200)
                self.assertEqual(read["path"], "read.txt")
                self.assertTrue(read["truncated"])
                self.assertEqual(read["session_id"], session.session_id)

                status, created = self._request(
                    base, "/api/file", method="POST",
                    payload={"path": "edited.txt", "content": "first",
                             "expected_sha256": "missing",
                             "session_id": session.session_id})
                self.assertEqual(status, 200)
                self.assertEqual(created["path"], "edited.txt")
                saved_events = [event for event in session.hub.snapshot()
                                if event["kind"] == "file_saved"]
                self.assertEqual(len(saved_events), 1)
                event_text = json.dumps(saved_events[0], ensure_ascii=False)
                self.assertNotIn(str(root), event_text)
                self.assertNotIn("first", event_text)

                status, missing_hash = self._request(
                    base, "/api/file", method="POST",
                    payload={"path": "missing-hash.txt", "content": "x",
                             "session_id": session.session_id})
                self.assertEqual(status, 400)
                self.assertEqual(missing_hash["code"], "invalid_file_request")

                status, overwritten = self._request(
                    base, "/api/file", method="POST",
                    payload={"path": "edited.txt", "content": "second",
                             "expected_sha256": created["sha256"],
                             "session_id": session.session_id})
                self.assertEqual(status, 200)
                status, conflict = self._request(
                    base, "/api/file", method="POST",
                    payload={"path": "edited.txt", "content": "stale",
                             "expected_sha256": created["sha256"],
                             "session_id": session.session_id})
                self.assertEqual(status, 409)
                self.assertEqual(conflict["code"], "file_conflict")
                self.assertEqual(conflict["path"], "edited.txt")
                self.assertEqual(conflict["current_sha256"], overwritten["sha256"])
                self.assertEqual((root / "edited.txt").read_text(encoding="utf-8"), "second")

                status, mismatch = self._request(
                    base, "/api/files?" + urllib.parse.urlencode({"session_id": "other"}))
                self.assertEqual(status, 409)
                self.assertEqual(mismatch["code"], "session_mismatch")
                status, mismatch = self._request(
                    base, "/api/file", method="POST",
                    payload={"path": "x.txt", "content": "x",
                             "expected_sha256": "missing", "session_id": "other"})
                self.assertEqual(status, 409)
                self.assertEqual(mismatch["code"], "session_mismatch")

                status, outside = self._request(
                    base, "/api/file?" + urllib.parse.urlencode({"path": "../outside.txt"}))
                self.assertEqual(status, 400)
                self.assertEqual(outside["code"], "path_outside_workspace")
                status, outside = self._request(
                    base, "/api/file", method="POST",
                    payload={"path": "../outside.txt", "content": "x",
                             "expected_sha256": "missing"})
                self.assertEqual(status, 400)
                self.assertEqual(outside["code"], "path_outside_workspace")

    def test_journal_is_hidden_and_protected_and_disabled_writes_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "journal").mkdir()
            (root / "journal" / "secret.txt").write_text("hidden", encoding="utf-8")
            session = _OfflineSession(root)
            for base in self._server(session):
                status, tree = self._request(base, "/api/files?path=.&depth=2")
                self.assertEqual(status, 200)
                self.assertNotIn("journal", {item["path"] for item in tree["items"]})
                status, payload = self._request(
                    base, "/api/file?" + urllib.parse.urlencode({"path": "journal/secret.txt"}))
                self.assertEqual(status, 403)
                self.assertEqual(payload["code"], "journal_protected")
                status, payload = self._request(
                    base, "/api/file", method="POST",
                    payload={"path": "journal/new.txt", "content": "x",
                             "expected_sha256": "missing"})
                self.assertEqual(status, 403)
                self.assertEqual(payload["code"], "journal_protected")

            disabled = _OfflineSession(root / "disabled", allow_write=False)
            for base in self._server(disabled):
                status, payload = self._request(
                    base, "/api/file", method="POST",
                    payload={"path": "new.txt", "content": "x",
                             "expected_sha256": "missing"})
                self.assertEqual(status, 403)
                self.assertEqual(payload["code"], "writes_disabled")

    def test_symlink_outside_workspace_is_rejected_or_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "workspace"
            root.mkdir()
            outside = base / "outside.txt"
            outside.write_text("secret", encoding="utf-8")
            link = root / "escape.txt"
            try:
                link.symlink_to(outside)
            except (OSError, NotImplementedError):
                self.skipTest("symlink not supported on this Windows configuration")
            executor = WebToolExecutor(root)
            with self.assertRaises(ValueError):
                executor.read_file_view("escape.txt")
            tree = executor.list_files_view(".", depth=1)
            self.assertNotIn("escape.txt", {item["path"] for item in tree["items"]})


if __name__ == "__main__":
    unittest.main()
