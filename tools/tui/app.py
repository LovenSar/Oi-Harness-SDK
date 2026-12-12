"""Chinese terminal UI for live sessions and runtime-ledger inspection."""
from __future__ import annotations

import asyncio
from functools import partial
import json
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Footer, Header, Input, Static, TextArea

from tools.tui.diagnostics import TraceReader, clean_text, filter_events, panel_text
from tools.tui.scenarios import SCENARIOS, run_scenario
from tools.tui.session import TerminalSession, list_sessions
from tools.tui.views import ApprovalScreen, ChoiceScreen, TraceCard, plain_text


ROOT = Path(__file__).resolve().parents[2]
SESSION_ROOT = ROOT / "_temp" / "tui"


def _plain(value: Any, limit: int = 2000) -> str:
    return plain_text(value, limit=limit)


class OiTuiApp(App[None]):
    """Terminal front end. Sessions and ledger reads are created in workers."""

    TITLE = "Oi · 终端工作台"
    SUB_TITLE = "本地运行时"
    CSS_PATH = "app.tcss"

    BINDINGS = [
        ("f1", "switch_page('chat')", "对话"),
        ("f2", "switch_page('trace')", "时间线"),
        ("f3", "switch_page('budget')", "预算"),
        ("f4", "switch_page('context')", "上下文"),
        ("f5", "switch_page('logs')", "日志"),
        Binding("ctrl+enter", "send", "发送", priority=True),
        Binding("ctrl+s", "send", "发送", priority=True),
        Binding("ctrl+c", "interrupt", "中止运行", priority=True),
        ("ctrl+q", "quit", "退出"),
    ]

    def __init__(self, *, workspace: Path | None = None, model: str | None = None,
                 base_url: str | None = None, context_window: int = 32000,
                 compact_budget: int = 16000, scenario: str | None = None,
                 inspect_path: Path | None = None) -> None:
        super().__init__()
        self.workspace = workspace
        self.model = model
        self.base_url = base_url
        self.context_window = context_window
        self.compact_budget = compact_budget
        self.initial_scenario = scenario
        self.inspect_path = Path(inspect_path) if inspect_path is not None else None
        self.read_only = self.inspect_path is not None
        self.session: TerminalSession | None = None
        self.reader: TraceReader | None = None
        self.events: list[dict[str, Any]] = []
        self.messages: list[tuple[str, str, str]] = []
        self.tool_events: list[dict[str, Any]] = []
        self.debug_messages: list[str] = []
        self.debug_enabled = False
        self.scenario_result: dict[str, Any] | None = None
        self._page = "chat"
        self._diag_view = "trace"
        self._trace_filter = ""
        self._log_query = ""
        self._selected_seq: int | None = None
        self._reader_generation = 0
        self._trace_lock = threading.Lock()
        self._trace_busy = False
        self._next_poll = 0.0
        self._sending = False
        self._session_action_busy = False
        self._streaming = False
        self._scenario_cancel: threading.Event | None = None
        self._scenario_busy = False
        self._approval_key: tuple[str, str] | None = None
        self._approval_busy = False
        self._pending_busy = False
        self._reader_path: Path | None = None
        self._chat_generation = 0
        self._rendered_chat_generation = -1
        self._rendered_message_count = 0
        self._rendered_last_message: tuple[str, str, str] | None = None
        self._chat_dirty = False
        self._trace_render_key: tuple[Any, ...] | None = None
        self._last_status_text = ""

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        yield Static(id="status-bar", markup=False)
        with Horizontal(id="page-tabs"):
            yield Button("F1 对话", id="page-chat", variant="primary")
            yield Button("F2 时间线", id="page-trace")
            yield Button("F3 预算", id="page-budget")
            yield Button("F4 上下文", id="page-context")
            yield Button("F5 日志", id="page-logs")
        with Horizontal(id="main-layout"):
            with Vertical(id="chat-pane"):
                yield Static("对话", classes="section-title", markup=False)
                yield VerticalScroll(id="chat-scroll")
                yield Static("工具调用", id="tool-title", classes="section-title", markup=False)
                yield VerticalScroll(id="tool-scroll")
            with Vertical(id="diagnostics-pane"):
                yield Static("运行诊断", classes="section-title", markup=False)
                yield Input(placeholder="日志过滤：level:WARN kind:model turn:2 run:前缀 关键词",
                            id="log-query")
                yield Static("等待会话或选择 --inspect 数据库。", id="diag-summary", markup=False)
                yield VerticalScroll(id="trace-list")
                yield Static("选择一条事件查看详情。", id="detail-panel", markup=False)
                yield Static("调试预览已关闭。", id="debug-panel", markup=False)
        with Vertical(id="composer"):
            yield Static("", id="notice", markup=False)
            yield TextArea("", placeholder="输入消息；Enter 换行，Ctrl+Enter 或 Ctrl+S 发送。输入 /help 查看命令。",
                           soft_wrap=True, show_line_numbers=False, id="prompt")
            with Horizontal(id="send-row"):
                yield Static("Enter 换行 · Ctrl+Enter / Ctrl+S 发送 · Ctrl+C 中止", markup=False)
                yield Button("发送", variant="primary", id="send-button")
        yield Footer()

    def on_mount(self) -> None:
        self.set_interval(0.25, self._tick)
        self.set_interval(1.0, self._update_status)
        self._update_status()
        self._apply_responsive(self.size.width)
        self.query_one("#prompt", TextArea).focus()
        if self.inspect_path is not None:
            self._start_inspect(self.inspect_path)
        if self.initial_scenario:
            self._start_scenario(self.initial_scenario)

    def on_resize(self, event: Any) -> None:
        self._apply_responsive(event.size.width)

    def _apply_responsive(self, width: int) -> None:
        if not self.is_mounted:
            return
        narrow = width < 100
        compact = self.size.height < 30
        self.set_class(narrow, "narrow")
        self.set_class(compact, "compact")
        self.query_one("#chat-pane").display = not narrow or self._page == "chat"
        self.query_one("#diagnostics-pane").display = not narrow or self._page != "chat"

    def _update_status(self) -> None:
        if not self.is_mounted:
            return
        session = self.session
        if self.read_only:
            state = "只读复盘"
        elif session is None:
            state = "待命 · 首条消息时创建会话"
        else:
            state = "运行中" if session.busy else _plain(session.status, 80)
        model = _plain(session.model if session is not None else (self.model or "未选择"), 100)
        session_id = _plain(session.session_id if session is not None else "新会话", 60)
        turns = max((event.get("turn") or 0 for event in self.events), default=0)
        if self.size.width < 100:
            status = f"{state} · {model} · {session_id} · {turns}轮"
        else:
            now = datetime.now().astimezone().strftime("%H:%M:%S %Z")
            status = f"{state} · {now} · 模型 {model} · 第 {turns} 轮 · 会话 {session_id}"
        if status != self._last_status_text:
            self.query_one("#status-bar", Static).update(Text(status))
            self._last_status_text = status

    def _drain_session_messages(self) -> None:
        session = self.session
        if session is None:
            return
        for message in session.drain():
            self._consume_session_message(message)
        if self._chat_dirty:
            self._chat_dirty = False
            self._render_chat()

    def _tick(self) -> None:
        if self.session is not None:
            try:
                self._drain_session_messages()
                self._check_pending()
            except Exception as exc:
                self._set_notice(f"会话状态读取失败：{type(exc).__name__}: {_plain(exc, 200)}")
        if self.reader is not None and not self._trace_busy and time.monotonic() >= self._next_poll:
            self._start_trace_poll()
        self._update_status()

    def _consume_session_message(self, message: dict[str, Any]) -> None:
        kind = str(message.get("kind", ""))
        text = _plain(message.get("text", ""), 8000)
        if kind == "token":
            if (not self._streaming or not self.messages or
                    self.messages[-1][2] != "assistant"):
                self.messages.append(("助手", "", "assistant"))
            self._streaming = True
            role, current, style = self.messages[-1]
            self.messages[-1] = (role, current + text, style)
            self._chat_dirty = True
        elif kind == "answer":
            if (self._streaming and self.messages and
                    self.messages[-1][2] == "assistant"):
                role, _, style = self.messages[-1]
                self.messages[-1] = (role, text, style)
            else:
                self.messages.append(("助手", text, "assistant"))
            self._streaming = False
            self._chat_dirty = True
        elif kind in {"error", "notice"}:
            self._set_notice(text)
        elif kind == "preview" and self.session is not None and self.session.debug:
            self.debug_messages.append(text)
            self._render_debug()

    def _check_pending(self) -> None:
        if (self._approval_key is not None or self._approval_busy or
                self._pending_busy or self.read_only or self._scenario_busy or
                self._session_action_busy or self.session is None):
            return
        self._pending_busy = True
        self.run_worker(partial(self._pending_job, self.session), thread=True,
                        group="pending", exclusive=True)

    def _pending_job(self, session: TerminalSession) -> None:
        try:
            requests = session.pending()
            error = ""
        except Exception as exc:
            requests = []
            error = f"审批队列读取失败：{type(exc).__name__}: {_plain(exc, 300)}"
        self.call_from_thread(self._pending_ready, session, requests, error)

    def _pending_ready(self, session: TerminalSession, requests: list[dict[str, Any]],
                       error: str) -> None:
        self._pending_busy = False
        if session is not self.session:
            return
        if error:
            self._set_notice(error)
            return
        if self._approval_key is not None or self._approval_busy or not requests:
            return
        request = requests[0]
        raw_args = request.get("arguments")
        safe_args = (isinstance(raw_args, str) and len(raw_args) <= 4000 and
                     clean_text(raw_args, limit=4000) == raw_args)
        if not safe_args and not request.get("blocked"):
            request = {**request, "blocked": "参数过长或含终端控制字符，无法安全展示"}
        self._approval_can_allow = safe_args and not bool(request.get("blocked"))
        self._approval_key = (str(request.get("run_id", "")),
                              str(request.get("call_id", "")))
        self.push_screen(ApprovalScreen(request), self._approval_result)

    def _approval_result(self, result: tuple[str, str, bool] | None) -> None:
        if result is None:
            self._approval_key = None
            return
        run_id, call_id, allow = result
        if allow and not getattr(self, "_approval_can_allow", False):
            self._approval_key = None
            self._set_notice("参数无法安全展示，本次调用不能批准。")
            return
        session = self.session
        if session is None:
            self._approval_key = None
            return
        self._drain_session_messages()
        self._streaming = False
        self._approval_busy = True
        self.run_worker(partial(self._approve_job, session, run_id, call_id, allow),
                        thread=True, group="approval", exclusive=True)

    def _approve_job(self, session: TerminalSession, run_id: str, call_id: str,
                     allow: bool) -> None:
        try:
            session.approve(run_id, call_id, allow)
            message = "已批准本次调用。" if allow else "已拒绝本次调用。"
        except Exception as exc:
            message = f"审批失败：{type(exc).__name__}: {_plain(exc, 300)}"
        self.call_from_thread(self._approval_done, message)

    def _approval_done(self, message: str) -> None:
        self._approval_key = None
        self._approval_busy = False
        self._set_notice(message)

    def _start_inspect(self, path: Path) -> None:
        self._set_notice("正在以只读方式打开运行账本…")
        self.run_worker(partial(self._inspect_job, path), thread=True,
                        group="inspect", exclusive=True)

    def _inspect_job(self, path: Path) -> None:
        try:
            reader = TraceReader(path)
            self.call_from_thread(self._attach_reader, reader, [], "", False, path)
        except Exception as exc:
            self.call_from_thread(self._set_notice,
                                  f"账本打开失败：{type(exc).__name__}: {_plain(exc, 300)}")

    def _attach_reader(self, reader: TraceReader, history: list[dict[str, Any]],
                       notice: str = "", preserve_messages: bool = False,
                       ledger_path: Path | None = None, pending_user: str = "") -> None:
        self.reader = reader
        self._reader_path = Path(ledger_path) if ledger_path is not None else None
        self._reader_generation += 1
        self._trace_busy = False
        self._trace_render_key = None
        self.events = []
        self.tool_events = []
        self.debug_messages.clear()
        self._selected_seq = None
        self._streaming = False
        self._pending_busy = False
        if not preserve_messages:
            visible_history = [item for item in history
                               if item.get("role") in {"user", "assistant"}]
            if pending_user and not (visible_history and
                                     visible_history[-1].get("role") == "user" and
                                     visible_history[-1].get("content") == pending_user):
                visible_history.append({"role": "user", "content": pending_user})
            self.messages = [("你" if item.get("role") == "user" else "助手",
                              _plain(item.get("content", ""), 8000),
                              "user" if item.get("role") == "user" else "assistant")
                             for item in visible_history]
            self._chat_generation += 1
        self._render_chat()
        self._render_tools()
        if notice:
            self._set_notice(notice)
        self._next_poll = 0.0
        self._render_diagnostics()

    def _start_trace_poll(self) -> None:
        reader = self.reader
        if reader is None:
            return
        self._trace_busy = True
        self._next_poll = time.monotonic() + 0.65
        generation = self._reader_generation
        self.run_worker(partial(self._trace_poll_job, reader, generation),
                        thread=True, group="trace-poll", exclusive=True)

    def _trace_poll_job(self, reader: TraceReader, generation: int) -> None:
        try:
            with self._trace_lock:
                batch = reader.poll()
            has_more = bool(reader.has_more)
            error = _plain(reader.error, 500) if reader.error else ""
        except Exception as exc:
            batch, has_more = [], False
            error = f"{type(exc).__name__}: {_plain(exc, 400)}"
        try:
            self.call_from_thread(self._apply_trace_batch, generation, batch, has_more, error)
        except RuntimeError:
            pass

    def _apply_trace_batch(self, generation: int, batch: list[dict[str, Any]],
                           has_more: bool, error: str) -> None:
        if generation != self._reader_generation:
            self._trace_busy = False
            return
        self._trace_busy = False
        if batch:
            self.events.extend(batch)
            for event in batch:
                kind = str(event.get("kind", "")).casefold()
                if "tool" in kind or "approval" in kind or kind == "control_decision":
                    self.tool_events.append(event)
            self._render_tools()
            self._render_diagnostics()
        if error:
            self._set_notice(f"账本暂不可读，将继续重试：{error}")
        if has_more:
            self._next_poll = 0.0

    def _render_chat(self) -> None:
        if not self.is_mounted:
            return
        container = self.query_one("#chat-scroll", VerticalScroll)
        if self._rendered_chat_generation != self._chat_generation:
            container.remove_children()
            self._rendered_chat_generation = self._chat_generation
            self._rendered_message_count = 0
            self._rendered_last_message = None
        if self._rendered_message_count > len(self.messages):
            container.remove_children()
            self._rendered_message_count = 0
        for title, body, style in self.messages[self._rendered_message_count:]:
            label = Text(f"{title}\n{body}")
            classes = "chat-message" + (f" chat-{style}" if style else "")
            container.mount(Static(label, markup=False, classes=classes))
            self._rendered_message_count += 1
        if self.messages and self._rendered_last_message != self.messages[-1]:
            try:
                title, body, _style = self.messages[-1]
                container.children[-1].update(Text(f"{title}\n{body}"))
            except IndexError:
                pass
            self._rendered_last_message = self.messages[-1]
        container.scroll_end(animate=False)

    def _render_tools(self) -> None:
        if not self.is_mounted:
            return
        container = self.query_one("#tool-scroll", VerticalScroll)
        visible = bool(self.tool_events)
        container.display = visible
        self.query_one("#tool-title", Static).display = visible
        container.remove_children()
        if not self.tool_events:
            return
        for event in self.tool_events[-30:]:
            summary = _plain(event.get("summary", ""), 300)
            data = _plain(json.dumps(event.get("data", {}), ensure_ascii=False, default=str), 1200)
            container.mount(Static(Text(f"{event.get('kind', 'tool')} · {summary}\n{data}"),
                                    markup=False, classes="tool-card"))

    def _render_diagnostics(self) -> None:
        if not self.is_mounted:
            return
        summary_widget = self.query_one("#diag-summary", Static)
        log_query = self.query_one("#log-query", Input)
        log_query.display = self._diag_view == "logs"
        show_trace = self._diag_view in {"trace", "logs"}
        trace_list = self.query_one("#trace-list", VerticalScroll)
        detail_panel = self.query_one("#detail-panel", Static)
        trace_list.display = show_trace
        detail_panel.display = show_trace
        if self._diag_view == "budget":
            summary = panel_text(self.events, "budget")
        elif self._diag_view == "context":
            summary = panel_text(self.events, "context")
        elif self._diag_view == "logs":
            summary = f"日志过滤：{self._log_query or '（无）'}\n匹配事件：{len(self._visible_events())} 条"
        else:
            summary = f"运行时间线 · {len(self.events)} 条事件（方向键浏览，Enter 查看详情）"
            if self.reader and self.reader.error:
                summary += f"\n账本状态：{self.reader.error}"
        summary_widget.update(Text(_plain(summary, 4000)))

        events = self._visible_events()
        visible_events = events[-300:]
        render_key = (self._diag_view, self._trace_filter, self._log_query,
                      tuple(event.get("seq") for event in visible_events))
        if render_key != self._trace_render_key:
            trace_list.remove_children()
            for event in visible_events:
                trace_list.mount(TraceCard(event, selected=event.get("seq") == self._selected_seq))
            self._trace_render_key = render_key
        else:
            self._update_trace_selection()
        selected = next((event for event in events if event.get("seq") == self._selected_seq), None)
        if selected is None:
            detail = "选择一条事件查看详情。"
        else:
            detail = json.dumps(selected, ensure_ascii=False, indent=2, default=str)
        detail_panel.update(Text(_plain(detail, 6000)))
        self._render_debug()

    def _visible_events(self) -> list[dict[str, Any]]:
        query = " ".join(part for part in (
            f"run:{self._trace_filter}" if self._trace_filter else "",
            self._log_query if self._diag_view == "logs" else "",
        ) if part)
        return filter_events(self.events, query)

    def _render_debug(self) -> None:
        if not self.is_mounted:
            return
        enabled = bool(self.session and self.session.debug)
        panel = self.query_one("#debug-panel", Static)
        panel.display = enabled
        if enabled:
            body = "调试预览（脱敏，仅内存）：\n" + "\n\n".join(self.debug_messages[-20:])
            panel.update(Text(_plain(body, 6000)))

    def _set_notice(self, message: str) -> None:
        if self.is_mounted:
            notice = self.query_one("#notice", Static)
            notice.display = bool(message)
            if message:
                notice.update(Text(_plain(message, 1000)))

    @on(Button.Pressed, "#send-button")
    def send_button(self, _event: Button.Pressed) -> None:
        self.action_send()

    @on(Button.Pressed, "#page-chat")
    def page_chat(self, _event: Button.Pressed) -> None:
        self.action_switch_page("chat")

    @on(Button.Pressed, "#page-trace")
    def page_trace(self, _event: Button.Pressed) -> None:
        self.action_switch_page("trace")

    @on(Button.Pressed, "#page-budget")
    def page_budget(self, _event: Button.Pressed) -> None:
        self.action_switch_page("budget")

    @on(Button.Pressed, "#page-context")
    def page_context(self, _event: Button.Pressed) -> None:
        self.action_switch_page("context")

    @on(Button.Pressed, "#page-logs")
    def page_logs(self, _event: Button.Pressed) -> None:
        self.action_switch_page("logs")

    @on(Button.Pressed, "#diag-trace")
    def diag_trace(self, _event: Button.Pressed) -> None:
        self._set_diag_view("trace")

    @on(Button.Pressed, "#diag-budget")
    def diag_budget(self, _event: Button.Pressed) -> None:
        self._set_diag_view("budget")

    @on(Button.Pressed, "#diag-context")
    def diag_context(self, _event: Button.Pressed) -> None:
        self._set_diag_view("context")

    @on(Button.Pressed, "#diag-logs")
    def diag_logs(self, _event: Button.Pressed) -> None:
        self._set_diag_view("logs")

    @on(Input.Changed, "#log-query")
    def log_query_changed(self, event: Input.Changed) -> None:
        self._log_query = _plain(event.value, 500)
        if self._diag_view == "logs":
            self._render_diagnostics()

    @on(TraceCard.Selected)
    def trace_selected(self, message: TraceCard.Selected) -> None:
        self._select_trace_event(message.event)

    def on_key(self, event: Any) -> None:
        focused = self.focused
        if not isinstance(focused, TraceCard):
            return
        if event.key in {"up", "down"}:
            event.stop()
            self._move_trace_selection(-1 if event.key == "up" else 1)
        elif event.key == "enter":
            event.stop()
            self._select_trace_event(focused.event)

    def _select_trace_event(self, selected: dict[str, Any]) -> None:
        self._selected_seq = selected.get("seq")
        self._update_trace_selection()
        detail = json.dumps(selected, ensure_ascii=False, indent=2, default=str)
        self.query_one("#detail-panel", Static).update(Text(_plain(detail, 6000)))

    def _update_trace_selection(self) -> None:
        if not self.is_mounted:
            return
        for card in self.query_one("#trace-list", VerticalScroll).query(TraceCard):
            card.set_class(card.event.get("seq") == self._selected_seq, "selected")

    def _move_trace_selection(self, offset: int) -> None:
        events = self._visible_events()[-300:]
        if not events:
            return
        index = next((i for i, event in enumerate(events)
                      if event.get("seq") == self._selected_seq), None)
        target_index = (0 if offset > 0 else len(events) - 1) if index is None else min(
            max(index + offset, 0), len(events) - 1)
        target = events[target_index]
        for card in self.query_one("#trace-list", VerticalScroll).query(TraceCard):
            if card.event.get("seq") == target.get("seq"):
                card.focus()
                break
        self._select_trace_event(target)

    def action_switch_page(self, page: str) -> None:
        self._page = page if page in {"chat", "trace", "budget", "context", "logs"} else "chat"
        self._diag_view = "trace" if self._page == "trace" else self._page
        self._trace_render_key = None
        self._apply_responsive(self.size.width)
        for view in ("chat", "trace", "budget", "context", "logs"):
            self.query_one(f"#page-{view}", Button).variant = (
                "primary" if view == self._page else "default")
        self._render_diagnostics()

    def _set_diag_view(self, view: str) -> None:
        self.action_switch_page(view)

    def action_send(self) -> None:
        area = self.query_one("#prompt", TextArea)
        text = area.text.strip()
        if not text:
            return
        if text.startswith("/"):
            area.text = ""
            self._handle_command(text)
            return
        if self.read_only:
            self._set_notice("当前为只读复盘，不能发送消息。")
            return
        if self._operation_busy() or (self.session and self.session.busy):
            self._set_notice("当前运行仍在处理中，请等待或使用 /stop。")
            return
        self._drain_session_messages()
        self._streaming = False
        area.text = ""
        self.messages.append(("你", _plain(text, 8000), "user"))
        self._render_chat()
        self._sending = True
        self.run_worker(partial(self._send_job, text), thread=True,
                        group="send", exclusive=True)

    def _operation_busy(self) -> bool:
        return (self._sending or self._session_action_busy or self._scenario_busy or
                self._approval_key is not None or self._approval_busy)

    def _send_job(self, text: str) -> None:
        try:
            session = self.session
            if session is None:
                session = TerminalSession(
                    SESSION_ROOT, workspace=self.workspace, model=self.model,
                    base_url=self.base_url, context_window=self.context_window,
                    compact_budget=self.compact_budget)
                session.debug = self.debug_enabled
            path = Path(session.db_path)
            if (self.reader is None or self._reader_path != path or
                    self.reader.session_id != session.session_id):
                history = session.history()
                reader = TraceReader(path, session.session_id)
                self.call_from_thread(self._attach_reader, reader, history, "",
                                      False, path, text)
            if session is not self.session:
                self.call_from_thread(self._set_session, session)
            accepted = session.send(text)
            self.call_from_thread(self._send_done, bool(accepted), "")
        except Exception as exc:
            self.call_from_thread(self._send_done, False,
                                  f"发送失败：{type(exc).__name__}: {_plain(exc, 500)}")

    def _set_session(self, session: TerminalSession) -> None:
        self.session = session
        self.read_only = False
        self.debug_enabled = bool(session.debug)
        self._render_debug()
        self._update_status()

    def _send_done(self, accepted: bool, error: str) -> None:
        self._sending = False
        if error:
            self._set_notice(error)
        elif not accepted:
            self._set_notice("会话没有接受这条消息；请检查当前状态。")
        else:
            self._set_notice("消息已提交。")
        self._update_status()

    def action_interrupt(self) -> None:
        if self._scenario_cancel is not None:
            self._scenario_cancel.set()
            self._set_notice("已请求中止离线场景。")
        if self.session is not None:
            session = self.session
            self.run_worker(partial(self._stop_job, session), thread=True,
                            group="stop", exclusive=True)
            self._set_notice("已请求中止当前运行。")
        elif self._scenario_cancel is None:
            self._set_notice("当前没有可中止的运行。")

    def _stop_job(self, session: TerminalSession) -> None:
        try:
            session.stop()
            note = "运行已停止。"
        except Exception as exc:
            note = f"停止失败：{type(exc).__name__}: {_plain(exc, 300)}"
        self.call_from_thread(self._set_notice, note)

    def _handle_command(self, line: str) -> None:
        parts = line.strip().split(maxsplit=1)
        command = parts[0].casefold()
        argument = parts[1].strip() if len(parts) > 1 else ""
        if command == "/help":
            self._set_diag_view("trace")
            self._set_notice("/new /sessions /model [名称] /context /budget /trace [run_id] /logs [过滤] /debug [on|off|clear] /scenario /stop /export [路径] /help")
        elif command == "/new":
            self._new_session()
        elif command == "/sessions":
            self._show_sessions(argument)
        elif command == "/model":
            self._select_model(argument)
        elif command in {"/context", "/budget", "/trace", "/logs"}:
            if command == "/context":
                self.action_switch_page("context")
            elif command == "/budget":
                self.action_switch_page("budget")
            elif command == "/trace":
                self._trace_filter = argument
                self.action_switch_page("trace")
            else:
                self._log_query = argument
                self.query_one("#log-query", Input).value = argument
                self.action_switch_page("logs")
        elif command == "/debug":
            self._debug_command(argument)
        elif command == "/scenario":
            if argument:
                self._start_scenario(argument)
            else:
                self._show_scenarios()
        elif command == "/stop":
            self.action_interrupt()
        elif command == "/export":
            self._export(argument)
        else:
            self._set_notice(f"未知命令：{_plain(command, 80)}；输入 /help 查看命令。")

    def _new_session(self) -> None:
        if self.read_only:
            self._set_notice("只读复盘不能创建会话。")
            return
        if self._operation_busy() or (self.session and self.session.busy):
            self._set_notice("当前操作仍在处理中，完成后再切换会话。")
            return
        self._session_action_busy = True
        self.run_worker(self._new_session_job, thread=True, group="session-change", exclusive=True)

    def _new_session_job(self) -> None:
        try:
            session = TerminalSession(
                SESSION_ROOT, workspace=self.workspace, model=self.model,
                base_url=self.base_url, context_window=self.context_window,
                compact_budget=self.compact_budget)
            session.debug = self.debug_enabled
            reader = TraceReader(session.db_path, session.session_id)
            old = self.session
            if old is not None:
                old.close()
            self.call_from_thread(self._session_loaded, session, reader, [], "新会话已创建。")
        except Exception as exc:
            self.call_from_thread(self._session_load_failed,
                                  f"创建会话失败：{type(exc).__name__}: {_plain(exc, 400)}")

    def _show_sessions(self, requested: str = "") -> None:
        if self.read_only:
            self._set_notice("只读复盘中不切换会话。")
            return
        if requested:
            self._open_session(requested)
            return
        self._set_notice("正在读取会话列表…")
        self.run_worker(self._sessions_job, thread=True, group="sessions", exclusive=True)

    def _sessions_job(self) -> None:
        try:
            ids = list_sessions(SESSION_ROOT)
            self.call_from_thread(self._show_sessions_result, ids)
        except Exception as exc:
            self.call_from_thread(self._set_notice,
                                  f"读取会话列表失败：{type(exc).__name__}: {_plain(exc, 300)}")

    def _show_sessions_result(self, ids: list[str]) -> None:
        choices = [(f"{sid}{' · 当前' if self.session and self.session.session_id == sid else ''}", sid)
                   for sid in ids]
        if not choices:
            self._set_notice("还没有已保存会话；发送第一条消息或使用 /new 创建。")
            return
        self.push_screen(ChoiceScreen("会话列表", choices, prompt="选择要打开的会话"),
                         self._session_choice)

    def _session_choice(self, session_id: str | None) -> None:
        if session_id:
            self._open_session(session_id)

    def _open_session(self, session_id: str) -> None:
        if self._operation_busy() or (self.session and self.session.busy):
            self._set_notice("当前操作仍在处理中，完成后再切换会话。")
            return
        self._session_action_busy = True
        self.run_worker(partial(self._open_session_job, session_id), thread=True,
                        group="session-change", exclusive=True)

    def _open_session_job(self, session_id: str) -> None:
        try:
            session = TerminalSession(
                SESSION_ROOT, workspace=self.workspace, model=self.model,
                base_url=self.base_url, context_window=self.context_window,
                compact_budget=self.compact_budget, session_id=session_id)
            history = session.history()
            reader = TraceReader(session.db_path, session.session_id)
            old = self.session
            if old is not None and old is not session:
                old.close()
            self.call_from_thread(self._session_loaded, session, reader, history,
                                  f"已切换至会话 {session_id}。")
        except Exception as exc:
            self.call_from_thread(self._session_load_failed,
                                  f"打开会话失败：{type(exc).__name__}: {_plain(exc, 400)}")

    def _session_loaded(self, session: TerminalSession, reader: TraceReader,
                        history: list[dict[str, Any]], notice: str) -> None:
        self._session_action_busy = False
        self.session = session
        self.read_only = False
        self.debug_enabled = bool(session.debug)
        self._attach_reader(reader, history, notice, False, session.db_path)
        self._update_status()

    def _session_load_failed(self, message: str) -> None:
        self._session_action_busy = False
        self._set_notice(message)

    def _select_model(self, name: str) -> None:
        if not name:
            current = self.session.model if self.session else (self.model or "未选择")
            self._set_notice(f"当前模型：{_plain(current, 100)}；使用 /model 名称切换。")
            return
        if self.read_only:
            self._set_notice("只读复盘不支持切换模型。")
            return
        if self._operation_busy() or (self.session and self.session.busy):
            self._set_notice("运行处理中，暂不能切换模型。")
            return
        if self.session is None:
            self.model = name
            self._set_notice(f"新会话默认模型已设为 {_plain(name, 100)}。")
            self._update_status()
            return
        self._session_action_busy = True
        self.run_worker(partial(self._select_model_job, self.session, name), thread=True,
                        group="model", exclusive=True)

    def _select_model_job(self, session: TerminalSession, name: str) -> None:
        try:
            session.select_model(name)
            self.call_from_thread(self._model_selected, name, "")
        except Exception as exc:
            self.call_from_thread(self._model_selected, name,
                                  f"模型切换失败：{type(exc).__name__}: {_plain(exc, 300)}")

    def _model_selected(self, name: str, error: str) -> None:
        self._session_action_busy = False
        if not error:
            self.model = name
        self._set_notice(error or f"当前会话模型已切换为 {_plain(name, 100)}。")
        self._update_status()

    def _debug_command(self, argument: str) -> None:
        mode = argument.casefold()
        if mode == "clear":
            self.debug_messages.clear()
            self._render_debug()
            self._set_notice("已清除内存中的调试预览。")
        else:
            enabled = mode == "on" if mode in {"on", "off"} else not self.debug_enabled
            self.debug_enabled = enabled
            if self.session is not None:
                self.session.debug = enabled
            if not enabled:
                self.debug_messages.clear()
            self._render_debug()
            self._set_notice("已开启脱敏调试预览（仅内存）。" if enabled
                             else "已关闭并清除调试预览。")

    def _show_scenarios(self) -> None:
        if self.read_only:
            self._set_notice("只读复盘不能运行离线场景。")
            return
        if self._operation_busy() or (self.session and self.session.busy):
            self._set_notice("当前操作仍在处理中，完成后再运行场景。")
            return
        choices = [(f"{name} · {description}", name) for name, description in SCENARIOS.items()]
        if not choices:
            self._set_notice("当前没有可运行的离线场景。")
            return
        self.push_screen(ChoiceScreen("离线验收场景", choices, prompt="选择一个场景运行"),
                         self._scenario_choice)

    def _scenario_choice(self, name: str | None) -> None:
        if name:
            self._start_scenario(name)

    def _start_scenario(self, name: str) -> None:
        if self.read_only:
            self._set_notice("只读复盘不能运行离线场景。")
            return
        if name not in SCENARIOS:
            self._set_notice(f"未知场景：{_plain(name, 100)}。输入 /scenario 选择可用场景。")
            return
        if self._operation_busy() or (self.session and self.session.busy):
            self._set_notice("当前操作仍在处理中，完成后再运行场景。")
            return
        self._scenario_busy = True
        self._scenario_cancel = threading.Event()
        self._set_notice(f"离线场景运行中：{_plain(name, 100)}")
        self.run_worker(partial(self._scenario_job, name, self._scenario_cancel),
                        thread=True, group="scenario", exclusive=True)

    def _scenario_job(self, name: str, cancel: threading.Event) -> None:
        try:
            result = run_scenario(name, SESSION_ROOT, cancel=cancel)
            self.call_from_thread(self._scenario_done, result, "")
        except Exception as exc:
            self.call_from_thread(self._scenario_done, {},
                                  f"场景失败：{type(exc).__name__}: {_plain(exc, 500)}")

    def _scenario_done(self, result: dict[str, Any], error: str) -> None:
        self._scenario_busy = False
        self._scenario_cancel = None
        if error:
            self._set_notice(error)
            return
        self.scenario_result = dict(result)
        ledger_path = Path(result["db_path"]) if result.get("db_path") else None
        if ledger_path is not None:
            try:
                reader = TraceReader(ledger_path, str(result.get("session_id", "")))
                self._attach_reader(reader, [], "", False, ledger_path)
            except Exception as exc:
                self._set_notice(f"场景完成，但账本无法打开：{type(exc).__name__}: {_plain(exc, 300)}")
        checks = result.get("checks", {})
        lines = [f"场景：{_plain(result.get('name', ''), 100)}",
                 f"结果：{'通过' if result.get('passed') else '未通过'}"]
        lines.extend(f"{'✓' if ok else '✗'} {clean_text(str(key), limit=200)}：{'通过' if ok else '失败'}"
                     for key, ok in checks.items())
        lines.append(_plain(result.get("detail", ""), 3000))
        if ledger_path is not None:
            lines.append(f"账本：{_plain(ledger_path, 400)}")
        lines.append(f"会话：{_plain(result.get('session_id', ''), 120)}")
        self.messages.append(("离线场景", "\n".join(lines), "system"))
        self._render_chat()
        self._set_notice("离线场景完成，账本已接入时间线。" if ledger_path is not None
                         else "离线场景完成，但没有返回可复盘账本。")

    def _export(self, requested: str) -> None:
        if self.reader is None:
            self._set_notice("当前没有可导出的运行账本。")
            return
        if requested:
            path = Path(requested).expanduser()
        else:
            export_dir = SESSION_ROOT / "exports"
            name = (self.reader.session_id or "inspection")
            path = export_dir / f"{name}-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.jsonl"
        self.run_worker(partial(self._export_job, self.reader, path), thread=True,
                        group="export", exclusive=True)

    def _export_job(self, reader: TraceReader, path: Path) -> None:
        try:
            if reader.error:
                raise RuntimeError(f"账本当前不可读：{reader.error}")
            path.parent.mkdir(parents=True, exist_ok=True)
            with self._trace_lock:
                count = reader.export(path)
            if reader.error:
                raise RuntimeError(f"账本导出期间发生读取错误：{reader.error}")
            message = f"已导出 {count} 条脱敏事件：{_plain(path, 500)}"
        except Exception as exc:
            message = f"导出失败：{type(exc).__name__}: {_plain(exc, 400)}"
        self.call_from_thread(self._set_notice, message)

    async def on_unmount(self) -> None:
        if self._scenario_cancel is not None:
            self._scenario_cancel.set()
        session = self.session
        if session is None:
            return
        try:
            await asyncio.to_thread(session.stop)
        except Exception:
            pass
        try:
            await asyncio.to_thread(session.close)
        except Exception:
            pass


def run_tui(*, workspace: Path | None = None, model: str | None = None,
             base_url: str | None = None, context_window: int = 32000,
             compact_budget: int = 16000, scenario: str | None = None,
             inspect_path: Path | None = None) -> int:
    app = OiTuiApp(workspace=workspace, model=model, base_url=base_url,
                   context_window=context_window, compact_budget=compact_budget,
                   scenario=scenario, inspect_path=inspect_path)
    app.run()
    return 0
