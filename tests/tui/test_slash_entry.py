import asyncio
from pathlib import Path
from unittest.mock import Mock, call

import pytest
from textual.color import Color

from stephen_tui.agent import MockAgentSession
from stephen_tui.app import StephenApp
from stephen_tui.banner import WelcomeBanner
from stephen_tui.commands import CommandPalette
from stephen_tui.messages import AssistantMessage, MessageList, UserMessage
from stephen_tui.permission import PermissionDialog
from stephen_tui.prompt_input import PromptInput
from stephen_tui.status import StatusBar
from stephen_tui.spinner import Spinner
from stephen_tui.theme import THEMES
from stephen_tui.tools import ToolCallBlock


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)


async def submit(pilot, text):
    pilot.app.query_one(PromptInput).set_value(text)
    await pilot.press("enter")
    if not pilot.app._exit:
        await pilot.pause()


def last_notice(app):
    notice = app.query_one(MessageList).children[-1]
    return "\n".join(notice.render_line(y).text.rstrip() for y in range(notice.size.height))


def test_home_end_navigate_locally_during_reply(tmp_path):
    async def run():
        release = asyncio.Event()
        requests = []

        class StreamingSession(MockAgentSession):
            async def send(self, text):
                requests.append(text)
                yield {"type": "text_delta", "text": "\n\n".join(f"paragraph {n}" for n in range(32))}
                await release.wait()
                yield {"type": "done"}

        session = StreamingSession([])
        app = StephenApp(session, cwd=tmp_path)
        async with app.run_test(size=(80, 24)) as pilot:
            await submit(pilot, "explain the home key")
            prompt = app.query_one(PromptInput)
            messages = app.query_one(MessageList)
            assert messages.max_scroll_y > 0 and prompt.running
            await submit(pilot, "  HoMe ")
            assert messages.scroll_y == 0 and not prompt.text
            await submit(pilot, " END ")
            assert messages.scroll_y == messages.max_scroll_y
            assert prompt.running and not prompt.queue and not session.interrupted
            assert [row.message_text for row in app.query(UserMessage)] == ["explain the home key"]
            assert prompt.history_store.read() == requests == ["explain the home key"]
            release.set()
            await pilot.pause()
            await submit(pilot, "home")
            assert messages.scroll_y == 0 and not prompt.running
            assert requests == ["explain the home key"]
    asyncio.run(run())


def test_help_and_prompt_commands_from_both_directories(tmp_path):
    async def run():
        project = tmp_path / "project"
        for root, name in [(project, "review"), (tmp_path, "ship")]:
            directory = root / ".stephen" / "commands"
            directory.mkdir(parents=True)
            (directory / f"{name}.md").write_text(f"/{name}: $ARGUMENTS", encoding="utf-8")
        session = MockAgentSession([{"type": "text_delta", "text": "reply"}, {"type": "done"}])
        session.send = Mock(wraps=session.send)
        app = StephenApp(session, cwd=project)
        async with app.run_test() as pilot:
            await submit(pilot, "/help")
            help_text = last_notice(app)
            for command in app.registry.all():
                assert command.name in help_text
            for key in ("Esc Esc", "Ctrl+C", "Ctrl+O", "Shift+Tab", "Ctrl+L"):
                assert key in help_text
            for name, source in [("/review", "project"), ("/ship", "user")]:
                app.query_one(PromptInput).set_value(name)
                await pilot.pause()
                assert app.query_one(CommandPalette).render().plain.count(f"({source})") == 1
            await submit(pilot, "/init")
            await submit(pilot, r"/review src\example\a.py")
            await submit(pilot, "/ship don't  rewrite")
            assert session.send.call_args_list == [
                call("为当前项目生成 STEPHEN.md"), call(r"/review: src\example\a.py"),
                call("/ship: don't  rewrite"),
            ]
            assert [msg.message_text for msg in app.query(AssistantMessage)] == ["reply"] * 3
    asyncio.run(run())


