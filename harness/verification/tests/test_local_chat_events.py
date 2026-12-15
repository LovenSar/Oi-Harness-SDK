"""Event rendering must not abort a run when the console code page is narrow."""
from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness" / "tools"))
import local_chat_events


class GbkStdout(io.TextIOBase):
    encoding = "gbk"
    errors = "strict"

    def __init__(self):
        self.writes: list[str] = []

    def write(self, text: str) -> int:
        text.encode(self.encoding, self.errors)
        self.writes.append(text)
        return len(text)

    def flush(self) -> None:
        pass


class EventEncodingTests(unittest.TestCase):
    def test_check_mark_does_not_abort_event_printing(self):
        stream = GbkStdout()
        previous = sys.stdout
        sys.stdout = stream
        try:
            local_chat_events.print_events(
                [{"kind": "think", "text": "done ✓"}])
        finally:
            sys.stdout = previous
        self.assertIn("done ?", "".join(stream.writes))

    def test_configure_standard_streams_tolerates_plain_streams(self):
        previous_out, previous_err = sys.stdout, sys.stderr
        sys.stdout = io.StringIO()
        sys.stderr = io.StringIO()
        try:
            local_chat_events.configure_standard_streams()
        finally:
            sys.stdout, sys.stderr = previous_out, previous_err


if __name__ == "__main__":
    unittest.main()
