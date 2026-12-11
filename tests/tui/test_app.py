import asyncio
import json
from time import perf_counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from textual import events
from textual.color import Color

from stephen_tui.agent import MockAgentSession
from stephen_tui.app import StephenApp
from stephen_tui.banner import WelcomeBanner
from stephen_tui.commands import CommandPalette
from stephen_tui.messages import AssistantMessage, MessageList, UserMessage
from stephen_tui.permission import PermissionDialog
from stephen_tui.prompt_input import PromptInput
from stephen_tui.spinner import Spinner
from stephen_tui.status import StatusBar
from stephen_tui.tools import ToolCallBlock

@pytest.fixture(autouse=True)
def isolated_history(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)


def test_long_plan_followed_by_approval_stays_visible():
    async def run():
        plan = "\n\n".join(f"计划条目 {n}" for n in range(30))
        receipt = "计划已批准，请创建任务并预览执行。"
        responses = {"查看当前计划": plan, "批准计划": receipt, "查看执行状态": "暂无执行记录。"}
        session = MockAgentSession([])

        async def replies(message):
            await asyncio.sleep(.08)  # Let the spinner change the viewport before the reply.
            yield {"type": "text_delta", "text": responses[message]}
            yield {"type": "done"}

        session.send = replies
        app = StephenApp(session)
        async with app.run_test(size=(100, 24)) as pilot:
            history = app.query_one(MessageList)

            async def submit(message, expected):
                app.query_one(PromptInput).set_value(message)
                await pilot.press("enter")
                async with asyncio.timeout(3):
                    while expected not in "\n".join(row.text for row in app.screen._compositor.render_strips()):
                        await pilot.pause()

            await submit("查看当前计划", "计划条目 29")
            assert history.scroll_y == history.max_scroll_y > 0
            await submit("批准计划", receipt)
            history.scroll_home(animate=False)
            await pilot.pause()
            assert history.scroll_y == 0
            await submit("查看执行状态", "暂无执行记录。")
            assert history.scroll_y == history.max_scroll_y

    asyncio.run(run())


@pytest.mark.parametrize(("keys", "first_line"), [
    (["shift+enter"], "a"),
    (["backslash", "enter"], "a"),
    (["backslash", "shift+enter"], "a\\"),
])
def test_newline_edits_at_cursor_without_submitting(tmp_path, keys, first_line):
    async def run():
        session = MockAgentSession([])
        session.send = Mock(wraps=session.send)
        app = StephenApp(session)
        async with app.run_test() as pilot:
            prompt = app.query_one(PromptInput)
            await pilot.press("a", "b", "left", *keys)
            assert prompt.text == first_line + "\nb"
            assert prompt.cursor_location == (1, 0)
            session.send.assert_not_called()
            assert not (tmp_path / ".stephen" / "history.jsonl").exists()
            await pilot.press("x", "enter")
            session.send.assert_called_once_with(first_line + "\nxb")
    asyncio.run(run())


def test_history_navigation_after_app_restart(tmp_path):
    async def run():
        session = MockAgentSession([])
        session.send = Mock(wraps=session.send)
        async with StephenApp(session).run_test() as pilot:
            await pilot.press("a", "enter", "b", "shift+enter", "c", "backslash", "enter")
            session.send.assert_called_once_with("a")
            assert pilot.app.query_one(PromptInput).cursor_location == (2, 0)
            await pilot.press("enter")
            assert session.send.call_args_list == [call("a"), call("b\nc\n")]
        history = tmp_path / ".stephen" / "history.jsonl"
        records = history.read_text(encoding="utf-8").splitlines()
        assert [json.loads(line)["text"] for line in records] == ["a", "b\nc\n"]

        restarted = MockAgentSession([])
        restarted.send = Mock(wraps=restarted.send)
        app = StephenApp(restarted)
        async with app.run_test() as pilot:
            prompt = app.query_one(PromptInput)
            await pilot.press("down")
            assert prompt.text == ""
            await pilot.press("up")
            assert prompt.text == "b\nc\n"
            # First and last logical lines both route either arrow to history.
            for row in (0, 2):
                prompt.move_cursor((row, 0))
                await pilot.press("up")
                assert prompt.text == "a"
                await pilot.press("down")
                assert prompt.text == "b\nc\n"
                prompt.move_cursor((row, 0))
                await pilot.press("down")
                assert prompt.text == ""
                await pilot.press("up")
            # The middle line keeps the editor's normal vertical movement.
            for key, target_row in [("up", 0), ("down", 2)]:
                prompt.move_cursor((1, 0))
                await pilot.press(key)
                assert prompt.cursor_location == (target_row, 0)
                assert prompt.text == "b\nc\n"
            restarted.send.assert_not_called()
        assert history.read_text(encoding="utf-8").splitlines() == records
    asyncio.run(run())


