"""Responsive Stephen welcome banner."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from rich.text import Text
from textual.filter import ANSIToTruecolor
from textual.widgets import Static

from .art_generated import ART
from .theme import ColorLevel, THEMES, Theme

Variant = Literal["plain", "minimal", "compact", "full", "off"]


def select_variant(columns: int, rows: int, is_tty: bool, color_level: ColorLevel,
                   banner_setting: str = "auto") -> Variant:
    if not is_tty or color_level == ColorLevel.NONE:
        return "plain"
    if banner_setting != "auto":
        if banner_setting not in {"full", "compact", "minimal", "off"}:
            raise ValueError("unsupported banner setting")
        return banner_setting  # type: ignore[return-value]
    if columns < 50 or rows < 20:
        return "minimal"
    if columns < 90:
        return "compact"
    return "full"


def _hex_rgb(value: str) -> tuple[int, int, int]:
    value = value.removeprefix("#")
    return tuple(int(value[offset:offset + 2], 16) for offset in (0, 2, 4))  # type: ignore[return-value]


def gradient(stops: tuple[str, ...], t: float) -> str:
    if not stops:
        return "terminal"
    t = max(0.0, min(1.0, t))
    if len(stops) == 1:
        return stops[0]
    scaled = t * (len(stops) - 1)
    index = min(int(scaled), len(stops) - 2)
    local = scaled - index
    start, end = _hex_rgb(stops[index]), _hex_rgb(stops[index + 1])
    rgb = tuple(round(a + (b - a) * local) for a, b in zip(start, end))
    return "#%02X%02X%02X" % rgb


def colorize_by_column(lines: tuple[str, ...] | list[str], theme: Theme,
                       color_level: ColorLevel) -> list[Text]:
    width = max((len(line) for line in lines), default=1)
    result = []
    for line in lines:
        text = Text()
        for index, character in enumerate(line):
            if character == " " or color_level == ColorLevel.NONE:
                text.append(character)
                continue
            if color_level == ColorLevel.ANSI16:
                text.append(character, style="cyan")
                continue
            if theme.name == "Mono":
                text.append(character)
                continue
            color = gradient(theme.stops, index / max(width - 1, 1))
            text.append(character, style=color)
        result.append(text)
    return result


def _shorten_cwd(cwd: str, maximum: int = 40) -> str:
    home = str(Path.home())
    if cwd == home or cwd.startswith(home + os.sep):
        cwd = "~" + cwd[len(home):]
    if len(cwd) <= maximum:
        return cwd
    available = maximum - 1
    left = available // 2
    right = available - left
    return cwd[:left] + "..." + cwd[-right:]


def _info_texts(variant: Variant, version: str, model: str, cwd: str,
                accent: str | None) -> list[Text]:
    if variant == "minimal":
        return [Text(f"{model} · {_shorten_cwd(cwd)} · /help", style="dim")]
    metadata = Text()
    metadata.append(f"v{version}  ", style="dim")
    metadata.append("●", style=accent)
    metadata.append(f" {model}  ", style=None)
    metadata.append("·", style="dim")
    metadata.append(f"  {_shorten_cwd(cwd)}", style=None)
    tips = Text("Tips: 输入 ", style="dim")
    tips.append("/", style=None)
    tips.append(" 查看命令 · ", style="dim")
    tips.append("@", style=None)
    tips.append(" 引用文件 · ", style="dim")
    tips.append("!", style=None)
    tips.append(" 执行 shell · ", style="dim")
    tips.append("shift+tab", style=None)
    tips.append(" 切换模式", style="dim")
    return [metadata, tips]


class WelcomeBanner(Static):
    """Inline welcome banner rendered once by the caller."""

    def __init__(self, *, columns: int, rows: int, is_tty: bool, color_level: ColorLevel,
                 theme: Theme = THEMES["Aurora"], version: str = "0.1.0",
                 model: str = "default-model", cwd: str = ".", banner_setting: str = "auto") -> None:
        self.variant = select_variant(columns, rows, is_tty, color_level, banner_setting)
        self.is_tty = is_tty
        self.banner_setting = banner_setting
        self.color_level = color_level
        self.theme = theme
        self.version = version
        self.model = model
        self.cwd = cwd
        super().__init__()

    def get_line_filters(self):
        filters = super().get_line_filters()
        if self.color_level == ColorLevel.ANSI16:
            # Preserve SGR 36 through Textual's final rendering pass.
            return [line_filter for line_filter in filters if not isinstance(line_filter, ANSIToTruecolor)]
        return filters

    def render(self) -> Text:
        if self.variant == "off":
            return Text()
        if self.variant == "plain":
            return Text(f"Stephen v{self.version}")
        accent = self.theme.accent if self.theme.accent != "terminal" else None
        if self.color_level == ColorLevel.ANSI16:
            accent = "cyan"
        info = _info_texts(self.variant, self.version, self.model, self.cwd, accent)
        if self.variant == "minimal":
            text = Text()
            text.append(">_", style=f"bold {accent}" if accent else "bold")
            text.append(f" Stephen v{self.version}")
            text.append("\n")
            text.append_text(info[0])
            return text
        lines = colorize_by_column(ART[self.variant], self.theme, self.color_level)
        text = Text("\n").join(lines)
        text.append("\n\n")
        text.append_text(info[0])
        if self.variant != "compact":
            text.append("\n")
            text.append_text(info[1])
        return text

    def resize(self, columns: int, rows: int) -> None:
        """Re-select the responsive variant after a terminal resize."""
        self.variant = select_variant(columns, rows, self.is_tty, self.color_level, self.banner_setting)
        self.refresh()