@pytest.mark.parametrize(("cost", "display"), [(None, "UNKNOWN"), (0.04, "$0.04")])
def test_cost_and_unavailable_capabilities(cost, display):
    async def run():
        session = MockAgentSession([{"type": "usage", "inputTokens": 21, "outputTokens": 8,
                                     "cost": cost}, {"type": "done"}])
        session.send = Mock(wraps=session.send)
        app = StephenApp(session)
        async with app.run_test() as pilot:
            await submit(pilot, "/cost")
            assert "尚未收到用量" in last_notice(app)
            await submit(pilot, "hello")
            await submit(pilot, "/cost")
            assert f"输入 21 tokens · 输出 8 tokens · 费用 {display}" in last_notice(app)
            for command, missing in [("/compact focus", "压缩"), ("/model", "模型列表"),
                                     ("/resume", "历史会话列表")]:
                await submit(pilot, command)
                assert "未提供" in last_notice(app) and missing in last_notice(app)
            session.send.assert_called_once_with("hello")
    asyncio.run(run())


def test_palette_selects_then_executes_and_exit_closes_app():
    async def run():
        app = StephenApp(MockAgentSession([]))
        async with app.run_test() as pilot:
            prompt = app.query_one(PromptInput)
            prompt.set_value("/mo")
            await pilot.press("down", "enter")
            assert prompt.text == "/model "
            await pilot.press("enter")
            assert "模型列表" in last_notice(app)
            await submit(pilot, "/exit")
            assert app._exit
    asyncio.run(run())


def test_theme_cycles_visible_accents_and_future_messages():
    async def run():
        app = StephenApp(MockAgentSession([{"type": "text_delta", "text": "reply"}, {"type": "done"}]))
        async with app.run_test() as pilot:
            await submit(pilot, "first")
            for name in ("Ember", "Mono", "Aurora"):
                await submit(pilot, "/theme")
                assert name in last_notice(app)
                assert app.query_one(WelcomeBanner).theme == THEMES[name]
                await submit(pilot, "again")
                for message in app.query(AssistantMessage):
                    prefix = next(message.render().columns[0].cells)
                    assert prefix.style == ("" if name == "Mono" else THEMES[name].accent)
    asyncio.run(run())


def test_mode_and_clear_only_change_view():
    async def run():
        session = MockAgentSession([{"type": "text_delta", "text": "reply"}, {"type": "done"}])
        session.send = Mock(wraps=session.send)
        app = StephenApp(session)
        async with app.run_test() as pilot:
            await submit(pilot, "before")
            for mode in ("auto-edit", "plan", "default"):
                await submit(pilot, "/mode")
                assert mode in app.query_one(StatusBar).render().plain
                assert "核心权限策略未改变" in last_notice(app)
            await pilot.press("ctrl+l")
            assert not app.query_one(WelcomeBanner).display
            await submit(pilot, "before clear")
            assert app.query(AssistantMessage)
            await submit(pilot, "/clear")
            assert app.query_one(WelcomeBanner).display
            assert len(app.query_one(MessageList).children) == 2  # Banner and clear notice
            assert "核心会话上下文仍保留" in last_notice(app)
            await submit(pilot, "after")
            assert session.send.call_args_list == [call("before"), call("before clear"), call("after")]
            assert app.query_one(AssistantMessage).message_text == "reply"
    asyncio.run(run())