@pytest.mark.parametrize("accept_key", ["enter", "tab"])
def test_file_menu_navigation_and_acceptance(tmp_path, monkeypatch, accept_key):
    project = tmp_path / "project"
    src = project / "src"
    src.mkdir(parents=True)
    (project / ".gitignore").write_text("*.tmp\nbuild/\n/root-ab.py\n", encoding="utf-8")
    (src / ".gitignore").write_text("local-*\n!local-ab.py\n", encoding="utf-8")
    (src / "build").mkdir()
    for name in ["src/AlphaBeta.py", "src/local-ab.py", "src/local-ab.txt", "src/ab.tmp",
                 "src/build/ab.py", "root-ab.py", "src/root-ab.py", "src/ba.py"]:
        (project / name).touch()
    monkeypatch.chdir(tmp_path)

    async def run():
        session = MockAgentSession([{"type": "done"}])
        session.send = Mock(wraps=session.send)
        app = StephenApp(session, cwd=project)
        async with app.run_test() as pilot:
            prompt = app.query_one(PromptInput)
            palette = app.query_one(CommandPalette)
            prompt.history_items.append("previous draft")
            await pilot.press("@", "a", "b")
            assert palette.display
            assert palette.file_items == ["src/AlphaBeta.py", "src/local-ab.py", "src/root-ab.py"]
            for key, selected in [("down", "src/local-ab.py"), ("up", "src/AlphaBeta.py"),
                                  ("down", "src/local-ab.py")]:
                await pilot.press(key)
                line = palette.render_line(palette.selected_index).text
                assert line.startswith(f"❯ @{selected}")
                assert prompt.text == "@ab"
            await pilot.press(accept_key)
            assert prompt.text == "@src/local-ab.py" and not palette.display
            assert app.focused is prompt
            session.send.assert_not_called()
            await pilot.press("space", "x")
            assert not palette.display
            await pilot.press("enter")
            session.send.assert_called_once_with("@src/local-ab.py x")
    asyncio.run(run())


def test_file_menu_exact_match_and_escape(tmp_path):
    (tmp_path / "a.py").touch()

    async def run():
        session = MockAgentSession([])
        session.send = Mock(wraps=session.send)
        session.interrupt = Mock(wraps=session.interrupt)
        app = StephenApp(session, cwd=tmp_path)
        async with app.run_test() as pilot:
            prompt = app.query_one(PromptInput)
            palette = app.query_one(CommandPalette)
            await pilot.press(*"@a.py", "enter")
            assert prompt.text == "@a.py" and not palette.display
            session.send.assert_not_called()
            await pilot.press("backspace")
            assert palette.display
            await pilot.press("escape")
            assert prompt.text == "@a.p" and not palette.display
            session.interrupt.assert_not_called()
            session.send.assert_not_called()
    asyncio.run(run())


def test_unified_app_composes_all_requested_components():
    app = StephenApp(MockAgentSession([]))
    widgets = list(app.compose())
    assert isinstance(widgets[0], MessageList)
    assert widgets[1].id == "queued-message"
    assert isinstance(widgets[2], PromptInput)
    assert isinstance(widgets[3], CommandPalette)
    assert isinstance(widgets[4], StatusBar)


