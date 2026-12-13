"""Focused Textual Pilot checks for the optional terminal interface."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

pytest.importorskip("textual")

from textual.widgets import Button, Input, Static, TextArea

from tools.tui.app import ApprovalScreen, OiTuiApp
from tools.tui.views import DiagnosticsPanel, TraceCard, run_duration_seconds


class _EventSignalSession:
    def __init__(self, session_id: str, db_path: Path) -> None:
        self.session_id = session_id
        self.db_path = db_path
        self.model = "test-model"
        self.status = "ready"
        self.busy = False
        self.debug = False
        self.run_elapsed_seconds = None
        self.last_run_started_at = None
        self.last_run_duration_seconds = None
        self._event_signal = False

    def drain(self) -> list[dict[str, str]]:
        return []

    def pending(self) -> list[dict[str, str]]:
        return []

    def notify_event(self) -> None:
        self._event_signal = True

    def take_event_poll_signal(self) -> bool:
        pending = self._event_signal
        self._event_signal = False
        return pending


class _ReaderProbe:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.error = ""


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


def test_pilot_polls_on_session_event_and_keeps_timer_fallback() -> None:
    async def exercise() -> None:
        ledger = Path("session.db")
        session = _EventSignalSession("session-1", ledger)
        reader = _ReaderProbe(session.session_id)
        app = OiTuiApp()
        app.session = session
        app.reader = reader
        app._reader_path = ledger
        app._session_action_busy = True
        app._next_poll = time.monotonic() + 30
        calls: list[object] = []

        def start_poll() -> None:
            calls.append(app.reader)
            app._trace_busy = True

        app._start_trace_poll = start_poll
        async with app.run_test(size=(110, 36)) as pilot:
            await pilot.pause()

            switched = _EventSignalSession("session-2", Path("other.db"))
            app.session = switched
            switched.notify_event()
            app._tick()
            assert calls == []
            assert switched._event_signal

            app.session = session
            session.notify_event()
            app._trace_busy = True
            app._tick()
            assert calls == []
            assert session._event_signal

            app._trace_busy = False
            app._tick()
            assert calls == [reader]
            assert not session._event_signal

            app._trace_busy = False
            app._next_poll = 0
            app._tick()
            assert calls == [reader, reader]

    asyncio.run(exercise())


def test_run_duration_uses_current_run_and_handles_ledger_edge_cases() -> None:
    events = [
        {"kind": "run_summary", "run_id": "older",
         "data": {"duration_seconds": 91}},
        {"kind": "run_started", "run_id": "latest", "time": 100},
        {"kind": "run_finished", "run_id": "latest", "time": 107.5},
        {"kind": "run_summary", "run_id": "latest",
         "data": {"duration_seconds": -1}},
    ]
    assert run_duration_seconds(events) == 7.5
    assert run_duration_seconds([
        {"kind": "run_started", "run_id": "active", "time": 100},
    ], now=104, allow_running=True) == 4
    assert run_duration_seconds([
        {"kind": "run_summary", "run_id": "bad",
         "data": {"duration_seconds": "unknown"}},
    ]) is None


def test_diagnostics_filter_keyboard_selection_and_page_button_are_preserved() -> None:
    async def exercise() -> None:
        app = OiTuiApp()
        app.events = [
            {"seq": 1, "kind": "model_started", "summary": "first"},
            {"seq": 2, "kind": "tool_started", "summary": "second"},
        ]
        async with app.run_test(size=(120, 40)) as pilot:
            app.action_switch_page("logs")
            query = app.query_one("#log-query", Input)
            query.value = "kind:model"
            await pilot.pause()
            panel = app.query_one(DiagnosticsPanel)
            cards = list(panel.query(TraceCard))
            assert [card.event["seq"] for card in cards] == [1]

            app.action_switch_page("trace")
            await pilot.pause()
            cards = list(panel.query(TraceCard))
            assert [card.event["seq"] for card in cards] == [1, 2]
            cards[0].focus()
            await pilot.press("down")
            await pilot.pause()
            assert panel.selected_seq == 1
            await pilot.press("down")
            await pilot.pause()
            assert panel.selected_seq == 2
            await pilot.press("enter")
            await pilot.pause()
            assert "second" in str(app.query_one("#detail-panel", Static).content)

            await pilot.click("#page-budget")
            await pilot.pause()
            assert app._diag_view == "budget"

    asyncio.run(exercise())


def test_budget_and_context_use_the_same_selected_real_run() -> None:
    async def exercise() -> None:
        app = OiTuiApp()
        app.events = [
            {"seq": 1, "kind": "run_started", "run_id": "run-A"},
            {"seq": 2, "kind": "context_compacted", "run_id": "run-A",
             "data": {"trigger": "auto", "original_message_count": 30,
                      "compacted_message_count": 10}},
            {"seq": 3, "kind": "budget_snapshot", "run_id": "run-A",
             "data": {"accounted_model_tokens": 111, "max_model_tokens": 1000}},
            {"seq": 4, "kind": "run_finished", "run_id": "run-A"},
            {"seq": 5, "kind": "run_started", "run_id": "run-B"},
            {"seq": 6, "kind": "budget_snapshot", "run_id": "run-B",
             "data": {"accounted_model_tokens": 222, "max_model_tokens": 1000}},
            {"seq": 7, "kind": "model_started", "run_id": "run-B",
             "data": {"estimated_request_tokens": 333}},
            {"seq": 8, "kind": "run_summary", "run_id": "run-B",
             "data": {"accounted_model_tokens": 444}},
            {"seq": 9, "kind": "budget_snapshot", "task_id": "task-only-1",
             "data": {"accounted_model_tokens": 999}},
            {"seq": 10, "kind": "context_compacted", "task_id": "task-only-1",
             "data": {"trigger": "manual", "original_message_count": 90,
                      "compacted_message_count": 9}},
        ]

        async with app.run_test(size=(120, 40)):
            app.action_switch_page("budget")
            budget = str(app.query_one("#diag-summary", Static).content)
            assert "222" in budget
            assert "111" not in budget
            assert "999" not in budget

            app.action_switch_page("context")
            context = str(app.query_one("#diag-summary", Static).content)
            assert "333" in context
            assert "30 → 10" not in context
            assert "90 → 9" not in context

            app._handle_command("/trace run-A")
            app._handle_command("/budget")
            budget = str(app.query_one("#diag-summary", Static).content)
            assert "111" in budget
            assert "222" not in budget
            assert "999" not in budget

            app._handle_command("/context")
            context = str(app.query_one("#diag-summary", Static).content)
            assert "30 → 10" in context
            assert "333" not in context
            assert "90 → 9" not in context

            app._handle_command("/trace run-B")
            app._handle_command("/budget")
            budget = str(app.query_one("#diag-summary", Static).content)
            assert "222" in budget
            assert "111" not in budget

            app._handle_command("/context")
            context = str(app.query_one("#diag-summary", Static).content)
            assert "333" in context
            assert "30 → 10" not in context

    asyncio.run(exercise())


def test_long_timeline_home_end_and_task_filter_stay_in_scope() -> None:
    async def exercise() -> None:
        app = OiTuiApp()
        app.events = [
            {"seq": 1, "kind": "task_note", "task_id": "task-only-1",
             "summary": "task-only marker"},
            {"seq": 2, "kind": "run_started", "run_id": "run-A",
             "summary": "run A started"},
            *({"seq": seq, "kind": "task_event", "run_id": "run-A",
               "summary": f"run A event {seq}"} for seq in range(3, 302)),
            {"seq": 302, "kind": "run_finished", "run_id": "run-A",
             "summary": "run A finished"},
            {"seq": 303, "kind": "run_started", "run_id": "run-B",
             "summary": "run B started"},
            {"seq": 304, "kind": "run_finished", "run_id": "run-B",
             "summary": "run B finished"},
        ]

        async with app.run_test(size=(76, 24)) as pilot:
            app.action_switch_page("trace")
            await pilot.pause()
            panel = app.query_one(DiagnosticsPanel)
            trace_list = app.query_one("#trace-list")
            cards = list(panel.query(TraceCard))
            assert len(cards) == 300
            assert cards[-1].event["seq"] == 304
            assert "Home/End" in str(app.query_one("#diag-summary", Static).content)

            cards[-1].focus()
            await pilot.press("home")
            await pilot.pause()
            assert panel.selected_seq == 1
            assert any(card.event["seq"] == 1 for card in panel.query(TraceCard))
            await pilot.press("enter")
            await pilot.pause()
            assert "task-only marker" in str(
                app.query_one("#detail-panel", Static).content)

            app.action_switch_page("logs")
            query = app.query_one("#log-query", Input)
            query.value = "task:task-only-1"
            await pilot.pause()
            assert [card.event["seq"] for card in panel.query(TraceCard)] == [1]

            app._handle_command("/trace run-A")
            await pilot.pause()
            cards = list(panel.query(TraceCard))
            assert cards
            assert all(card.event.get("run_id") == "run-A" for card in cards)

            cards[-1].focus()
            trace_list.scroll_end(animate=False)
            await pilot.pause()
            await pilot.press("end")
            await pilot.pause()
            assert panel.selected_seq == 302
            assert "run-A" in str(app.query_one("#detail-panel", Static).content)

            await pilot.press("home")
            await pilot.pause()
            assert panel.selected_seq == 2
            await pilot.press("down")
            await pilot.press("enter")
            await pilot.pause()
            detail = str(app.query_one("#detail-panel", Static).content)
            assert "run A event 3" in detail
            assert "run-B" not in detail
            assert all(card.event.get("run_id") == "run-A"
                       for card in panel.query(TraceCard))

    asyncio.run(exercise())


def test_status_bar_shows_current_and_read_only_run_duration_on_narrow_screen() -> None:
    async def exercise() -> None:
        active = _EventSignalSession("active-run", Path("active.db"))
        active.busy = True
        active.status = "running"
        active.run_elapsed_seconds = 2.7
        live = OiTuiApp()
        live.session = active
        live._session_action_busy = True
        live.events = [{"kind": "run_summary", "run_id": "old",
                        "data": {"duration_seconds": 91}}]
        async with live.run_test(size=(76, 24)):
            live._update_status()
            status = str(live.query_one("#status-bar", Static).content)
            assert "耗时 2s" in status
            assert "91s" not in status

        read_only = OiTuiApp()
        read_only.read_only = True
        read_only.reader = _ReaderProbe("inspect-session-id")
        read_only._reader_path = Path("inspect.db")
        read_only.events = [
            {"kind": "run_started", "run_id": "recent", "time": 100},
            {"kind": "run_finished", "run_id": "recent", "time": 108.4},
            {"kind": "run_summary", "run_id": "recent",
             "data": {"duration_seconds": -3}},
        ]
        async with read_only.run_test(size=(76, 24)):
            read_only._update_status()
            status = str(read_only.query_one("#status-bar", Static).content)
            assert "只读复盘" in status
            assert "耗时 8s" in status
            assert "inspect-session-id" in status
            assert "新会话" not in status

    asyncio.run(exercise())


def test_status_bar_turns_are_scoped_to_the_current_live_run() -> None:
    async def exercise() -> None:
        session = _EventSignalSession("live-session", Path("live.db"))
        session.last_run_started_at = 100
        session.run_elapsed_seconds = 2.7
        app = OiTuiApp()
        app.session = session
        app.reader = _ReaderProbe(session.session_id)
        app._reader_path = session.db_path
        app.events = [
            {"kind": "run_started", "run_id": "old", "time": 90},
            {"kind": "model_started", "run_id": "old", "turn": 8},
            {"kind": "run_finished", "run_id": "old", "time": 99},
            {"kind": "run_started", "run_id": "current", "time": 101},
            {"kind": "model_started", "run_id": "current", "turn": 1},
        ]
        async with app.run_test(size=(76, 24)):
            app._update_status()
            status = str(app.query_one("#status-bar", Static).content)
            assert "1轮" in status
            assert "8轮" not in status

            app.events = app.events[:3]
            app._update_status()
            status = str(app.query_one("#status-bar", Static).content)
            assert "0轮" in status
            assert "8轮" not in status

        unattached = OiTuiApp()
        unattached.session = session
        async with unattached.run_test(size=(76, 24)):
            unattached._update_status()
            status = str(unattached.query_one("#status-bar", Static).content)
            assert "live-session" in status
            assert "0轮" in status

    asyncio.run(exercise())


def test_status_bar_uses_reader_when_live_session_and_ledger_do_not_match() -> None:
    async def exercise() -> None:
        live = _EventSignalSession("session-A", Path("session-A.db"))
        live.model = "model-A"
        live.status = "completed"
        live.last_run_duration_seconds = 42.0
        app = OiTuiApp()
        app.session = live
        app.model = "model-A"
        app.events = [
            {"kind": "run_started", "run_id": "scenario-run", "time": 100},
            {"kind": "model_started", "run_id": "scenario-run", "turn": 1},
            {"kind": "run_finished", "run_id": "scenario-run", "time": 103},
            {"kind": "run_summary", "run_id": "scenario-run",
             "data": {"duration_seconds": 3}},
        ]
        async with app.run_test(size=(110, 36)):
            for reader_id, reader_path, displayed_id in (
                    ("session-A", Path("scenario-B.db"), "session-A"),
                    ("session-B", Path("session-A.db"), "session-B")):
                app.reader = _ReaderProbe(reader_id)
                app._reader_path = reader_path
                app._update_status()
                status = str(app.query_one("#status-bar", Static).content)
                assert displayed_id in status
                assert "耗时 3s" in status
                assert "第 1 轮" in status
                assert "model-A" not in status
                assert "耗时 42s" not in status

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
