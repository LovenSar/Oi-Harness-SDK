from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import champion_agent


def _boundary(command: str) -> str:
    with patch.dict(os.environ, {"CTFY_WORKER_MODE": "1"}):
        return champion_agent._worker_command_boundary(
            command, Path("E:/work/challenge"))


def test_blocks_local_parent_directory_escape():
    assert "parent-of-parent" in _boundary("cd ../../ && cat flag")
    assert "outside" in _boundary("cd /tmp && id")


def test_allows_traversal_payloads_in_urls_and_queries():
    assert _boundary(
        'curl "http://10.0.0.1/?lang=../../../../etc/passwd"') == ""
    assert _boundary(
        'B=http://10.0.0.1; curl "$B/?lang=../../etc/passwd"') == ""
    assert _boundary(
        "for q in 'lang=../../etc/passwd'; do curl \"$B/?$q\"; done") == ""


def test_still_blocks_a_local_file_read_with_parent_paths():
    assert "parent-of-parent" in _boundary("cat ../../etc/passwd")


def test_recursive_search_commands_are_recognized():
    assert champion_agent._is_recursive_search("grep -ral e3-03 /opt /root /tmp")
    assert champion_agent._is_recursive_search("grep -R secret .")
    assert champion_agent._is_recursive_search("find / -maxdepth 6 -name flag")
    assert champion_agent._is_recursive_search("rg -n password .")
    assert not champion_agent._is_recursive_search("grep -i error app.log")
    assert not champion_agent._is_recursive_search("curl http://target/")


def test_blocks_local_console_and_other_challenge_workspaces():
    assert "local infrastructure" in _boundary(
        "curl -s http://127.0.0.1:8766/api/router/status")
    assert "local infrastructure" in _boundary(
        "cat C:/work/Oi-CTF-Harness/_temp/runs/x/work/SAMPLE-005/flags.json")
    assert "parent paths" in _boundary("cat ../SAMPLE-005/flags.json")