def test_unified_app_mounts_components_inline():
    async def run():
        application = StephenApp(MockAgentSession([]))
        async with application.run_test() as pilot:
            assert isinstance(pilot.app.query_one(WelcomeBanner), WelcomeBanner)
            assert isinstance(pilot.app.query_one(MessageList), MessageList)
            assert isinstance(pilot.app.query_one(CommandPalette), CommandPalette)
            assert isinstance(pilot.app.query_one(PromptInput), PromptInput)
            assert isinstance(pilot.app.query_one(StatusBar), StatusBar)
    asyncio.run(run())


@pytest.mark.parametrize("ending", ["done", "error", "escape"])
def test_generation_spinner_lifecycle(ending, monkeypatch):
    async def run():
        now = Mock(return_value=100.0)
        monkeypatch.setattr("stephen_tui.spinner.time", SimpleNamespace(monotonic=now))
        allow_delta = asyncio.Event()
        allow_terminal = asyncio.Event()
        allow_close = asyncio.Event()

        class PausedSession(MockAgentSession):
            async def send(self, text):
                async for event in super().send(text):
                    if event["type"] == "text_delta":
                        await allow_delta.wait()
                    else:
                        await allow_terminal.wait()
                    yield event
                await allow_close.wait()

        terminal = {"type": "error", "message": "failed"} if ending == "error" else {"type": "done"}
        session = PausedSession([{"type": "text_delta", "text": "partial"}, terminal])
        app = StephenApp(session)
        async with app.run_test(size=(80, 30)) as pilot:
            prompt = app.query_one(PromptInput)
            assert not app.query(Spinner)
            prompt.set_value("hello")
            await pilot.press("enter")
            try:
                spinner = app.query_one(Spinner)
                assert app.query_one(MessageList).region.bottom <= spinner.region.y
                assert spinner.region.bottom <= prompt.region.y
                line = spinner.render_line(0).text.strip()
                assert line == f"✻ {spinner.verbs[spinner.verb_index]}… (0s · esc to interrupt)"
                if ending == "done":
                    now.return_value = 101.0
                    await pilot.pause(1.1)
                    assert "(1s · esc to interrupt)" in spinner.render_line(0).text
                allow_delta.set()
                await pilot.pause()
                assert app.query_one(AssistantMessage).message_text == "partial"
                assert app.query_one(Spinner) is spinner
                if ending == "escape":
                    await pilot.press("escape")
                    assert session.interrupted
                else:
                    allow_terminal.set()
                    await pilot.pause()
                    if ending == "error":
                        assert list(app.query(AssistantMessage))[-1].message_text == "failed"
                # Textual detaches the widget on a later message-pump turn.
                # The stream must still be open when the indicator disappears.
                async with asyncio.timeout(2):
                    while app.query(Spinner):
                        await pilot.pause(0.01)
            finally:
                allow_delta.set()
                allow_terminal.set()
                allow_close.set()
                await pilot.pause()
            assert not prompt.running and not app.query(Spinner)
    asyncio.run(run())


def test_unified_app_routes_mock_session_events():
    async def run():
        application = StephenApp(MockAgentSession([
            {"type": "text_delta", "text": "mock reply"},
            {"type": "done"},
        ]))
        async with application.run_test() as pilot:
            prompt = pilot.app.query_one(PromptInput)
            prompt.set_value("hello")
            prompt.submit()
            await pilot.pause(0.05)
            message_list = pilot.app.query_one(MessageList)
            assert len(message_list.query(UserMessage)) == 1
            assert len(message_list.query(AssistantMessage)) == 1
    asyncio.run(run())


def test_ctrl_c_clears_then_exits():
    async def run():
        app = StephenApp(MockAgentSession([]))
        app.exit = Mock(wraps=app.exit)
        async with app.run_test() as pilot:
            prompt = app.query_one(PromptInput)
            prompt.set_value("draft")
            await pilot.press("ctrl+c")
            assert prompt.text == ""
            app.exit.assert_not_called()
            await pilot.press("ctrl+c")
            app.exit.assert_called_once_with()
    asyncio.run(run())


