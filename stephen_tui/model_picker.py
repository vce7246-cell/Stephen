"""Keyboard picker for the current session's ordinary reply routes."""

import asyncio

from rich.text import Text
from textual.binding import Binding
from textual.widgets import Static


class ModelPicker(Static):
    can_focus = True
    BINDINGS = [Binding("up", "move(-1)"), Binding("down", "move(1)"),
                Binding("enter", "accept"), Binding("escape", "cancel")]

    def __init__(self, routes: tuple[str, ...], current: str | None, accent: str, *,
                 title: str = "回复模型", labels: dict[str, str] | None = None) -> None:
        self.title_text = title
        self.labels = labels or {}
        self.routes = routes
        self.current = current
        self.cursor = routes.index(current) if current in routes else 0
        self.accent = None if accent == "terminal" else accent
        self.choice: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
        super().__init__()

    def render(self) -> Text:
        text = Text(self.title_text)
        if self.current is not None and self.current not in self.routes:
            text.append(f"（当前：{self.current}，不可用）")
        first = max(0, self.cursor - 7)
        for index, route in enumerate(self.routes[first:first + 8], start=first):
            selected = index == self.cursor
            mark = "❯" if selected else " "
            suffix = "（当前）" if route == self.current else ""
            text.append(f"\n{mark} {self.labels.get(route, route)}{suffix}", style=self.accent if selected else None)
        return text

    def action_move(self, delta: int) -> None:
        self.cursor = (self.cursor + delta) % len(self.routes)
        self.refresh()

    def action_accept(self) -> None:
        if not self.choice.done():
            self.choice.set_result(self.routes[self.cursor])

    def action_cancel(self) -> None:
        if not self.choice.done():
            self.choice.set_result(None)