def test_theme_colors_through_conversation_and_approval(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("COLORTERM", "truecolor")

    async def run():
        approve = asyncio.Event()

        class PausedMock(MockAgentSession):
            async def send(self, text):
                async for event in super().send(text):
                    if event["type"] == "permission_request":
                        await approve.wait()
                    yield event

        session = PausedMock([
            {"type": "text_delta", "text": "reply"},
            {"type": "tool_start", "id": "update", "name": "edit"},
            {"type": "tool_end", "id": "update", "ok": True, "output": "@@ -1 +1 @@\n-old\n+new"},
            {"type": "tool_start", "id": "fail", "name": "read"},
            {"type": "tool_end", "id": "fail", "ok": False},
            {"type": "permission_request", "id": "p", "tool": "edit"},
            {"type": "done"},
        ])
        app = StephenApp(session)
        async with app.run_test(size=(100, 45)) as pilot:
            def color_at(text, token):
                style = text.get_style_at_offset(app.console, text.plain.index(token))
                return style.color.name if style.color else None

            for name in ("Ember", "Mono", "Aurora"):
                await submit(pilot, "/theme")
                theme = THEMES[name]
                accent = theme.accent.lower() if name != "Mono" else None
                banner = app.query_one(WelcomeBanner).render()
                assert color_at(banner, "█") == (theme.stops[0].lower() if theme.stops else None)
                assert color_at(banner, "●") == accent
                prompt = app.query_one(PromptInput)
                prompt.set_value("/mo")
                await pilot.pause()
                palette = app.query_one(CommandPalette)
                assert palette.display and color_at(palette.render(), "❯") == accent
                selected = app.screen.get_style_at(palette.region.x, palette.region.y)
                unselected = app.screen.get_style_at(palette.region.x + 2, palette.region.y + 1)
                assert selected.color == (Color.parse(accent).rich_color if accent else unselected.color)
                await pilot.press("escape")
                prompt.set_value("!check")
                await pilot.pause()
                assert prompt.styles.border.top == ("round", Color.parse("ansi_yellow"))
                approve.clear()
                await submit(pilot, "review")
                assert color_at(app.query_one(Spinner).render(), "✻") == accent
                for assistant in app.query(AssistantMessage):
                    prefix = next(assistant.render().columns[0].cells)
                    assert color_at(prefix, "●") == accent
                for user in app.query(UserMessage):
                    assert color_at(user.render(), ">") is None
                assert color_at(app.query_one(StatusBar).render(), "default") is None
                await pilot.press("ctrl+o")
                for block in app.query(ToolCallBlock):
                    if block.status == "error":
                        assert color_at(block.render(), "✘") == "red"
                    else:
                        summary = block.render()
                        assert color_at(summary, "✔") == "green"
                        if block.expanded:
                            assert color_at(summary, "+new") == "green"
                            assert color_at(summary, "-old") == "red"
                assert app.query_one(MessageList).tool_blocks["update"].expanded
                approve.set()
                await pilot.pause()
                dialog = app.query_one(PermissionDialog)
                assert dialog.styles.border.top == ("round", Color.parse(accent or "ansi_default"))
                await pilot.press("down")
                assert color_at(dialog.render(), "❯") == accent
                assert color_at(dialog.render(), "1. Yes") is None
                row, line = next((y, line.text) for y, line in enumerate(app.screen._compositor.render_strips())
                                 if "❯" in line.text)
                column = line.index("❯")
                selected = app.screen.get_style_at(column, row)
                normal = app.screen.get_style_at(column + 2, row - 1)
                assert selected.color == (Color.parse(accent).rich_color if accent else normal.color)
                await pilot.press("enter")
    asyncio.run(run())


def test_banner_scrolls_with_messages_and_clear_restores_one_copy(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    async def run():
        reply = "\n\n".join(f"paragraph {n}" for n in range(30))
        session = MockAgentSession([{"type": "text_delta", "text": reply}, {"type": "done"}])
        app = StephenApp(session, version="7.8.9")
        async with app.run_test(size=(100, 25)) as pilot:
            history = app.query_one(MessageList)

            def screen_text():
                return "\n".join(line.text for line in app.screen._compositor.render_strips())

            async def wait_for_text(*expected):
                # A submitted command and a deferred scroll can finish on different frames.
                deadline = asyncio.get_running_loop().time() + 3
                while True:
                    frame = screen_text()
                    if all(text in frame for text in expected):
                        return frame
                    assert asyncio.get_running_loop().time() < deadline, (
                        f"Waiting for {expected!r}, scroll={history.scroll_y}/{history.max_scroll_y}\n{frame}"
                    )
                    await pilot.pause()

            assert screen_text().count("v7.8.9") == 1
            for _ in range(2):
                await submit(pilot, "long reply")
                bottom = await wait_for_text("paragraph 29")
                assert history.scroll_y > 0
                assert "v7.8.9" not in bottom
                history.scroll_home(animate=False)
                assert (await wait_for_text("v7.8.9")).count("v7.8.9") == 1
                history.scroll_end(animate=False)
                await wait_for_text("paragraph 29")
                await submit(pilot, "/clear")
                cleared = await wait_for_text("v7.8.9", "已清除画面")
                assert cleared.count("v7.8.9") == 1
                assert len(app.query(WelcomeBanner)) == 1
                assert not app.query(AssistantMessage) and not app.query(UserMessage)
                assert "paragraph" not in cleared
    asyncio.run(run())
