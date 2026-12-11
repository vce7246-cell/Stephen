"""Tool call and diff presentation widgets for P3."""

from __future__ import annotations

import re
from typing import Literal

from rich.text import Text
from textual.widgets import Static

from .theme import THEMES, Theme

ToolStatus = Literal["pending", "running", "success", "error"]
HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


class DiffView(Static):
    """Render a unified diff with old/new line numbers and semantic colors."""

    def __init__(self, diff: str, *, theme: Theme = THEMES["Aurora"]) -> None:
        self.diff = diff
        self.theme = theme
        super().__init__()

    def render(self) -> Text:
        output = Text()
        old_line = new_line = old_end = new_end = 0
        added = removed = 0
        lines = self.diff.splitlines()
        for index, line in enumerate(lines):
            if index:
                output.append("\n")
            hunk = HUNK_HEADER.match(line)
            if hunk:
                old_line, new_line = int(hunk[1]), int(hunk[3])
                old_end = old_line + int(hunk[2] or 1)
                new_end = new_line + int(hunk[4] or 1)
                output.append(line, style=theme_style(self.theme.muted))
            elif line.startswith("-") and old_line < old_end:
                output.append(format_line(old_line, "-", line[1:]), style=self.theme.error)
                old_line += 1
                removed += 1
            elif line.startswith("+") and new_line < new_end:
                output.append(format_line(new_line, "+", line[1:]), style=self.theme.success)
                new_line += 1
                added += 1
            elif line.startswith(" ") and old_line < old_end and new_line < new_end:
                output.append(format_line(new_line, " ", line))
                old_line += 1
                new_line += 1
            else:
                output.append(format_line(None, " ", line))
        return Text(f"⎿ +{added} -{removed}\n") + output


def theme_style(value: str) -> str:
    return "dim" if value == "gray" else value


def format_line(number: int | None, marker: str, content: str) -> str:
    number_text = f"{number:>4}" if number is not None else "    "
    return f"{number_text} {marker}{content}"


class ToolCallBlock(Static):
    """A collapsible tool call summary and optional detail output."""

    def __init__(self, tool_id: str, name: str, input_data: object = None, *,
                 status: ToolStatus = "pending", output: str = "",
                 expanded: bool = False, theme: Theme = THEMES["Aurora"]) -> None:
        self.tool_id = tool_id
        self.tool_name = name
        self.input_data = input_data
        self.status = status
        self.output = output
        self.expanded = expanded
        self.theme = theme
        super().__init__()

    def set_result(self, *, ok: bool, output: str) -> None:
        self.status = "success" if ok else "error"
        self.output = output
        self.refresh(layout=True)

    def toggle(self) -> None:
        self.expanded = not self.expanded
        self.refresh(layout=True)

    def render(self) -> Text:
        status_icon = {"pending": "", "running": "", "success": " ✔", "error": " ✘"}[self.status]
        status_style = {
            "pending": self.theme.warning,
            "running": self.theme.accent,
            "success": self.theme.success,
            "error": self.theme.error,
        }[self.status]
        summary = Text("⎿ ")
        summary.append(self.tool_name)
        if status_icon:
            summary.append(status_icon, style=status_style)
        if self.expanded and self.output:
            summary.append("\n")
            detail = DiffView(self.output, theme=self.theme).render() if HUNK_HEADER.search(self.output) else Text(self.output)
            summary.append_text(detail)
        return summary

