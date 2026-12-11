"""Conversation message widgets for the P2 conversation flow."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from pygments.token import Comment, Keyword, String
from rich.markdown import Markdown
from rich.style import Style
from rich.syntax import ANSISyntaxTheme
from rich.table import Table
from rich.text import Text
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.geometry import Size
from textual.widget import Widget
from textual.widgets import Static

from .theme import THEMES, Theme
from .tools import ToolCallBlock


CODE_THEME = ANSISyntaxTheme({
    Keyword: Style(bold=True),
    Comment: Style(italic=True),
    String: Style(italic=True),
})


class UserMessage(Static):
    """A user message with the required ``>`` prefix."""

    def __init__(self, text: str) -> None:
        self.message_text = text
        super().__init__()

    def render(self) -> Text:
        return Text(f"> {self.message_text}")


class AssistantMessage(Static):
    """A streaming Markdown assistant message with an accent prefix."""

    def __init__(self, text: str = "", *, streaming: bool = True,
                 theme: Theme = THEMES["Aurora"]) -> None:
        self.message_text = text
        self.streaming = streaming
        self._visible_text = text
        self.theme = theme
        self._last_render_at = 0.0
        self._pending_frame: asyncio.TimerHandle | None = None
        self._finished_height: tuple[int, int] | None = None
        super().__init__()

    def append_delta(self, text: str, *, now: float | None = None) -> bool:
        self._finished_height = None
        self.message_text += text
        current = time.perf_counter() if now is None else now
        remaining = 1 / 30 - (current - self._last_render_at)
        if remaining > 0:
            if self._pending_frame is None and self.is_attached:
                self._pending_frame = asyncio.get_running_loop().call_later(remaining, self._flush)
            return False
        self._flush(current)
        return True

    def _flush(self, current: float | None = None) -> None:
        if self._pending_frame is not None:
            self._pending_frame.cancel()
            self._pending_frame = None
        self._last_render_at = time.perf_counter() if current is None else current
        self._visible_text = self.message_text
        self.refresh(layout=True)

    def finish(self) -> None:
        self.streaming = False
        self._flush()

    def on_mount(self) -> None:
        if self._visible_text != self.message_text and self._pending_frame is None:
            self._flush()

    def on_unmount(self) -> None:
        if self._pending_frame is not None:
            self._pending_frame.cancel()

    def get_content_height(self, container: Size, viewport: Size, width: int) -> int:
        # Sibling layout changes may invalidate Textual's measurement of a finished reply.
        if self._finished_height is not None and self._finished_height[0] == width:
            return self._finished_height[1]
        height = super().get_content_height(container, viewport, width)
        if not self.streaming:
            self._finished_height = (width, height)
        return height

    def render(self) -> Table:
        prefix = Text("●", style="" if self.theme.accent == "terminal" else self.theme.accent)
        table = Table.grid(padding=(0, 1))
        table.add_column(no_wrap=True)
        table.add_column()
        table.add_row(prefix, Markdown(self._visible_text, code_theme=CODE_THEME))
        return table


class MessageList(VerticalScroll):
    """History container that mounts completed messages as independent widgets."""

    BINDINGS = [Binding("ctrl+o", "toggle_tool_details", "Toggle tool details")]

    def __init__(self, *children: Widget, theme: Theme = THEMES["Aurora"]) -> None:
        self.theme = theme
        self.current_assistant: AssistantMessage | None = None
        self.tool_blocks: dict[str, ToolCallBlock] = {}
        super().__init__(*children)

    def _size_updated(self, size: Size, virtual_size: Size, container_size: Size, layout: bool = True) -> bool:
        # Mounting the spinner can shrink the viewport while a reply grows.
        # Decide whether to follow using the previous content *and* viewport.
        was_at_end = self.is_vertical_scroll_end
        changed = super()._size_updated(size, virtual_size, container_size, layout)
        if changed and was_at_end and not self.is_vertical_scroll_end:
            self.scroll_end(animate=False, immediate=True)
        return changed

    def add_user(self, text: str) -> UserMessage:
        message = UserMessage(text)
        self.mount(message)
        self.scroll_end(animate=False)
        return message

    def start_assistant(self) -> AssistantMessage:
        if self.current_assistant is not None:
            self.current_assistant.finish()
        message = AssistantMessage(theme=self.theme)
        self.current_assistant = message
        self.mount(message)
        return message

    def handle_event(self, event: dict[str, Any]) -> None:
        event_type = event.get("type")
        if event_type == "text_delta":
            if self.current_assistant is None:
                self.start_assistant()
            self.current_assistant.append_delta(event.get("text", ""))
        elif event_type == "done" and self.current_assistant is not None:
            self.current_assistant.finish()
            self.current_assistant = None
        elif event_type == "tool_start":
            tool_id = event.get("id", "")
            block = ToolCallBlock(tool_id, event.get("name", "tool"), event.get("input"),
                                  status="running", theme=self.theme)
            self.tool_blocks[tool_id] = block
            self.mount(block)
        elif event_type == "tool_end":
            block = self.tool_blocks.get(event.get("id", ""))
            if block is not None:
                block.set_result(ok=bool(event.get("ok")), output=event.get("output", ""))

    def action_toggle_tool_details(self) -> None:
        for block in self.tool_blocks.values():
            block.toggle()

