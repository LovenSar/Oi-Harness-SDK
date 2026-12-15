"""Platform configuration is not a harness concern.

The harness used to let the model point the console at a competition. The
platform endpoint and credential contract belongs to the runtime, so the tool
was removed from the registry and the helper now refuses with a pointer to
the platform documentation.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "harness" / "tools"))

from adapters.ctf import champion_agent  # noqa: E402
from agent_runtime.tools import TOOL_SPECS  # noqa: E402


def test_platform_configuration_is_not_a_registered_tool():
    # The tool was removed from the registry: the platform contract belongs
    # to the runtime, and the model reads the platform doc itself.
    assert "configure_platform" not in TOOL_SPECS


def test_the_helper_refuses_and_points_at_the_platform_doc():
    result = champion_agent.configure_platform(
        {"competition": "https://ctfy.io/competitions/c1"})
    assert result.startswith("Error:")
    assert "not a harness concern" in result


def test_the_helper_ignores_worker_mode_because_it_never_configures():
    # The refusal is unconditional: there is no console to configure, so no
    # worker-mode branch exists to take.
    assert "worker mode" not in champion_agent.configure_platform(
        {"competition": "https://ctfy.io/competitions/c1"})


def test_the_prompt_does_not_announce_the_removed_tool():
    prompt = champion_agent.build_system_prompt(
        {"challenge": {"id": "C1"}}, {}, {})
    assert "configure_platform" not in prompt
