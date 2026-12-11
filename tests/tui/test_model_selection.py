import asyncio
from contextlib import closing
import json
from pathlib import Path
import sys
import threading

import pytest

from runtime.cli.tui_session import open_real_session
from runtime.conversation.model_settings import load_model_settings
from runtime.conversation.wecom_dev import model_client, planner_fallback_client
from runtime.database.connection import connect, init_db
from runtime.harness.provider_access import route_key
from runtime.harness.response_access import PersonalPrimaryAccess, PersonalResponseAccess
from stephen_tui.agent import MockAgentSession
from stephen_tui import cli
from stephen_tui.app import StephenApp
from stephen_tui.banner import WelcomeBanner
from stephen_tui.model_picker import ModelPicker
from stephen_tui.prompt_input import PromptInput


def test_mock_model_picker(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    file = tmp_path / "models.json"
    file.write_text(json.dumps({"events": [], "replyModels": ["first", "second"]}))
    session = MockAgentSession(file)
    monkeypatch.setattr(cli, "MockAgentSession", lambda _fixture: session)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    async def run(app):
        async with app.run_test(size=(100, 40)) as pilot:
            prompt = app.query_one(PromptInput)
            def screen():
                return "\n".join(line.text for line in app.screen._compositor.render_strips())

            async def wait_for_text(text):
                async def visible():
                    while text not in screen():
                        await pilot.pause()
                await asyncio.wait_for(visible(), timeout=3)

            async def open_picker():
                prompt.set_value("/model")
                await pilot.press("enter")
                await pilot.pause()
                assert app.focused is app.query_one(ModelPicker)

            await open_picker()
            assert "❯ first（当前）" in screen()
            picker = app.query_one(ModelPicker)
            def frame():
                return "\n".join(picker.render_line(y).text.rstrip() for y in range(picker.size.height))
            initial = frame()
            await pilot.press("down")
            assert "❯ second" in screen() and session.reply_models.current == "first"
            snapshot = Path(__file__).with_name("snapshots") / "ModelPicker.txt"
            assert f"[opened]\n{initial}\n\n[moved]\n{frame()}\n" == snapshot.read_text(encoding="utf-8")
            await pilot.press("escape")
            assert not app.query(ModelPicker) and app.focused is prompt
            assert app.query_one(WelcomeBanner).model == "first"
            await open_picker()
            await pilot.press("down", "up", "down", "enter")
            await wait_for_text("当前回复模型：second")
            assert app.query_one(WelcomeBanner).model == session.reply_models.current == "second"
            await open_picker()
            assert "❯ second（当前）" in screen()
            await pilot.press("up")
            monkeypatch.setattr(session.reply_models, "available", lambda: ("second",))
            await pilot.press("enter")
            await wait_for_text("所选回复路由已不可用")
            assert app.query_one(WelcomeBanner).model == session.reply_models.current == "second"
            monkeypatch.setattr(session.reply_models, "available", lambda: ())
            prompt.set_value("/model")
            await pilot.press("enter")
            await wait_for_text("没有已配置且获准的回复模型")
            assert not app.query(ModelPicker)
    monkeypatch.setattr(StephenApp, "run", lambda app, **kwargs: asyncio.run(run(app)))
    assert cli.main(["--mock", "--banner", "off"]) == 0


def test_real_sessions_dispatch_only_on_their_current_authorized_route(tmp_path, monkeypatch):
    from runtime.cli import tui_session
    from runtime.harness.llm_client import LLMClient

    db_file = tmp_path / "db"
    binding = tmp_path / "binding.json"
    binding.write_text('{"windows_sid":"S-1-5-21","user_ref":"local"}')
    monkeypatch.setattr(tui_session, "windows_sid", lambda: "S-1-5-21")
    monkeypatch.setattr(tui_session, "discover_gpt_models", lambda *_: {})
    env = tmp_path / "models.env"
    settings = dict(PLANNER_MODEL="planner", RESPONSE_MODEL="reply",
                    STEPHEN_PRIMARY_ENDPOINT="http://localhost/v1/chat/completions",
                    STEPHEN_PRIMARY_API_KEY="test", STEPHEN_FALLBACK_PROVIDER_ID="alternate",
                    STEPHEN_FALLBACK_MODEL="reply", STEPHEN_FALLBACK_APPROVAL="personal-context",
                    STEPHEN_FALLBACK_ENDPOINT="https://example.invalid/v1/chat/completions",
                    STEPHEN_FALLBACK_API_KEY="test-alternate")
    for key in settings:
        monkeypatch.delenv(key, raising=False)
    config_text = "\n".join(f"{k}={v}" for k, v in settings.items())
    env.write_text(config_text)
    values = load_model_settings(env)
    primary = model_client("reply", settings=values)
    alternate = planner_fallback_client(primary, settings=values)
    calls = []

    def complete(client, request):
        calls.append((route_key(client), client.model_id))
        return json.dumps({"response": "ok"})

    monkeypatch.setattr(LLMClient, "complete_response", complete)
    with closing(connect(db_file)) as db:
        init_db(db)
        primary_grant = PersonalPrimaryAccess(db)
        alt_grant = PersonalResponseAccess(db)

        def grant(access, client):
            key = route_key(client)
            assert access.confirm("local", key, access.preview("local", key))

        grant(primary_grant, primary)
        with open_real_session(db_file, binding, env) as first, open_real_session(db_file, binding, env) as other:
            models = first.reply_models
            primary_id = models.current
            assert models.available() == (primary_id,)
            with pytest.raises(ValueError):
                models.select("alternate/reply")
            grant(alt_grant, alternate)
            assert models.available() == (primary_id, "alternate/reply")
            models.select("alternate/reply")
            assert other.reply_models.current == primary_id

            async def turn(session):
                return [event async for event in session.send("hello")]

            entered, release = threading.Event(), threading.Event()
            interactive = first.gateway.interactive
            def delayed(*args):
                entered.set()
                assert release.wait(5)
                return interactive(*args)
            monkeypatch.setattr(first.gateway, "interactive", delayed)

            async def change_during_turn():
                task = asyncio.create_task(turn(first))
                try:
                    assert await asyncio.to_thread(entered.wait, 5)
                    models.select(primary_id)
                finally:
                    release.set()
                return await task

            assert asyncio.run(change_during_turn())[-1]["type"] == "done"
            assert asyncio.run(turn(other))[-1]["type"] == "done"
            assert calls == [(route_key(alternate), "reply"), (route_key(primary), "reply")]
            models.select("alternate/reply")
            assert alt_grant.default("local", route_key(alternate)) == "primary"
            alt_grant.disable("local")
            assert models.available() == (primary_id,)
            assert asyncio.run(turn(first))[-1]["type"] == "error"
            assert len(calls) == 2
        assert env.read_text() == config_text
