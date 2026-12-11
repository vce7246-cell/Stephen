import asyncio
import json
import threading
from pathlib import Path

import pytest

from stephen_tui.agent import MockAgentSession
from stephen_tui.app import StephenApp
from stephen_tui.banner import WelcomeBanner
from stephen_tui.model_picker import ModelPicker
from stephen_tui.prompt_input import PromptInput


def test_model_and_effort_selection(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    fixture = tmp_path / "models.json"
    fixture.write_text(json.dumps({"events": [], "replyModels": ["plain", "reasoner"],
                                   "reasoningEfforts": {"reasoner": ["low", "high"]}}))
    session = MockAgentSession(fixture)
    models = session.reply_models
    app = StephenApp(session, cwd=tmp_path)

    async def run():
        async with app.run_test(size=(40, 32)) as pilot:
            prompt = app.query_one(PromptInput)
            banner = app.query_one(WelcomeBanner)

            async def open_picker():
                prompt.set_value("/model")
                await pilot.press("enter")
                async with asyncio.timeout(3):
                    while not isinstance(app.focused, ModelPicker):
                        await pilot.pause()
                assert app.focused is app.query_one(ModelPicker)

            def selected():
                return models.current, models.effort, banner.model

            await open_picker()
            await pilot.press("down", "enter")
            assert "思考强度 · reasoner\n❯ 模型默认\n  low\n  high" in app.focused.render().plain
            await pilot.press("down", "escape")
            assert "❯ reasoner" in app.focused.render().plain
            await pilot.press("escape")
            assert app.focused is prompt and selected() == ("plain", None, "plain")

            await open_picker()
            await pilot.press("down", "enter", "down", "down", "enter")
            assert selected() == ("reasoner", "high", "reasoner")
            assert MockAgentSession(fixture).reply_models.effort is None
            await open_picker()
            await pilot.press("enter")
            assert "❯ high（当前）" in app.focused.render().plain
            await pilot.press("down", "enter")
            assert selected() == ("reasoner", None, "reasoner")

            await open_picker()
            await pilot.press("enter")
            with monkeypatch.context() as patch:
                patch.setattr(models, "available", lambda: ("plain",))
                await pilot.press("down", "enter")
                assert selected() == ("reasoner", None, "reasoner") and app.focused is prompt
                async with asyncio.timeout(3):
                    while "所选回复路由已不可用" not in "\n".join(
                            line.text for line in app.screen._compositor.render_strips()):
                        await pilot.pause()

            with pytest.raises(ValueError, match="不支持"):
                models.select("plain", "high")
            assert selected() == ("reasoner", None, "reasoner")
            await open_picker()
            await pilot.press("up", "enter")
            assert selected() == ("plain", None, "plain") and app.focused is prompt

    asyncio.run(run())


def test_catalog_lookup_allows_other_ui_work(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    session = MockAgentSession("fixtures/basic.json")
    app = StephenApp(session, cwd=tmp_path)
    started, finished = threading.Event(), threading.Event()

    def available():
        started.set()
        assert finished.wait(timeout=3)
        return ("default-model",)

    monkeypatch.setattr(session.reply_models, "available", available)

    async def run():
        async with app.run_test() as pilot:
            app.query_one(PromptInput).set_value("/model")
            await pilot.press("enter")
            try:
                assert await asyncio.to_thread(started.wait, 3)
                assert not app.query(ModelPicker)
            finally:
                finished.set()
            async def wait_for_focus():
                while not isinstance(app.focused, ModelPicker):
                    await pilot.pause()
            await asyncio.wait_for(wait_for_focus(), 3)
            assert app.focused is app.query_one(ModelPicker)
            await pilot.press("escape")

    asyncio.run(run())
