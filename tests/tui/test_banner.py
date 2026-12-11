import asyncio
from io import StringIO
from pathlib import Path
import re

import pyte
import pytest
from rich.console import Console
from textual.geometry import Region

from stephen_tui.agent import MockAgentSession
from stephen_tui.app import StephenApp
from stephen_tui.art_generated import ART
from stephen_tui.banner import WelcomeBanner, gradient, select_variant
from stephen_tui.theme import ColorLevel, THEMES


def test_gradient_anchor_values():
    stops = THEMES["Aurora"].stops
    assert gradient(stops, 0) == "#34E3B0"
    assert gradient(stops, 0.5) == "#3BA7FF"
    assert gradient(stops, 1) == "#7C5CFF"


def test_variant_boundaries_and_priority():
    color = ColorLevel.TRUECOLOR
    assert select_variant(49, 24, True, color) == "minimal"
    assert select_variant(50, 24, True, color) == "compact"
    assert select_variant(89, 24, True, color) == "compact"
    assert select_variant(90, 24, True, color) == "full"
    assert select_variant(90, 19, True, color) == "minimal"
    assert select_variant(90, 20, True, color) == "full"
    assert select_variant(90, 24, False, color) == "plain"
    assert select_variant(90, 24, True, ColorLevel.NONE) == "plain"
    assert select_variant(90, 24, True, color, "minimal") == "minimal"
    assert select_variant(90, 24, True, color, "off") == "off"


def test_generated_art_matches_golden_sections():
    golden = Path("docs/references/banner_golden.txt").read_text(encoding="utf-8")
    full = golden.split("## full (77x6)\n", 1)[1].split("\n## compact", 1)[0].rstrip("\n")
    compact = golden.split("## compact (39x6)\n", 1)[1].split("\n## minimal", 1)[0].rstrip("\n")
    assert "\n".join(ART["full"]) == full
    assert "\n".join(ART["compact"]) == compact


def test_welcome_banner_plain_output_variants():
    plain = WelcomeBanner(columns=40, rows=24, is_tty=False,
                          color_level=ColorLevel.NONE, theme=THEMES["Aurora"],
                          version="0.1.0", model="default-model", cwd="/tmp/project").render()
    assert plain.plain == "Stephen v0.1.0"

    minimal = WelcomeBanner(columns=49, rows=24, is_tty=True,
                             color_level=ColorLevel.TRUECOLOR, theme=THEMES["Aurora"],
                             version="0.1.0", model="default-model", cwd="/tmp/project").render()
    assert minimal.plain == ">_ Stephen v0.1.0\ndefault-model · /tmp/project · /help"


def test_resize_reselects_banner_variant():
    banner = WelcomeBanner(columns=100, rows=24, is_tty=True,
                           color_level=ColorLevel.TRUECOLOR, theme=THEMES["Aurora"])
    assert banner.variant == "full"
    banner.resize(60, 24)
    assert banner.variant == "compact"
    banner.resize(40, 24)
    assert banner.variant == "minimal"


def golden_brand(variant):
    golden = Path("docs/references/banner_golden.txt").read_text(encoding="utf-8")
    for section in golden.removesuffix("\n").split("\n\n"):
        header, body = section.split("\n", 1)
        if header.split()[1] == variant:
            return body
    raise AssertionError(f"Missing golden section: {variant}")


@pytest.mark.parametrize(("variant", "width"), [("full", 100), ("compact", 60),
                                                 ("minimal", 40), ("plain", 100)])
def test_rendered_banner_matches_golden(variant, width):
    banner = WelcomeBanner(columns=width, rows=40, is_tty=variant != "plain",
                           color_level=ColorLevel.TRUECOLOR, cwd="/project")
    output = StringIO()
    console = Console(file=output, width=width, force_terminal=True, color_system="truecolor",
                      no_color=False)
    console.print(banner.render(), end="")
    raw = output.getvalue()
    plain = re.sub(r"\x1b\[[0-9;]*m", "", raw)
    assert banner.variant == variant
    if variant == "plain":
        assert raw == plain
        brand = plain
    elif variant == "minimal":
        brand, info = plain.split("\n", 1)
        assert info == "default-model · /project · /help"
    else:
        brand, info = plain.split("\n\n", 1)
        assert info.startswith("v0.1.0  ● default-model")
    assert brand == golden_brand(variant)


@pytest.mark.parametrize(("variant", "width"), [("full", 100), ("compact", 60), ("minimal", 40)])
def test_16_color_banner_cells_after_textual_filters(variant, width, monkeypatch):
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("COLORTERM", raising=False)

    async def run():
        app = StephenApp(MockAgentSession([]))
        async with app.run_test(size=(width, 40)) as pilot:
            banner = app.query_one(WelcomeBanner)
            assert banner.color_level == ColorLevel.ANSI16
            console = Console(width=width, force_terminal=True, color_system="standard", no_color=False)
            rows = golden_brand(variant).splitlines()
            for theme in THEMES.values():
                banner.theme = theme
                banner.refresh()
                await pilot.pause()
                strips = banner.render_lines(Region(0, 0, width, banner.size.height))
                for y, expected in enumerate(rows):
                    screen = pyte.Screen(width, 1)
                    pyte.Stream(screen).feed(strips[y].render(console))
                    assert screen.display[0] == expected.ljust(width)
                    glyphs = ">_" if variant == "minimal" else expected
                    for x, glyph in enumerate(glyphs):
                        if glyph != " ":
                            assert screen.buffer[0][x].fg == "cyan"
                            if variant == "minimal":
                                assert screen.buffer[0][x].bold
                if variant != "minimal":
                    screen = pyte.Screen(width, 1)
                    pyte.Stream(screen).feed(strips[len(rows) + 1].render(console))
                    assert screen.buffer[0][screen.display[0].index("●")].fg == "cyan"
    asyncio.run(run())

