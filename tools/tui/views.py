"""Reusable modal and event widgets for the terminal interface."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, Select, Static

from tools.tui.diagnostics import clean_text


def plain_text(value: Any, limit: int = 2000) -> str:
    return clean_text(str(value), limit=limit)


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