def test_ctrl_l_clears_transcript_and_preserves_session():
    async def run():
        session = MockAgentSession([{"type": "text_delta", "text": "reply"}, {"type": "done"}])
        session.send = Mock(wraps=session.send)
        app = StephenApp(session)
        async with app.run_test() as pilot:
            prompt = app.query_one(PromptInput)
            prompt.set_value("first")
            await pilot.press("enter")
            assert app.query(AssistantMessage)
            prompt.set_value("second")
            await pilot.press("ctrl+l")
            assert list(app.query_one(MessageList).children) == [app.query_one(WelcomeBanner)]
            assert not app.query_one(WelcomeBanner).display
            assert prompt.text == "second"
            assert prompt.history_items == ["first"]
            await pilot.press("enter")
            assert session.send.call_args_list == [call("first"), call("second")]
            assert [msg.message_text for msg in app.query(UserMessage)] == ["second"]
            assert app.query_one(AssistantMessage).message_text == "reply"
    asyncio.run(run())


@pytest.mark.parametrize(("keys", "decision"), [
    (["1"], "allow"), (["2"], "allow_always"), (["3"], "deny"),
    (["down", "enter"], "allow_always"), (["escape"], "deny"),
])
def test_permission_keys_reply_to_session(keys, decision):
    async def run():
        session = MockAgentSession([
            {"type": "permission_request", "id": "p7", "tool": "read", "detail": "file"},
            {"type": "text_delta", "text": "resumed"}, {"type": "done"},
        ])
        session.respond_permission = Mock(wraps=session.respond_permission)
        app = StephenApp(session)
        async with app.run_test() as pilot:
            prompt = app.query_one(PromptInput)
            prompt.set_value("read")
            await pilot.press("enter")
            assert app.focused is app.query_one(PermissionDialog)
            assert not app.query_one(Spinner).display
            assert not app.query(AssistantMessage)
            await pilot.press(*keys)
            session.respond_permission.assert_called_once_with("p7", decision)
            assert not app.query(PermissionDialog)
            assert app.focused is prompt
            assert app.query_one(AssistantMessage).message_text == "resumed"
            assert not app.query(Spinner)
    asyncio.run(run())


@pytest.mark.parametrize("lines", [10, 11])
@pytest.mark.parametrize("source", ["terminal", "editor"])
def test_paste_at_cursor_is_expanded_on_submit(lines, source):
    async def run():
        session = MockAgentSession([{"type": "done"}])
        session.send = Mock(wraps=session.send)
        app = StephenApp(session)
        async with app.run_test() as pilot:
            prompt = app.query_one(PromptInput)
            assert app.focused is prompt
            await pilot.press("a", "b", "left")
            payload = "\n".join(f"第{n}行" for n in range(lines))
            if source == "terminal":
                app.post_message(events.Paste(payload))
            else:
                app.copy_to_clipboard(payload)
                await pilot.press("ctrl+v")
            await pilot.pause()
            shown = payload if lines == 10 else "[Pasted text #1 +10 lines]"
            assert prompt.text == f"a{shown}b"
            await pilot.press("x", "enter")
            expected = f"a{payload}xb"
            session.send.assert_called_once_with(expected)
            assert app.query_one(UserMessage).message_text == expected
    asyncio.run(run())


def test_bash_prefix_changes_focused_prompt_border():
    async def run():
        app = StephenApp(MockAgentSession([]))
        async with app.run_test() as pilot:
            prompt = app.query_one(PromptInput)
            normal = prompt.styles.border
            await pilot.press("a", "!")
            assert prompt.styles.border == normal
            await pilot.press("home", "delete")
            assert prompt.text == "!"
            assert all(edge == ("round", Color.parse("ansi_yellow")) for edge in prompt.styles.border)
            await pilot.press("delete")
            assert prompt.styles.border == normal
    asyncio.run(run())


