"""Permission approval dialog for P6."""

from __future__ import annotations

from collections.abc import Callable

from rich.text import Text
from textual.binding import Binding
from textual.widgets import Static

from .theme import THEMES, Theme


class PermissionDialog(Static):
    """Three-option tool approval dialog."""

    can_focus = True

    BINDINGS = [
        Binding("up", "move_up", show=False),
        Binding("down", "move_down", show=False),
        Binding("1", "choose_one", show=False),
        Binding("2", "choose_two", show=False),
        Binding("3", "choose_three", show=False),
        Binding("enter", "accept", show=False),
        Binding("escape", "deny", show=False),
    ]

    def __init__(self, tool: str, detail: str, *, theme: Theme = THEMES["Aurora"],
                 on_decision: Callable[[str], None] | None = None) -> None:
        self.tool = tool
        self.detail = detail
        self.theme = theme
        self.on_decision = on_decision
        self.selected_index = 0
        self.closed = False
        self.decision: str | None = None
        super().__init__()

    def on_mount(self) -> None:
        self.styles.border = ("round", "ansi_default" if self.theme.accent == "terminal" else self.theme.accent)
        self.border_title = self.tool

    def move(self, delta: int) -> None:
        self.selected_index = (self.selected_index + delta) % 3
        self.refresh()

    def choose(self, index: int) -> str:
        self.selected_index = index
        return self.accept()

    def accept(self) -> str:
        if self.decision is not None:
            return self.decision
        self.decision = ("allow", "allow_always", "deny")[self.selected_index]
        self.closed = True
        self.refresh()
        if self.on_decision is not None:
            self.on_decision(self.decision)
        return self.decision

    def close(self) -> str:
        self.selected_index = 2
        return self.accept()

    def render(self) -> Text:
        text = Text(f"  {self.detail}\n\n  是否允许执行？")
        options = (
            "1. Yes",
            "2. Yes, 本会话内不再询问此工具",
            "3. No, 并告诉 Stephen 该怎么做 (esc)",
        )
        accent = self.theme.accent if self.theme.accent != "terminal" else None
        for index, option in enumerate(options):
            marker = "❯" if index == self.selected_index else " "
            text.append(f"\n  {marker} {option}", style=accent if index == self.selected_index else None)
        return text

    def action_move_up(self) -> None:
        self.move(-1)

    def action_move_down(self) -> None:
        self.move(1)

    def action_choose_one(self) -> None:
        self.choose(0)

    def action_accept(self) -> None:
        self.accept()

    def action_choose_two(self) -> None:
        self.choose(1)

    def action_choose_three(self) -> None:
        self.choose(2)

    def action_deny(self) -> None:
        self.close()

