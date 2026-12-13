"""Reusable modal and event widgets for the terminal interface."""
from __future__ import annotations

import json
import math
from datetime import datetime
from typing import Any

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Select, Static

from tools.tui.diagnostics import clean_text, filter_events, panel_text


def plain_text(value: Any, limit: int = 2000) -> str:
    return clean_text(str(value), limit=limit)


def _finite_nonnegative(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def run_duration_seconds(events: list[dict[str, Any]], *, now: float | None = None,
                         not_before: float | None = None,
                         allow_running: bool = False) -> float | None:
    """Return the newest run duration from ledger summaries or lifecycle times."""
    lifecycle = {"run_started", "run_finished", "run_summary"}
    latest = next((event for event in reversed(events)
                   if str(event.get("kind", "")).casefold() in lifecycle), None)
    if latest is None:
        return None
    run_id = str(latest.get("run_id") or "")
    if run_id:
        run_events = [event for event in events
                      if str(event.get("run_id") or "") == run_id]
    else:
        latest_index = next(index for index in range(len(events) - 1, -1, -1)
                            if events[index] is latest)
        start_index = next((index for index in range(latest_index, -1, -1)
                            if str(events[index].get("kind", "")).casefold()
                            == "run_started"), 0)
        run_events = events[start_index:]

    start_event = next((event for event in reversed(run_events)
                        if str(event.get("kind", "")).casefold() == "run_started"), None)
    start_time = _finite_nonnegative(start_event.get("time")) if start_event else None
    cutoff = _finite_nonnegative(not_before)
    if cutoff is not None and (start_time is None or start_time < cutoff):
        return None

    summary = next((event for event in reversed(run_events)
                    if str(event.get("kind", "")).casefold() == "run_summary"), None)
    if summary is not None:
        data = summary.get("data")
        duration = _finite_nonnegative(
            data.get("duration_seconds") if isinstance(data, dict) else None)
        if duration is None:
            duration = _finite_nonnegative(summary.get("duration_seconds"))
        if duration is not None:
            return duration

    finish_event = next((event for event in reversed(run_events)
                         if str(event.get("kind", "")).casefold() == "run_finished"), None)
    finish_time = _finite_nonnegative(finish_event.get("time")) if finish_event else None
    if start_time is not None and finish_time is not None:
        return _finite_nonnegative(finish_time - start_time)
    if (allow_running and start_time is not None and finish_event is None and
            str(latest.get("kind", "")).casefold() == "run_started"):
        current_time = _finite_nonnegative(now)
        if current_time is not None:
            return _finite_nonnegative(current_time - start_time)
    return None


def _duration_label(seconds: Any) -> str:
    value = _finite_nonnegative(seconds)
    if value is None:
        return "--"
    total = int(value)
    if total >= 3600:
        hours, remainder = divmod(total, 3600)
        minutes, seconds = divmod(remainder, 60)
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    if total >= 60:
        minutes, seconds = divmod(total, 60)
        return f"{minutes}:{seconds:02d}"
    return f"{total}s"


class StatusBar(Static):
    """Compact status view shared by live, offline, and read-only sessions."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._last_status_text = ""
        super().__init__(*args, **kwargs)

    @staticmethod
    def _current_run_events(events: list[dict[str, Any]],
                            started_at: Any) -> list[dict[str, Any]]:
        start_index = next((index for index in range(len(events) - 1, -1, -1)
                            if str(events[index].get("kind", "")).casefold()
                            == "run_started"), None)
        if start_index is None:
            return []
        start_event = events[start_index]
        cutoff = _finite_nonnegative(started_at)
        start_time = _finite_nonnegative(start_event.get("time"))
        if cutoff is not None and (start_time is None or start_time < cutoff):
            return []
        run_id = str(start_event.get("run_id") or "")
        if run_id:
            return [event for event in events
                    if str(event.get("run_id") or "") == run_id]
        return events[start_index:]

    def update_from_state(self, *, state: str, model: str, session_id: str,
                          events: list[dict[str, Any]], active_elapsed: Any,
                          busy: bool, started_at: Any, recent_elapsed: Any,
                          allow_ledger_running: bool, now: float, width: int) -> None:
        if _finite_nonnegative(active_elapsed) is not None:
            elapsed = active_elapsed
        elif busy:
            elapsed = None
        else:
            elapsed = run_duration_seconds(
                events, now=now, not_before=started_at,
                allow_running=allow_ledger_running)
            if elapsed is None:
                elapsed = recent_elapsed
        run_events = self._current_run_events(events, started_at)
        turns = 0
        for event in run_events:
            try:
                turns = max(turns, int(event.get("turn") or 0))
            except (TypeError, ValueError, OverflowError):
                continue
        duration = _duration_label(elapsed)
        if width < 100:
            status = f"{state} · {model} · {session_id} · {turns}轮 · 耗时 {duration}"
        else:
            now = datetime.now().astimezone().strftime("%H:%M:%S %Z")
            status = (f"{state} · {now} · 模型 {model} · 第 {turns} 轮 · "
                      f"耗时 {duration} · 会话 {session_id}")
        if status != self._last_status_text:
            self.update(Text(status))
            self._last_status_text = status

    def update_for_session(self, *, session: Any, fallback_model: str | None,
                           read_only: bool, events: list[dict[str, Any]],
                           width: int, now: float,
                           ledger_session_id: str | None = None) -> None:
        if read_only:
            state = "只读复盘"
        elif session is None:
            state = "账本" if ledger_session_id else "待命 · 首条消息时创建会话"
        else:
            state = "运行中" if session.busy else plain_text(session.status, 80)
        model = plain_text(session.model if session is not None else
                           (fallback_model or "未选择"), 100)
        session_id = plain_text(
            session.session_id if session is not None else
            (ledger_session_id or "新会话"), 60)
        self.update_from_state(
            state=state, model=model, session_id=session_id, events=events,
            active_elapsed=(session.run_elapsed_seconds if session is not None else None),
            busy=bool(session and session.busy),
            started_at=(session.last_run_started_at if session is not None else None),
            recent_elapsed=(session.last_run_duration_seconds
                            if session is not None else None),
            allow_ledger_running=(session is None and
                                  (read_only or ledger_session_id is not None)),
            now=now, width=width)


class PageTabs(Horizontal):
    """The five top-level page buttons and their selected state."""

    class PageSelected(Message):
        def __init__(self, page: str) -> None:
            self.page = page
            super().__init__()

    _PAGES = (("chat", "F1 对话"), ("trace", "F2 时间线"),
              ("budget", "F3 预算"), ("context", "F4 上下文"),
              ("logs", "F5 日志"))

    def compose(self) -> ComposeResult:
        for page, label in self._PAGES:
            yield Button(label, id=f"page-{page}", classes="page-tab",
                         variant="primary" if page == "chat" else "default")

    @on(Button.Pressed, ".page-tab")
    def page_button_pressed(self, event: Button.Pressed) -> None:
        page = str(event.button.id or "").removeprefix("page-")
        if page in {name for name, _label in self._PAGES}:
            self.post_message(self.PageSelected(page))

    def select(self, page: str) -> None:
        for name, _label in self._PAGES:
            self.query_one(f"#page-{name}", Button).variant = (
                "primary" if name == page else "default")


class MainLayout(Horizontal):
    """Own the two-pane layout and its narrow-screen visibility rules."""

    def compose(self) -> ComposeResult:
        yield TranscriptPanel(id="chat-pane")
        yield DiagnosticsPanel(id="diagnostics-pane")

    def apply_responsive(self, width: int, height: int, page: str) -> None:
        self.app.set_class(width < 100, "narrow")
        self.app.set_class(height < 30, "compact")
        self.query_one("#chat-pane").display = width >= 100 or page == "chat"
        self.query_one("#diagnostics-pane").display = width >= 100 or page != "chat"


class ChoiceScreen(ModalScreen[str | None]):
    """A small accessible selector for sessions and scenarios."""

    DEFAULT_CSS = """
    ChoiceScreen { align: center middle; background: $background 70%; }
    #choice-dialog { width: 80%; max-width: 90; height: auto; max-height: 85%;
        padding: 1 2; border: round $primary; background: $panel; }
    #choice-select { height: 3; margin: 1 0; }
    #choice-actions { height: 3; align: right middle; }
    #choice-actions Button { margin-left: 1; }
    """

    def __init__(self, title: str, choices: list[tuple[str, str]], *,
                 prompt: str = "请选择") -> None:
        super().__init__()
        self.title = plain_text(title, 120)
        self.prompt = plain_text(prompt, 200)
        self.choices = [(Text(plain_text(label, 500)), value) for label, value in choices]

    def compose(self) -> ComposeResult:
        with Vertical(id="choice-dialog"):
            yield Static(self.title, markup=False)
            yield Static(self.prompt, markup=False)
            yield Select(self.choices, allow_blank=True, prompt="选择一项", id="choice-select")
            with Horizontal(id="choice-actions"):
                yield Button("取消", id="choice-cancel")
                yield Button("继续", variant="primary", id="choice-confirm")

    @on(Button.Pressed, "#choice-cancel")
    def cancel(self, _event: Button.Pressed) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#choice-confirm")
    def confirm(self, _event: Button.Pressed) -> None:
        value = self.query_one("#choice-select", Select).value
        self.dismiss(None if value is Select.BLANK else str(value))


class ApprovalScreen(ModalScreen[tuple[str, str, bool] | None]):
    """Show an actual pending call and collect a single explicit decision."""

    DEFAULT_CSS = """
    ApprovalScreen { align: center middle; background: $background 70%; }
    #approval-dialog { width: 88%; max-width: 110; height: auto; max-height: 90%;
        padding: 1 2; border: round $warning; background: $panel; }
    #approval-args { height: auto; min-height: 3; max-height: 18; overflow-y: auto;
        padding: 1; border: round $surface; }
    #approval-actions { height: 3; align: right middle; margin-top: 1; }
    #approval-actions Button { margin-left: 1; }
    """

    def __init__(self, request: dict[str, Any]) -> None:
        super().__init__()
        self.request = request

    def compose(self) -> ComposeResult:
        name = plain_text(self.request.get("name", "未知工具"), 200)
        run_id = plain_text(self.request.get("run_id", ""), 120)
        call_id = plain_text(self.request.get("call_id", ""), 120)
        args = plain_text(self.request.get("arguments", ""), 8000)
        blocked = plain_text(self.request.get("blocked") or "", 1000).strip()
        risk = ("Shell 命令将在宿主环境执行，可能读写文件、启动进程或访问网络。"
                if "shell" in name.casefold() or "bash" in name.casefold()
                else "批准后将按所示参数执行这一次工具调用；请核对目标与副作用。")
        with Vertical(id="approval-dialog"):
            yield Static("需要明确审批：单次工具调用", markup=False)
            yield Static(Text(f"工具：{name}\n运行：{run_id}\n调用：{call_id}"), markup=False)
            yield Static(plain_text(risk, 500), markup=False)
            if blocked:
                yield Static("安全阻止：" + blocked, markup=False)
            yield Static("实际参数：", markup=False)
            yield Static(Text(args or "（无参数）"), id="approval-args", markup=False)
            with Horizontal(id="approval-actions"):
                yield Button("拒绝本次", id="approval-deny")
                yield Button("批准本次", variant="primary", id="approval-allow",
                             disabled=bool(blocked))

    @on(Button.Pressed, "#approval-deny")
    def deny(self, _event: Button.Pressed) -> None:
        self.dismiss((str(self.request.get("run_id", "")),
                      str(self.request.get("call_id", "")), False))

    @on(Button.Pressed, "#approval-allow")
    def allow(self, _event: Button.Pressed) -> None:
        if self.request.get("blocked"):
            return
        self.dismiss((str(self.request.get("run_id", "")),
                      str(self.request.get("call_id", "")), True))


class TraceCard(Static):
    """Selectable event card; all labels are plain text, never Rich markup."""

    can_focus = True

    class Selected(Message):
        def __init__(self, event: dict[str, Any]) -> None:
            self.event = event
            super().__init__()

    def __init__(self, event: dict[str, Any], *, selected: bool = False) -> None:
        seq = event.get("seq", "?")
        run_id = plain_text(event.get("run_id", ""), 32)
        turn = event.get("turn")
        turn_label = f"第{turn}轮" if turn is not None else "未标轮次"
        level = plain_text(event.get("level", "INFO"), 20).upper()
        kind = plain_text(event.get("kind", "event"), 40)
        summary = plain_text(event.get("summary", ""), 240)
        stamp = event.get("time")
        try:
            time_label = datetime.fromtimestamp(float(stamp)).astimezone().strftime("%H:%M:%S")
        except (TypeError, ValueError, OSError, OverflowError):
            time_label = "--:--:--"
        mark = "▶ " if selected else "  "
        label = f"{mark}{time_label}  {level}  {kind}  {turn_label}\n  {run_id}  #{seq}\n  {summary}"
        super().__init__(Text(label), classes="trace-card selected" if selected else "trace-card")
        self.event = event

    def on_click(self, _event: Any) -> None:
        self.post_message(self.Selected(self.event))


class TranscriptPanel(Vertical):
    """Render the chat transcript and its recent tool activity."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._rendered_generation = -1
        self._rendered_message_count = 0
        self._rendered_last_message: tuple[str, str, str] | None = None
        super().__init__(*args, **kwargs)

    def compose(self) -> ComposeResult:
        yield Static("对话", classes="section-title", markup=False)
        yield VerticalScroll(id="chat-scroll")
        yield Static("工具调用", id="tool-title", classes="section-title", markup=False)
        yield VerticalScroll(id="tool-scroll")

    def render_chat(self, messages: list[tuple[str, str, str]], generation: int) -> None:
        if not self.is_mounted:
            return
        container = self.query_one("#chat-scroll", VerticalScroll)
        if self._rendered_generation != generation:
            container.remove_children()
            self._rendered_generation = generation
            self._rendered_message_count = 0
            self._rendered_last_message = None
        if self._rendered_message_count > len(messages):
            container.remove_children()
            self._rendered_message_count = 0
        for title, body, style in messages[self._rendered_message_count:]:
            label = Text(f"{title}\n{body}")
            classes = "chat-message" + (f" chat-{style}" if style else "")
            container.mount(Static(label, markup=False, classes=classes))
            self._rendered_message_count += 1
        if messages and self._rendered_last_message != messages[-1]:
            try:
                title, body, _style = messages[-1]
                container.children[-1].update(Text(f"{title}\n{body}"))
            except IndexError:
                pass
            self._rendered_last_message = messages[-1]
        container.scroll_end(animate=False)

    def render_tools(self, events: list[dict[str, Any]]) -> None:
        if not self.is_mounted:
            return
        container = self.query_one("#tool-scroll", VerticalScroll)
        visible = bool(events)
        container.display = visible
        self.query_one("#tool-title", Static).display = visible
        container.remove_children()
        for event in events[-30:]:
            summary = plain_text(event.get("summary", ""), 300)
            data = plain_text(json.dumps(event.get("data", {}), ensure_ascii=False,
                                         default=str), 1200)
            label = f"{event.get('kind', 'tool')} · {summary}\n{data}"
            container.mount(Static(Text(label), markup=False, classes="tool-card"))