def test_queued_turns_sent_and_displayed_once_in_order():
    async def run():
        release = asyncio.Event()
        release_second = asyncio.Event()
        session = MockAgentSession([{"type": "done"}])
        replay = session.send

        async def send(text):
            if text == "one":
                await release.wait()
            if text == "two":
                await release_second.wait()
            async for event in replay(text):
                yield event

        session.send = Mock(side_effect=send)
        app = StephenApp(session)
        async with app.run_test() as pilot:
            prompt = app.query_one(PromptInput)
            hint = app.query_one("#queued-message")
            assert not hint.display
            for text in ("one", "two", "three"):
                await pilot.press(*text)
                await pilot.press("enter")
            session.send.assert_called_once_with("one")
            assert list(prompt.queue) == ["two", "three"]
            assert hint.display and hint.region.bottom == prompt.region.y
            assert hint.render_line(0).text.strip() == "queued: two"
            release.set()
            await pilot.pause()
            assert hint.render_line(0).text.strip() == "queued: three"
            release_second.set()
            await pilot.pause()
            assert session.send.call_args_list == [call("one"), call("two"), call("three")]
            assert [msg.message_text for msg in app.query(UserMessage)] == ["one", "two", "three"]
            assert not prompt.running
            assert not hint.display and not prompt.queue
    asyncio.run(run())


@pytest.mark.parametrize("approval", [False, True], ids=["prompt", "dialog"])
def test_global_tool_and_mode_keys_preserve_focus(approval):
    async def run():
        events = [
            {"type": "tool_start", "id": "t1", "name": "read"},
            {"type": "tool_end", "id": "t1", "ok": True, "output": "file contents"},
        ]
        if approval:
            events.append({"type": "permission_request", "id": "p1", "tool": "write"})
        session = MockAgentSession([*events, {"type": "done"}])
        app = StephenApp(session)
        async with app.run_test() as pilot:
            prompt = app.query_one(PromptInput)
            prompt.set_value("inspect")
            await pilot.press("enter")
            focus = app.query_one(PermissionDialog) if approval else prompt
            assert app.focused is focus
            block = app.query_one(ToolCallBlock)
            for expanded in (True, False):
                await pilot.press("ctrl+o")
                assert ("file contents" in block.render().plain) == expanded
                assert app.focused is focus
            for mode in ("auto-edit", "plan", "default"):
                await pilot.press("shift+tab")
                assert app.query_one(StatusBar).render().plain.startswith(mode)
                assert app.focused is focus
            assert not session.permission_responses
            if approval:
                await pilot.press("escape", "escape")
                assert session.permission_responses == {"p1": "deny"}
                assert not session.interrupted and prompt.text == ""
                assert app.focused is prompt
    asyncio.run(run())


@pytest.mark.parametrize("query", ["/mo", "@mo"])
def test_escape_closes_completion_before_interrupt_and_can_restore_for_edit(tmp_path, query):
    async def run():
        session = MockAgentSession([{"type": "done"}])
        release = asyncio.Event()
        replay = session.send

        async def send(text):
            if text == "previous":
                await release.wait()
            async for event in replay(text):
                yield event

        session.interrupt = Mock(wraps=session.interrupt)
        session.send = Mock(side_effect=send)
        (tmp_path / "model.py").touch()
        app = StephenApp(session, cwd=tmp_path)
        async with app.run_test() as pilot:
            prompt = app.query_one(PromptInput)
            prompt.set_value("previous")
            await pilot.press("enter")
            prompt.set_value(query)
            await pilot.pause()
            assert app.query_one(CommandPalette).display and prompt.running
            await pilot.press("escape")
            assert not app.query_one(CommandPalette).display
            assert prompt.text == query and not prompt.queue
            session.interrupt.assert_not_called()
            await pilot.press("escape")
            session.interrupt.assert_called_once_with()
            release.set()
            await pilot.press("escape")
            assert prompt.text == "previous"
            await pilot.press("end", "x", "enter")
            assert session.send.call_args_list == [call("previous"), call("previousx")]
    asyncio.run(run())


def test_clear_and_double_ctrl_c_while_approval_is_pending():
    async def run():
        session = MockAgentSession([{"type": "permission_request", "id": "p1", "tool": "write"}])
        app = StephenApp(session)
        app.exit = Mock(wraps=app.exit)
        async with app.run_test() as pilot:
            prompt = app.query_one(PromptInput)
            prompt.set_value("request")
            await pilot.press("enter")
            dialog = app.query_one(PermissionDialog)
            prompt.set_value("draft")
            await pilot.press("ctrl+l")
            assert list(app.query_one(MessageList).children) == [app.query_one(WelcomeBanner)]
            assert app.focused is dialog and prompt.text == "draft"
            assert app.session is session
            await pilot.press("ctrl+c")
            assert app.focused is dialog and prompt.text == ""
            app.exit.assert_not_called()
            await pilot.press("ctrl+c")
            app.exit.assert_called_once_with()
            assert not session.permission_responses
    asyncio.run(run())



