"""Themes and terminal color capability handling."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from enum import IntEnum
from functools import lru_cache


class ColorLevel(IntEnum):
    NONE = 0
    ANSI16 = 1
    ANSI256 = 2
    TRUECOLOR = 3


@dataclass(frozen=True)
class Theme:
    name: str
    stops: tuple[str, ...]
    accent: str
    success: str = "green"
    error: str = "red"
    warning: str = "yellow"
    muted: str = "gray"


THEMES = {
    "Aurora": Theme("Aurora", ("#34E3B0", "#3BA7FF", "#7C5CFF"), "#3BA7FF"),
    "Ember": Theme("Ember", ("#FFB347", "#FF6B6B", "#D946EF"), "#FF6B6B"),
    "Mono": Theme("Mono", (), "terminal"),
}


def detect_color_level(*, is_tty: bool | None = None, environ: dict[str, str] | None = None) -> ColorLevel:
    env = os.environ if environ is None else environ
    if "NO_COLOR" in env or env.get("TERM") == "dumb":
        return ColorLevel.NONE
    if is_tty is None:
        is_tty = bool(getattr(sys.stdout, "isatty", lambda: False)())
    if not is_tty:
        return ColorLevel.NONE
    color = env.get("COLORTERM", "").lower()
    term = env.get("TERM", "").lower()
    if color in {"truecolor", "24bit"} or "direct" in term:
        return ColorLevel.TRUECOLOR
    if "256color" in term:
        return ColorLevel.ANSI256
    return ColorLevel.ANSI16


def ansi_rgb(red: int, green: int, blue: int, level: ColorLevel) -> str:
    if level == ColorLevel.TRUECOLOR:
        return f"\033[38;2;{red};{green};{blue}m"
    if level == ColorLevel.ANSI256:
        index = _nearest_xterm_index(red, green, blue)
        return f"\033[38;5;{index}m"
    if level == ColorLevel.ANSI16:
        return "\033[36m"
    return ""


@lru_cache(maxsize=1)
def _xterm_palette() -> tuple[tuple[int, int, int], ...]:
    system = (
        (0, 0, 0), (128, 0, 0), (0, 128, 0), (128, 128, 0),
        (0, 0, 128), (128, 0, 128), (0, 128, 128), (192, 192, 192),
        (128, 128, 128), (255, 0, 0), (0, 255, 0), (255, 255, 0),
        (0, 0, 255), (255, 0, 255), (0, 255, 255), (255, 255, 255),
    )
    levels = (0, 95, 135, 175, 215, 255)
    cube = tuple(
        (levels[red], levels[green], levels[blue])
        for red in range(6)
        for green in range(6)
        for blue in range(6)
    )
    gray = tuple((value, value, value) for value in range(8, 239, 10))
    return system + cube + gray


def _nearest_xterm_index(red: int, green: int, blue: int) -> int:
    palette = _xterm_palette()
    return min(
        range(len(palette)),
        key=lambda index: sum((channel - target) ** 2
                              for channel, target in zip(palette[index], (red, green, blue))),
    )


def colorize(text: str, level: ColorLevel, rgb: tuple[int, int, int]) -> str:
    prefix = ansi_rgb(*rgb, level)
    return f"{prefix}{text}\033[0m" if prefix else text

