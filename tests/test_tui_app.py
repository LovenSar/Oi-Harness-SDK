"""Focused Textual Pilot checks for the optional terminal interface."""
from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("textual")

from textual.widgets import Button, Static, TextArea

from tools.tui.app import ApprovalScreen, OiTuiApp


def test_pilot_switches_between_wide_and_narrow_pages() -> None:
    async def exercise() -> None:
        wide = OiTuiApp()
        async with wide.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            assert wide.query_one("#chat-pane").display
            assert wide.query_one("#diagnostics-pane").display
            await pilot.press("f3")
            await pilot.pause()
            assert wide._diag_view == "budget"

        narrow = OiTuiApp()
        async with narrow.run_test(size=(76, 24)) as pilot:
            await pilot.pause()
            assert narrow.query_one("#chat-pane").display
            assert not narrow.query_one("#diagnostics-pane").display
            await pilot.press("f4")
            await pilot.pause()
            assert not narrow.query_one("#chat-pane").display
            assert narrow.query_one("#diagnostics-pane").display
            assert narrow._diag_view == "context"

    asyncio.run(exercise())


def test_pilot_handles_help_command_without_creating_a_session() -> None:
    async def exercise() -> None:
        app = OiTuiApp()
        async with app.run_test(size=(110, 36)) as pilot:
            prompt = app.query_one("#prompt", TextArea)
            prompt.text = "/help"
            await pilot.press("ctrl+enter")
            await pilot.pause()
            notice = str(app.query_one("#notice", Static).content)
            assert "/new" in notice
            assert app.session is None

    asyncio.run(exercise())


def test_blocked_approval_disables_allow_and_shows_parameters() -> None:
    async def exercise() -> None:
        app = OiTuiApp()
        async with app.run_test(size=(110, 36)) as pilot:
            app.push_screen(ApprovalScreen({
                "run_id": "run-1",
                "call_id": "call-1",
                "name": "shell",
                "arguments": '{"command":"echo [bold]unsafe[/bold]"}',
                "blocked": "安全策略阻止",
            }))
            await pilot.pause()
            assert app.screen.query_one("#approval-allow", Button).disabled
            params = str(app.screen.query_one("#approval-args", Static).content)
            assert "echo [bold]unsafe[/bold]" in params

    asyncio.run(exercise())


def test_cli_dispatches_tui_before_web_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    import main as launcher
    import tools.tui.app as tui_app

    captured: dict[str, object] = {}
    monkeypatch.setattr(launcher, "_force_utf8", lambda: None)
    monkeypatch.setattr(launcher, "run", lambda _args: pytest.fail("web startup was called"))

    def fake_run_tui(**kwargs: object) -> int:
        captured.update(kwargs)
        return 17

    monkeypatch.setattr(tui_app, "run_tui", fake_run_tui)
    assert launcher.main([
        "--tui", "--workspace", "workspace", "--model", "test-model",
        "--base-url", "http://127.0.0.1:1234/v1", "--context-window", "4096",
        "--compact-budget", "2048",
    ]) == 17
    assert captured["workspace"].as_posix() == "workspace"
    assert captured["model"] == "test-model"
    assert captured["context_window"] == 4096
    assert captured["compact_budget"] == 2048
