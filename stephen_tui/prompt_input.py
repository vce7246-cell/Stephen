"""Prompt input, history, queueing and global shortcut behavior for P4."""

from __future__ import annotations

import json
import re
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path

from rich.segment import Segment
from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.reactive import reactive
from textual.strip import Strip
from textual.widgets import TextArea


class HistoryStore:
    """JSONL-backed input history."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else Path.home() / ".stephen" / "history.jsonl"

    def read(self) -> list[str]:
        if not self.path.exists():
            return []
        values = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip():
                values.append(item["text"])
        return values

    def append(self, text: str) -> None:
        if not text.strip():
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"text": text}, ensure_ascii=False) + "\n")


class PromptInput(TextArea):
    """Multiline prompt editor with history, paste folding and queue state."""

    queued_message: reactive[str | None] = reactive(None)

    BINDINGS = [
        Binding("escape", "prompt_escape", show=False, priority=True),
        Binding("ctrl+c", "prompt_ctrl_c", show=False, priority=True),
        Binding("ctrl+l", "prompt_ctrl_l", show=False, priority=True),
    ]

    def __init__(self, *, history: HistoryStore | None = None,
                 read_clipboard: Callable[[], str] | None = None,
                 complete_on_enter: Callable[[str], bool] | None = None,
                 run_navigation: Callable[[str], bool] | None = None,
                 on_submit: Callable[[str], None] | None = None,
                 on_interrupt: Callable[[], None] | None = None,
                 on_close_popup: Callable[[], None] | None = None,
                 on_restore: Callable[[str], None] | None = None,
                 on_exit: Callable[[], None] | None = None,
                 on_clear_screen: Callable[[], None] | None = None) -> None:
        self.history_store = history or HistoryStore()
        self._read_clipboard = read_clipboard
        self._complete_on_enter = complete_on_enter
        self._run_navigation = run_navigation
        self.on_submit_callback = on_submit
        self.on_interrupt_callback = on_interrupt
        self.on_close_popup_callback = on_close_popup
        self.on_restore_callback = on_restore
        self.on_exit_callback = on_exit
        self.on_clear_screen_callback = on_clear_screen
        self.history_items = self.history_store.read()
        self.history_index: int | None = None
        self.pasted_text: dict[str, str] = {}
        self.paste_number = 0
        self.queue: deque[str] = deque()
        self.running = False
        self._last_escape: float | None = None
        self._last_ctrl_c: float | None = None
        super().__init__(show_line_numbers=False)

    @property
    def gutter_width(self) -> int:
        return 2  # Reserve "> " in the editor's wrap, mouse and cursor geometry.

    def render_line(self, y: int) -> Strip:
        line = super().render_line(y)
        marker = "> " if self.scroll_offset.y + y == 0 else "  "
        return Strip.join((Strip([Segment(marker, self.rich_style)]), line))

    def set_value(self, text: str) -> None:
        self.load_text(text)

    @property
    def bash_mode(self) -> bool:
        return self.text.startswith("!")

    def on_text_area_changed(self) -> None:
        self.set_class(self.bash_mode, "bash-mode")

    def on_paste(self, event: events.Paste) -> None:
        event.prevent_default()
        event.stop()
        if not self.read_only:
            self.paste(event.text)

    def action_paste(self) -> None:
        if not self.read_only:
            self.paste(self._read_clipboard() if self._read_clipboard else self.app.clipboard)

    def paste(self, text: str) -> str:
        lines = text.splitlines()
        if len(lines) > 10:
            self.paste_number += 1
            placeholder = f"[Pasted text #{self.paste_number} +{len(lines) - 1} lines]"
            self.pasted_text[placeholder] = text
            text = placeholder
        self.replace(text, *self.selection, maintain_selection_offset=False)
        return text

    def expand_pasted(self, text: str) -> str:
        return re.sub(r"\[Pasted text #\d+ \+\d+ lines\]",
                      lambda match: self.pasted_text.get(match[0], match[0]), text)

    def set_running(self, running: bool) -> None:
        self.running = running
        if not running:
            self.queued_message = None

    def submit(self) -> str | None:
        text = self.expand_pasted(self.text)
        if not text.strip():
            return None
        navigated = self._run_navigation is not None and self._run_navigation(text)
        if not navigated:
            self.history_store.append(text)
            self.history_items.append(text)
        self.history_index = None
        self.pasted_text.clear()
        self.set_value("")
        if navigated:
            return None
        if self.running:
            self.queue.append(text)
            self.queued_message = "queued: " + self.queue[0].splitlines()[0]
            return None
        if self.on_submit_callback is not None:
            self.on_submit_callback(text)
        return text

    def finish_current(self) -> str | None:
        if not self.queue:
            self.set_running(False)
            return None
        text = self.queue.popleft()
        self.queued_message = ("queued: " + self.queue[0].splitlines()[0]) if self.queue else None
        if self.on_submit_callback is not None:
            self.on_submit_callback(text)
        return text

    def history_up(self) -> str:
        if not self.history_items:
            return self.text
        if self.history_index is None:
            self.history_index = len(self.history_items)
        self.history_index = max(0, self.history_index - 1)
        self.set_value(self.history_items[self.history_index])
        return self.text

    def history_down(self) -> str:
        if self.history_index is None:
            return self.text
        self.history_index += 1
        if self.history_index >= len(self.history_items):
            self.history_index = None
            self.set_value("")
        else:
            self.set_value(self.history_items[self.history_index])
        return self.text

    def on_blur(self) -> None:
        self._last_escape = None

    def handle_prompt_key(self, key: str, *, now: float | None = None) -> str | None:
        current = time.monotonic() if now is None else now
        if key != "escape":
            self._last_escape = None
        if key == "enter":
            row, column = self.cursor_location
            if self.selection.is_empty and column and self.document[row][column - 1] == "\\":
                self.replace("\n", (row, column - 1), (row, column), maintain_selection_offset=False)
                return None
            return self.submit()
        if key == "shift+enter":
            self.replace("\n", *self.selection, maintain_selection_offset=False)
            return None
        if key == "escape":
            if self._last_escape is not None and current - self._last_escape <= 1:
                self._last_escape = None
                if self.history_items:
                    text = self.history_items[-1]
                    self.set_value(text)
                    if self.on_restore_callback is not None:
                        self.on_restore_callback(text)
                    return text
            self._last_escape = current
            if self.running and self.on_interrupt_callback is not None:
                self.on_interrupt_callback()
            elif self.on_close_popup_callback is not None:
                self.on_close_popup_callback()
            return None
        if key == "ctrl+c":
            if self._last_ctrl_c is not None and current - self._last_ctrl_c <= 1:
                self._last_ctrl_c = None
                if self.on_exit_callback is not None:
                    self.on_exit_callback()
                return None
            self._last_ctrl_c = current
            self.set_value("")
            return None
        if key == "ctrl+l":
            if self.on_clear_screen_callback is not None:
                self.on_clear_screen_callback()
            return None
        return None

    def render_status(self) -> Text:
        return Text(self.queued_message or "")

    def action_prompt_escape(self) -> None:
        self.handle_prompt_key("escape")

    def action_prompt_ctrl_c(self) -> None:
        self.handle_prompt_key("ctrl+c")

    def action_prompt_ctrl_l(self) -> None:
        self.handle_prompt_key("ctrl+l")

    def on_key(self, event) -> None:
        # Keep inserts, paste, and submit in the editor's FIFO. Priority bindings
        # run in the app's queue and can overtake characters forwarded here.
        if event.key in {"ctrl+v", "super+v", "enter", "shift+enter"}:
            event.prevent_default()
            event.stop()
            if event.key in {"ctrl+v", "super+v"}:
                self.action_paste()
            elif event.key != "enter" or not (self._complete_on_enter and self._complete_on_enter(self.text)):
                self.handle_prompt_key(event.key)
            return
        if event.key not in {"up", "down"}:
            return
        if self.text:
            line = self.cursor_location[0]
            if line not in {0, self.document.line_count - 1}:
                return
        if event.key == "up":
            self.history_up()
        else:
            self.history_down()
        event.prevent_default()
        event.stop()

