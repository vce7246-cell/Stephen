from stephen_tui.theme import ColorLevel, THEMES, ansi_rgb, detect_color_level


def test_theme_values_match_spec():
    assert THEMES["Aurora"].stops == ("#34E3B0", "#3BA7FF", "#7C5CFF")
    assert THEMES["Aurora"].accent == "#3BA7FF"
    assert THEMES["Ember"].stops == ("#FFB347", "#FF6B6B", "#D946EF")
    assert THEMES["Ember"].accent == "#FF6B6B"
    assert THEMES["Mono"].stops == ()


def test_color_capability_fallback_order():
    assert detect_color_level(is_tty=True, environ={"NO_COLOR": "1"}) == ColorLevel.NONE
    assert detect_color_level(is_tty=True, environ={"TERM": "dumb"}) == ColorLevel.NONE
    assert detect_color_level(is_tty=False, environ={"TERM": "xterm-256color"}) == ColorLevel.NONE
    assert detect_color_level(is_tty=True, environ={"TERM": "xterm-256color"}) == ColorLevel.ANSI256
    assert detect_color_level(is_tty=True, environ={"COLORTERM": "truecolor"}) == ColorLevel.TRUECOLOR


def test_ansi_rgb_downgrades():
    assert ansi_rgb(52, 227, 176, ColorLevel.TRUECOLOR) == "\033[38;2;52;227;176m"
    assert ansi_rgb(52, 227, 176, ColorLevel.ANSI16) == "\033[36m"
    assert ansi_rgb(52, 227, 176, ColorLevel.NONE) == ""

