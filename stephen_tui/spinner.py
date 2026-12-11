"""Thinking spinner used while assistant output is streaming."""

from __future__ import annotations

import time
import random

from rich.text import Text
from textual.widgets import Static

from .theme import THEMES, Theme


class Spinner(Static):
    verbs = ("Thinking", "Planning", "Checking")

    def __init__(self, *, theme: Theme = THEMES["Aurora"], started_at: float | None = None,
                 verb_index: int | None = None) -> None:
        self.theme = theme
        self.started_at = time.monotonic() if started_at is None else started_at
        self.verb_index = (random.randrange(len(self.verbs)) if verb_index is None
                           else verb_index % len(self.verbs))
        super().__init__()

    def on_mount(self) -> None:
        self.auto_refresh = 1

    def render(self) -> Text:
        elapsed = max(0, int(time.monotonic() - self.started_at))
        text = Text()
        text.append("✻", style=None if self.theme.accent == "terminal" else self.theme.accent)
        text.append(f" {self.verbs[self.verb_index]}… ({elapsed}s · esc to interrupt)")
        return text

