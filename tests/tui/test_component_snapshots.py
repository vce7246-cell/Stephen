"""Plain-text component baselines. Each file contains the named rendered states."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from stephen_tui.agent import MockAgentSession
from stephen_tui.app import StephenApp
from stephen_tui.banner import WelcomeBanner
from stephen_tui.commands import CommandPalette
from stephen_tui.messages import AssistantMessage, MessageList, UserMessage
from stephen_tui.permission import PermissionDialog
from stephen_tui.prompt_input import PromptInput
from stephen_tui.spinner import Spinner
from stephen_tui.status import StatusBar
from stephen_tui.theme import ColorLevel
from stephen_tui.tools import DiffView, ToolCallBlock


BASELINES = Path(__file__).with_name("snapshots")
DIFF = "@@ -7,1 +7,1 @@\n-old value\n+new value"


def check_snapshot(component, **frames):
    assert all(frames.values()), f"empty frame for {component}"
    actual = "\n\n".join(f"[{state}]\n{frame}" for state, frame in frames.items()) + "\n"
    assert actual == (BASELINES / f"{component}.txt").read_text(encoding="utf-8")


def frame(widget):
    """Crop the composited screen in terminal cells, including the widget border."""
    region = widget.region
    strips = widget.screen._compositor.render_strips()
    lines = [strip.crop(region.x, region.right).text.rstrip()
             for strip in strips[region.y:region.bottom]]
    return "\n".join(lines).rstrip("\n")


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)


def test_banner_snapshots():
    frames = {}
    for width, tty in [(100, True), (60, True), (40, True), (100, False)]:
        banner = WelcomeBanner(columns=width, rows=30, is_tty=tty, color_level=ColorLevel.TRUECOLOR,
                               cwd="/project")
        frames[banner.variant] = banner.render().plain
    check_snapshot("WelcomeBanner", **frames)


def test_full_welcome_layout_and_empty_prompt(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")

    async def run():
        session = MockAgentSession([])
        session.send = Mock(wraps=session.send)
        app = StephenApp(session)
        async with app.run_test(size=(100, 40)) as pilot:
            banner = app.query_one(WelcomeBanner)
            assert banner.variant == "full"
            rows = frame(banner).splitlines()
            assert rows[5].startswith("██▀") and rows[6] == ""
            assert rows[7].startswith("v0.1.0") and rows[8].startswith("Tips:")
            prompt = app.query_one(PromptInput)
            assert app.focused is prompt
            assert frame(prompt).splitlines()[1].startswith("│ > ")
            await pilot.press("enter")
            session.send.assert_not_called()
            await pilot.press("x")
            assert frame(prompt).splitlines()[1].startswith("│ > x")
            await pilot.press("enter")
            session.send.assert_called_once_with("x")
            assert prompt.text == "" and frame(prompt).splitlines()[1].startswith("│ > ")
    asyncio.run(run())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ConPTY")
def test_captured_full_welcome_layout(monkeypatch):
    from scripts import snap_windows

    monkeypatch.delenv("SNAP_COMMAND", raising=False)
    rows = snap_windows.capture(100).splitlines()
    assert rows[5].startswith("██▀") and rows[6] == ""
    assert rows[7].startswith("v0.1.0") and rows[8].startswith("Tips:")
    top = next(i for i, row in enumerate(rows) if row.startswith("╭─"))
    assert rows[top + 1].startswith("│ > ")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ConPTY")
@pytest.mark.parametrize("width", [40, 100])
def test_interactive_pty_frames(width):
    from scripts.snap_interactions import capture_interactions, format_frames

    frames = capture_interactions(width)
    menu = frames["menu-next"]
    assert menu.index("│ > /mo") < menu.index("  ❯ /model")
    assert "❯ 1. Yes" in frames["permission"]
    assert "❯ 2. Yes" in frames["permission-next"]
    assert "是否允许执行" not in frames["after-choice"]
    assert "42 + " not in frames["after-choice"]
    assert "⎿ +1 -1" not in frames["after-choice"]
    assert "  ⎿ +1 -1\n  @@ -42" in frames["expanded-diff"]
    assert "42 + " in frames["expanded-diff"] and "42 - " in frames["expanded-diff"]
    baseline = Path("docs/snapshots") / f"interactions-{width}.txt"
    assert format_frames(frames) == baseline.read_text(encoding="utf-8")


def test_assistant_fenced_code_highlighting(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("COLORTERM", "truecolor")
    monkeypatch.setenv("TERM", "xterm-256color")

    async def run():
        resume = asyncio.Event()
        first = "Example\n\n```python\nif value == 42:  # sample\n"

        class PausedReplay(MockAgentSession):
            async def send(self, message):
                async for event in super().send(message):
                    yield event
                    if event.get("text") == first:
                        await resume.wait()

        session = PausedReplay([
            {"type": "text_delta", "text": first},
            {"type": "text_delta", "text": '    return "ready"\n```\n\nFinished.'},
            {"type": "done"},
        ])
        app = StephenApp(session, banner_setting="off")
        async with app.run_test(size=(100, 40)) as pilot:
            app.query_one(PromptInput).set_value("Show Python")
            await pilot.press("enter")
            for streaming in (True, False):
                await pilot.pause()
                assistant = app.query_one(AssistantMessage)
                assert assistant.streaming is streaming
                strips = app.screen._compositor.render_strips()

                def styles_for(token):
                    for y in range(assistant.region.y, assistant.region.bottom):
                        x = strips[y].text.find(token)
                        if x >= 0:
                            return [app.screen.get_style_at(i, y) for i in range(x, x + len(token))]
                    pytest.fail(f"Missing visible token {token!r}")

                body = styles_for("Example")[0]
                tokens = [("if", "bold"), ("value", None), ("42", None), ("# sample", "italic")]
                if not streaming:
                    tokens.extend([("return", "bold"), ('"ready"', "italic"), ("Finished.", None)])
                for token, face in tokens:
                    for style in styles_for(token):
                        assert (style.color, style.bgcolor) == (body.color, body.bgcolor)
                        assert bool(style.bold) == (face == "bold")
                        assert bool(style.italic) == (face == "italic")
                resume.set()
    asyncio.run(run())


def test_spinner_snapshot(monkeypatch):
    monkeypatch.setattr("stephen_tui.spinner.time", SimpleNamespace(monotonic=lambda: 112))
    check_snapshot("Spinner", thinking=Spinner(started_at=100, verb_index=0).render().plain)


def test_diff_snapshot():
    rendered = DiffView(DIFF).render()
    check_snapshot("DiffView", replacement=rendered.plain)
    assert [(rendered.plain[s.start:s.end], s.style) for s in rendered.spans
            if s.style in ("green", "red")] == [("   7 -old value", "red"), ("   7 +new value", "green")]


def test_mock_conversation_snapshots(tmp_path, monkeypatch):
    # Exercise banner_setting="off" rather than the forced plain variant.
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    async def run():
        partial = asyncio.Event()
        resume = asyncio.Event()

        class PausedReplay(MockAgentSession):
            async def send(self, message):
                async for event in super().send(message):
                    yield event
                    if event.get("text") == "Checking":
                        partial.set()
                        await resume.wait()

        session = PausedReplay([
            {"type": "text_delta", "text": "Checking"},
            {"type": "text_delta", "text": " **settings**."},
            {"type": "tool_start", "id": "t1", "name": "Update settings.py"},
            {"type": "tool_end", "id": "t1", "ok": True, "output": DIFF},
            {"type": "usage", "inputTokens": 12, "outputTokens": 5, "cost": 0.04},
            {"type": "done"},
        ])
        app = StephenApp(session, cwd=tmp_path, banner_setting="off")
        async with app.run_test(size=(80, 30)) as pilot:
            prompt = app.query_one(PromptInput)
            prompt.set_value("Review settings")
            await pilot.press("enter")
            await asyncio.wait_for(partial.wait(), timeout=3)
            await pilot.pause()
            assistant = app.query_one(AssistantMessage)
            assert assistant.streaming
            first = frame(assistant)
            resume.set()
            await pilot.pause()
            assert not assistant.streaming
            check_snapshot("AssistantMessage", streaming=first, completed=frame(assistant))
            check_snapshot("UserMessage", submitted=frame(app.query_one(UserMessage)))
            tool = app.query_one(ToolCallBlock)
            collapsed = frame(tool)
            await pilot.press("ctrl+o")
            expanded = frame(tool)
            assert "new value" in expanded and "new value" not in collapsed
            check_snapshot("ToolCallBlock", collapsed=collapsed, expanded=expanded)
            check_snapshot("MessageList", conversation=frame(app.query_one(MessageList)))
            await pilot.press("ctrl+o")
            assert frame(tool) == collapsed
            check_snapshot("StatusBar", usage=frame(app.query_one(StatusBar)))
    asyncio.run(run())


def test_expanded_tool_counts_changes_across_hunks_and_files():
    async def run():
        diff = ("--- a/first\n+++ b/first\n@@ -10,2 +10,3 @@\n context\n---old\n+++new\n+extra\n"
                "\\ No newline at end of file\n@@ -20 +21,0 @@\n-removed\n"
                "--- /dev/null\n+++ b/second\n@@ -0,0 +1,2 @@\n+first\n+second")
        session = MockAgentSession([
            {"type": "tool_start", "id": "update", "name": "update_file"},
            {"type": "tool_end", "id": "update", "ok": True, "output": diff},
            {"type": "done"},
        ])
        app = StephenApp(session)
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.press("x", "enter")
            tool = app.query_one(ToolCallBlock)
            collapsed = frame(tool)
            assert "⎿ +4 -2" not in collapsed
            await pilot.press("ctrl+o")
            rows = frame(tool).splitlines()
            assert rows[1] == "⎿ +4 -2" and "--- a/first" in rows[2]
            await pilot.press("ctrl+o")
            assert frame(tool) == collapsed
    asyncio.run(run())


def test_editor_menu_and_permission_snapshots(tmp_path):
    async def run():
        session = MockAgentSession([
            {"type": "permission_request", "id": "p1", "tool": "Bash", "detail": "echo hello"},
            {"type": "done"},
        ])
        app = StephenApp(session, cwd=tmp_path, banner_setting="off")
        async with app.run_test(size=(60, 35)) as pilot:
            prompt = app.query_one(PromptInput)
            prompt.set_value("first line\nsecond line")
            await pilot.pause()
            check_snapshot("PromptInput", multiline=frame(prompt))
            prompt.set_value("/mo")
            await pilot.pause()
            palette = app.query_one(CommandPalette)
            first = frame(palette)
            await pilot.press("down")
            check_snapshot("CommandPalette", first=first, next=frame(palette))
            await pilot.press("escape")
            prompt.set_value("Run check")
            await pilot.press("enter")
            dialog = app.query_one(PermissionDialog)
            default = frame(dialog)
            await pilot.press("down")
            check_snapshot("PermissionDialog", default=default, session_allow=frame(dialog))
            await pilot.press("enter")
            assert session.permission_responses == {"p1": "allow_always"}
    asyncio.run(run())
