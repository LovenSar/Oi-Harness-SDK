"""The extracted protocol adapters remain independent and import-compatible."""

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch, sentinel

import pytest


@pytest.mark.parametrize("legacy_first", [False, True])
def test_import_paths_share_one_implementation_in_either_order(legacy_first):
    # Use a clean process so either import order exercises package initialization.
    result = subprocess.run(
        [sys.executable, "-c", """
import importlib
import sys

legacy_first = sys.argv[1] == "True"
paths = (
    ("harness.tools.web_chat.model", "adapters.model.openai_chat"),
    ("harness.tools.web_chat.anthropic_adapter", "adapters.model.anthropic_messages"),
)
for old, new in paths:
    first, second = (old, new) if legacy_first else (new, old)
    first_module = importlib.import_module(first)
    if not legacy_first and old not in sys.modules:
        assert old not in sys.modules
    assert first_module is importlib.import_module(second)
from adapters.model import OpenAIChatAdapter, AnthropicMessagesAdapter
from harness.tools.web_chat import model, anthropic_adapter
assert model.OpenAIChatAdapter is OpenAIChatAdapter
assert anthropic_adapter.AnthropicMessagesAdapter is AnthropicMessagesAdapter
assert issubclass(AnthropicMessagesAdapter, OpenAIChatAdapter)
""", str(legacy_first)],
        cwd=Path(__file__).resolve().parents[3],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[3] / "harness" / "src")},
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_legacy_mock_target_is_the_actual_protocol_hook():
    from adapters.model import openai_chat

    with patch("harness.tools.web_chat.model.request_bytes", sentinel.transport):
        assert openai_chat.request_bytes is sentinel.transport


def test_new_protocol_import_does_not_load_web_frontend():
    result = subprocess.run(
        [sys.executable, "-c", """
import sys
from adapters.model import OpenAIChatAdapter, AnthropicMessagesAdapter
assert OpenAIChatAdapter.__module__ == 'adapters.model.openai_chat'
assert AnthropicMessagesAdapter.__module__ == 'adapters.model.anthropic_messages'
assert not any(name == 'harness.tools.web_chat' or name.startswith('harness.tools.web_chat.')
               for name in sys.modules)
"""],
        cwd=Path(__file__).resolve().parents[3],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[3] / "harness" / "src")},
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
