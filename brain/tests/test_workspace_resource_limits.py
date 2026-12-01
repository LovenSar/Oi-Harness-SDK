import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from aovs.util import AppError, digest, read_bytes_limited
from aovs.workspace import FILE_CAP, Workspace


class BoundedReadTests(unittest.TestCase):
    def test_oversized_stream_is_rejected_without_unbounded_read(self):
        stream = MagicMock(wraps=io.BytesIO(b"x" * 100))
        stream.__enter__.return_value = stream
        with patch.object(Path, "open", return_value=stream):
            with self.assertRaises(AppError) as caught:
                read_bytes_limited(Path("large.bin"), 10)
        self.assertEqual(caught.exception.status, 413)
        stream.read.assert_called_once_with(11)

    def test_exact_limit_is_accepted(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "exact.bin"
            path.write_bytes(b"x" * 10)
            self.assertEqual(read_bytes_limited(path, 10), b"x" * 10)


class WorkspaceResourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = MagicMock()
        self.store.run.return_value = {"project_id": "P1"}
        self.workspace = Workspace(Path(self.tmp.name).resolve(), self.store)
        self.target = self.workspace.root("P1") / "source.py"

    def test_read_rejects_oversized_file_with_capped_read(self):
        self.target.write_bytes(b"x" * (FILE_CAP + 1))
        original_open = Path.open
        reads = []

        class TrackingReader:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.stream.close()

            def read(self, size=-1):
                reads.append(size)
                if size < 0:
                    raise AssertionError("unbounded workspace read")
                return self.stream.read(size)

        def tracked_open(path, *args, **kwargs):
            stream = original_open(path, *args, **kwargs)
            return TrackingReader(stream) if path == self.target and args == ("rb",) else stream

        with patch.object(Path, "open", tracked_open):
            with self.assertRaises(AppError):
                self.workspace.read("P1", "source.py")
        self.assertEqual(reads, [FILE_CAP + 1])

    def test_snapshot_size_and_hash_share_captured_content(self):
        content = b"answer = 42\n"
        self.target.write_bytes(content)
        original_stat = Path.stat
        # Simulate a file growing after filesystem metadata was observed.
        stale_fields = list(original_stat(self.target))
        stale_fields[6] = 1
        stale_stat = os.stat_result(stale_fields)

        def stat(path, *args, **kwargs):
            return stale_stat if path == self.target else original_stat(path, *args, **kwargs)

        with patch.object(Path, "stat", stat):
            self.assertEqual(self.workspace.files("P1"), [
                {"path": "source.py", "size": len(content), "sha": digest(content)}
            ])

    def test_oversized_baseline_blocks_listing_and_writes(self):
        content = b"x" * (FILE_CAP + 1)
        self.target.write_bytes(content)
        actions = [
            lambda: self.workspace.files("P1"),
            lambda: self.workspace.request_write("R1", "source.py", "new", digest(content), "O1"),
            lambda: self.workspace._write("P1", {"path": "source.py", "content": "new", "expected_sha": digest(content)}),
        ]
        with patch.object(Path, "read_bytes", side_effect=AssertionError("unbounded file read")):
            for action in actions:
                with self.subTest(action=action):
                    with self.assertRaises(AppError) as caught:
                        action()
                    self.assertEqual(caught.exception.status, 413)
        self.store.request_approval.assert_not_called()
        self.assertEqual(self.target.read_bytes(), content)

    def test_remote_test_count_ignores_oversized_and_embedded_markers(self):
        self.target.write_bytes(b"answer=42")
        payload = {"image": "python:3.12-slim", "snapshot_sha": self.workspace.snapshot_hash("P1"), "timeout": 90}
        outputs = [
            ("AOVS_TEST_COUNT=" + "9" * 5000, None),
            ("garbage AOVS_TEST_COUNT=12", None),
            ("AOVS_TEST_COUNT=12 trailing", None),
            ("AOVS_TEST_COUNT=42\r\n", 42),
        ]
        with patch.dict(os.environ, {"AOVS_EXECUTION_GATEWAY": "1"}):
            for output, count in outputs:
                with self.subTest(count=count, output_length=len(output)), patch("aovs.sandbox.remote_python", return_value={
                    "exit_code": 0, "timed_out": False, "truncated": False, "output": output,
                }):
                    self.assertEqual(self.workspace._tests("P1", payload)["observed_test_count"], count)

    def test_local_test_log_display_truncation_marks_result_limited(self):
        self.target.write_bytes(b"answer=42")
        payload = {"image": "python:3.12-slim", "snapshot_sha": self.workspace.snapshot_hash("P1"),
                   "timeout": 90, "command": ["python", "-m", "unittest"]}
        process = MagicMock()
        process.poll.return_value = 0
        process.returncode = 0

        def launch(*args, **kwargs):
            kwargs["stdout"].write(b"x" * 200001)
            return process

        with patch.dict(os.environ, {"AOVS_EXECUTION_GATEWAY": "0"}), \
                patch("aovs.workspace.shutil.which", return_value="docker"), \
                patch("aovs.workspace.subprocess.Popen", side_effect=launch), \
                patch("aovs.workspace.subprocess.run"):
            self.assertTrue(self.workspace._tests("P1", payload)["output_limited"])


if __name__ == "__main__":
    unittest.main()
