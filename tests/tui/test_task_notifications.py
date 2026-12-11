import asyncio
from pathlib import Path

import pytest

from stephen_tui.agent import MockAgentSession, SessionHistory
from stephen_tui.app import StephenApp
from stephen_tui.messages import AssistantMessage, MessageList
from stephen_tui.prompt_input import PromptInput
from stephen_tui.spinner import Spinner


class NotifyingSession(MockAgentSession):
    def __init__(self):
        super().__init__([])
        self.summaries = asyncio.Queue()
        self.listening = False

    async def task_notifications(self):
        self.listening = True
        try:
            while True:
                yield await self.summaries.get()
        finally:
            self.listening = False


@pytest.mark.parametrize("summary", ["执行成功。独立测试已通过。", "执行失败。请查看执行结果。"])
def test_completion_appears_while_editing_without_requesting_results(tmp_path, monkeypatch, summary):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    async def run():
        session = NotifyingSession()
        app = StephenApp(session)
        async with app.run_test(size=(80, 24)) as pilot:
            prompt = app.query_one(PromptInput)
            messages = app.query_one(MessageList)
            messages.add_user("\n".join(f"计划条目 {n}" for n in range(40)))
            await pilot.pause()
            assert messages.scroll_y == messages.max_scroll_y > 0
            prompt.set_value("正在写的下一条消息")
            session.summaries.put_nowait(summary)
            await pilot.pause()
            notice, = app.query(AssistantMessage)
            assert notice.message_text == summary and not notice.streaming
            assert summary in "\n".join(row.text for row in app.screen._compositor.render_strips())
            assert prompt.text == "正在写的下一条消息" and app.focused is prompt
            assert not prompt.running and not app.query(Spinner)
        assert not session.listening

    asyncio.run(run())


def test_completion_does_not_finish_or_consume_the_foreground_reply(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    async def run():
        session = NotifyingSession()
        release = asyncio.Event()

        async def reply(message):
            yield {"type": "text_delta", "text": "开始"}
            await release.wait()
            yield {"type": "text_delta", "text": "结束"}
            yield {"type": "done"}

        session.send = reply
        app = StephenApp(session)
        async with app.run_test() as pilot:
            prompt = app.query_one(PromptInput)
            prompt.set_value("继续聊天")
            await pilot.press("enter")
            try:
                prompt.set_value("草稿")
                session.summaries.put_nowait("上一项任务执行成功")
                await pilot.pause()
                first, notice = app.query(AssistantMessage)
                assert first.message_text == "开始" and first.streaming
                assert notice.message_text == "上一项任务执行成功" and not notice.streaming
                assert prompt.running and app.query(Spinner)
                assert app.focused is prompt and prompt.text == "草稿"
            finally:
                release.set()
                await pilot.pause()
            assert first.message_text == "开始结束" and not first.streaming
            assert notice.message_text == "上一项任务执行成功" and not prompt.running

    asyncio.run(run())


def test_pending_summary_follows_its_conversation_through_resume(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    async def run():
        original, other = NotifyingSession(), NotifyingSession()
        original.history = SessionHistory("local", lambda: {"other": "other"}, lambda *_: (other, ()))
        other.history = SessionHistory("local", lambda: {"original": "original"}, lambda *_: (original, ()))
        app = StephenApp(original)
        async with app.run_test() as pilot:
            async def resume():
                app.query_one(PromptInput).set_value("/resume")
                await pilot.press("enter", "enter", "enter")
                await pilot.pause()

            await resume()
            assert app.session is other and other.listening and not original.listening
            original.summaries.put_nowait("原会话执行完成")
            await pilot.pause()
            assert not app.query(AssistantMessage)
            await resume()
            assert app.session is original and original.listening and not other.listening
            assert [m.message_text for m in app.query(AssistantMessage)] == ["原会话执行完成"]

    asyncio.run(run())