def test_resize_reflows_before_banner_is_shown_again(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")

    async def run():
        app = StephenApp(MockAgentSession([]))
        async with app.run_test(size=(100, 40)) as pilot:
            banner = app.query_one(WelcomeBanner)
            prompt = app.query_one(PromptInput)
            previous = "full"
            for width, height, variant in [(40, 30, "minimal"), (60, 30, "compact"),
                                           (100, 19, "minimal"), (100, 40, "full")]:
                await pilot.resize_terminal(width, height)
                await pilot.pause()
                assert prompt.region.width == width
                assert banner.variant == previous
                status = app.query_one(StatusBar).render_line(0).text
                assert ("(shift+tab)" in status) == (width >= 50)
                prompt.set_value("/clear")
                await pilot.press("enter")
                assert banner.display and banner.variant == variant
                previous = variant
    asyncio.run(run())


def test_stream_repaints_only_active_message_and_flushes_tail(monkeypatch):
    async def run():
        loop = asyncio.get_running_loop()
        paused = asyncio.Event()
        finish = asyncio.Event()

        class StreamingMock(MockAgentSession):
            async def send(self, text):
                if text == "first":
                    yield {"type": "text_delta", "text": "old answer " * 8}
                else:
                    end = loop.time() + 1
                    while loop.time() < end:
                        yield {"type": "text_delta", "text": "x"}
                        await asyncio.sleep(.006)
                    yield {"type": "text_delta", "text": "\n\nlast visible line"}
                    paused.set()
                    await finish.wait()
                yield {"type": "done"}

        paints = []
        renders = []

        def record_paints(widget_class):
            paint = widget_class._render_content
            render = widget_class.render

            def record_render(widget):
                renders.append(widget)
                return render(widget)

            def record(widget):
                paint(widget)
                lines = tuple(line.text.rstrip() for line in widget._render_cache.lines)
                paints.append((widget, perf_counter(), lines))

            monkeypatch.setattr(widget_class, "_render_content", record)
            monkeypatch.setattr(widget_class, "render", record_render)

        record_paints(UserMessage)
        record_paints(AssistantMessage)
        app = StephenApp(StreamingMock([]))
        async with app.run_test(size=(160, 40)) as pilot:
            prompt = app.query_one(PromptInput)
            prompt.set_value("first")
            await pilot.press("enter")
            await pilot.pause()
            history = [app.query_one(UserMessage), app.query_one(AssistantMessage)]
            paints.clear()
            renders.clear()
            prompt.set_value("second")
            await pilot.press("enter")
            await asyncio.wait_for(paused.wait(), timeout=5)
            await pilot.pause(.15)
            active = app.query_one(MessageList).current_assistant
            try:
                frames = [(time, lines) for widget, time, lines in paints if widget is active]
                assert frames and any("last visible line" in line for line in frames[-1][1])
                changed = [t for i, (t, lines) in enumerate(frames)
                           if not i or lines != frames[i - 1][1]]
                elapsed = changed[-1] - changed[0]
                print(f"{len(changed)} content frames in {elapsed:.3f}s; "
                      f"{(len(changed) - 1) / elapsed:.1f} fps")
                # Count changed content frames, allowing for Windows timer granularity.
                assert 15 * elapsed <= len(changed) - 1 <= 33 * elapsed + 1
                assert not any(widget in history for widget, _, _ in paints)
            finally:
                finish.set()
            await pilot.pause()
            assert not active.streaming
            assert not any(widget in history for widget, _, _ in paints)
            assert not any(widget in history for widget in renders)
            height = history[1].region.height
            await pilot.resize_terminal(40, 40)
            await pilot.pause()
            assert history[1].region.height > height
    asyncio.run(run())