class DiagnosticsPanel(Vertical):
    """Own event filtering, selection, and rendering for the diagnostics pane."""

    _TRACE_WINDOW_SIZE = 300
    _REAL_RUN_EVENTS = {"run_started", "run_finished", "run_summary"}

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.events: list[dict[str, Any]] = []
        self.panel_events: list[dict[str, Any]] = []
        self.view = "trace"
        self.trace_filter = ""
        self.log_query = ""
        self.selected_seq: Any = None
        self.reader_error = ""
        self.debug_messages: list[str] = []
        self.debug_enabled = False
        self._trace_render_key: tuple[Any, ...] | None = None
        super().__init__(*args, **kwargs)

    def compose(self) -> ComposeResult:
        yield Static("运行诊断", classes="section-title", markup=False)
        yield Input(placeholder="日志过滤：level:WARN kind:model turn:2 run:前缀 关键词",
                    id="log-query")
        yield Static("等待会话或选择 --inspect 数据库。", id="diag-summary", markup=False)
        yield VerticalScroll(id="trace-list")
        yield Static("选择一条事件查看详情。", id="detail-panel", markup=False)
        yield Static("调试预览已关闭。", id="debug-panel", markup=False)

    def set_data(self, events: list[dict[str, Any]], *, view: str,
                 trace_filter: str, reader_error: str,
                 debug_messages: list[str], debug_enabled: bool) -> None:
        self.events = events
        self.view = view
        self.trace_filter = trace_filter
        self.panel_events = self._select_run_events(events, trace_filter)
        self.reader_error = reader_error
        self.debug_messages = debug_messages
        self.debug_enabled = debug_enabled
        if self.selected_seq is not None and not any(
                event.get("seq") == self.selected_seq for event in events):
            self.selected_seq = None
        self.render_panel()

    def set_view(self, view: str) -> None:
        self.view = view
        self.render_panel()

    def set_log_query(self, query: str) -> None:
        self.log_query = plain_text(query, 500)
        if self.is_mounted:
            self.query_one("#log-query", Input).value = self.log_query
        if self.view == "logs":
            self.render_panel()

    def set_debug(self, messages: list[str], enabled: bool) -> None:
        self.debug_messages = messages
        self.debug_enabled = enabled
        self._render_debug()

    @on(Button.Pressed, "#diag-trace")
    def show_trace(self, _event: Button.Pressed) -> None:
        self.set_view("trace")

    @on(Button.Pressed, "#diag-budget")
    def show_budget(self, _event: Button.Pressed) -> None:
        self.set_view("budget")

    @on(Button.Pressed, "#diag-context")
    def show_context(self, _event: Button.Pressed) -> None:
        self.set_view("context")

    @on(Button.Pressed, "#diag-logs")
    def show_logs(self, _event: Button.Pressed) -> None:
        self.set_view("logs")

    @on(Input.Changed, "#log-query")
    def log_query_changed(self, event: Input.Changed) -> None:
        self.log_query = plain_text(event.value, 500)
        if self.view == "logs":
            self.render_panel()

    @on(TraceCard.Selected)
    def trace_selected(self, message: TraceCard.Selected) -> None:
        self._select_trace_event(message.event)

    def on_key(self, event: Any) -> None:
        focused = self.app.focused
        if not isinstance(focused, TraceCard):
            return
        if event.key in {"home", "end"}:
            event.stop()
            events = self._visible_events()
            if events:
                self._select_trace_index(0 if event.key == "home" else len(events) - 1)
        elif event.key in {"up", "down"}:
            event.stop()
            self._move_trace_selection(-1 if event.key == "up" else 1)
        elif event.key == "enter":
            event.stop()
            self._select_trace_event(focused.event)

    def _visible_events(self) -> list[dict[str, Any]]:
        query = " ".join(part for part in (
            f"run:{self.trace_filter}" if self.trace_filter else "",
            self.log_query if self.view == "logs" else "",
        ) if part)
        return filter_events(self.events, query)

    @classmethod
    def _select_run_events(cls, events: list[dict[str, Any]],
                           run_filter: str) -> list[dict[str, Any]]:
        run_ids = list(dict.fromkeys(
            str(event.get("run_id") or "") for event in events
            if str(event.get("run_id") or "")))
        if run_filter:
            selected_run = next((run_id for run_id in run_ids
                                 if run_id == run_filter), None)
            if selected_run is None:
                selected_run = next((run_id for run_id in reversed(run_ids)
                                     if run_id.startswith(run_filter)), None)
        else:
            selected_run = next((str(event.get("run_id") or "")
                                 for event in reversed(events)
                                 if str(event.get("kind", "")).casefold()
                                 in cls._REAL_RUN_EVENTS
                                 and event.get("run_id")), None)
        if not selected_run:
            return []
        return [event for event in events
                if str(event.get("run_id") or "") == selected_run]

    def _trace_window(self, events: list[dict[str, Any]]) -> tuple[int, list[dict[str, Any]]]:
        total = len(events)
        if total <= self._TRACE_WINDOW_SIZE:
            return 0, events
        tail_start = total - self._TRACE_WINDOW_SIZE
        selected_index = next((index for index, event in enumerate(events)
                               if event.get("seq") == self.selected_seq), None)
        if selected_index is None or selected_index >= tail_start:
            start = tail_start
        else:
            start = max(0, min(selected_index - self._TRACE_WINDOW_SIZE // 2,
                               tail_start))
        return start, events[start:start + self._TRACE_WINDOW_SIZE]

    @staticmethod
    def _window_label(start: int, visible: list[dict[str, Any]], total: int) -> str:
        if not total:
            return "无匹配事件"
        return f"显示 {start + 1}-{start + len(visible)}/{total} · Home/End"

    def render_panel(self) -> None:
        if not self.is_mounted:
            return
        events = self._visible_events()
        window_start, visible_events = self._trace_window(events)
        window_label = self._window_label(window_start, visible_events, len(events))
        summary_widget = self.query_one("#diag-summary", Static)
        log_query = self.query_one("#log-query", Input)
        log_query.display = self.view == "logs"
        show_trace = self.view in {"trace", "logs"}
        trace_list = self.query_one("#trace-list", VerticalScroll)
        detail_panel = self.query_one("#detail-panel", Static)
        trace_list.display = show_trace
        detail_panel.display = show_trace
        if self.view == "budget":
            summary = panel_text(self.panel_events, "budget")
        elif self.view == "context":
            summary = panel_text(self.panel_events, "context")
        elif self.view == "logs":
            summary = (f"日志过滤：{self.log_query or '（无）'}\n"
                       f"匹配事件：{len(events)} 条 · {window_label}")
        else:
            summary = (f"运行时间线 · {len(events)} 条事件 · {window_label}"
                       "（方向键浏览，Enter 查看详情）")
            if self.reader_error:
                summary += f"\n账本状态：{self.reader_error}"
        summary_widget.update(Text(plain_text(summary, 4000)))

        render_key = (self.view, self.trace_filter, self.log_query,
                      tuple(event.get("seq") for event in visible_events))
        if render_key != self._trace_render_key:
            trace_list.remove_children()
            for event in visible_events:
                trace_list.mount(TraceCard(
                    event, selected=event.get("seq") == self.selected_seq))
            self._trace_render_key = render_key
        else:
            self._update_trace_selection()
        selected = next((event for event in events
                         if event.get("seq") == self.selected_seq), None)
        detail = ("选择一条事件查看详情。" if selected is None else
                  json.dumps(selected, ensure_ascii=False, indent=2, default=str))
        detail_panel.update(Text(plain_text(detail, 6000)))
        self._render_debug()

    def _render_debug(self) -> None:
        if not self.is_mounted:
            return
        panel = self.query_one("#debug-panel", Static)
        panel.display = self.debug_enabled
        if self.debug_enabled:
            body = "调试预览（脱敏，仅内存）：\n" + "\n\n".join(
                self.debug_messages[-20:])
            panel.update(Text(plain_text(body, 6000)))

    def _select_trace_event(self, selected: dict[str, Any]) -> None:
        self.selected_seq = selected.get("seq")
        self._update_trace_selection()
        detail = json.dumps(selected, ensure_ascii=False, indent=2, default=str)
        self.query_one("#detail-panel", Static).update(Text(plain_text(detail, 6000)))

    def _update_trace_selection(self) -> None:
        if not self.is_mounted:
            return
        for card in self.query_one("#trace-list", VerticalScroll).query(TraceCard):
            card.set_class(card.event.get("seq") == self.selected_seq, "selected")

    def _move_trace_selection(self, offset: int) -> None:
        events = self._visible_events()
        if not events:
            return
        index = next((i for i, event in enumerate(events)
                      if event.get("seq") == self.selected_seq), None)
        if index is None:
            start, _visible = self._trace_window(events)
            target_index = start if offset > 0 else len(events) - 1
        else:
            target_index = min(max(index + offset, 0), len(events) - 1)
        self._select_trace_index(target_index)

    def _select_trace_index(self, index: int) -> None:
        events = self._visible_events()
        if not events:
            return
        target = events[min(max(index, 0), len(events) - 1)]
        self.selected_seq = target.get("seq")
        self.render_panel()
        for card in self.query_one("#trace-list", VerticalScroll).query(TraceCard):
            if card.event.get("seq") == self.selected_seq:
                card.focus()
                break
