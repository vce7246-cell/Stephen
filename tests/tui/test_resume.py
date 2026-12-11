import asyncio
from contextlib import closing
import json
from pathlib import Path
import sys

import pytest

from runtime.cli import tui_session
from runtime.conversation.model_settings import load_model_settings
from runtime.conversation.wecom_dev import model_client, planner_fallback_client
from runtime.database.connection import connect, init_db
from runtime.harness.llm_client import LLMClient
from runtime.harness.provider_access import route_key
from runtime.harness.response_access import PersonalPrimaryAccess, PersonalResponseAccess
from stephen_tui import cli
from stephen_tui.agent import MockAgentSession
from stephen_tui.app import StephenApp
from stephen_tui.model_picker import ModelPicker
from stephen_tui.prompt_input import PromptInput


@pytest.mark.parametrize("share", [False, True])
def test_mock_resume_from_cli(tmp_path, monkeypatch, share):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    fixture = tmp_path / "history.json"
    fixture.write_text(json.dumps({"events": [], "replyModels": ["primary/reply"],
                                   "history": {"first": [], "second": [
                                       {"role": "user", "text": "previous question"},
                                       {"role": "assistant", "text": "previous answer"}]}}))
    session = MockAgentSession(fixture)
    monkeypatch.setattr(cli, "MockAgentSession", lambda _: session)

    async def exercise(app):
        async with app.run_test(size=(80, 32)) as pilot:
            prompt = app.query_one(PromptInput)
            async def open_list():
                prompt.set_value("/resume")
                await pilot.press("enter")
                await pilot.pause()
                assert app.focused is app.query_one(ModelPicker)

            await open_list()
            await pilot.press("escape")
            assert app.focused is prompt and app.session is session
            await open_list()
            await pilot.press("down", "enter")
            assert "❯ 仅本地恢复" in app.focused.render().plain
            assert "primary/reply" in app.focused.render().plain
            await pilot.press("escape")
            assert "历史会话" in app.focused.render().plain and app.session is session
            await pilot.press("down", "enter")
            if share:
                await pilot.press("down")
            await pilot.press("enter")
            await pilot.pause()
            screen = "\n".join(line.text for line in app.screen._compositor.render_strips())
            assert "previous question" in screen and "previous answer" in screen
            assert app.focused is prompt and app.session.history_shared is share
    monkeypatch.setattr(StephenApp, "run", lambda app, **kw: asyncio.run(exercise(app)))
    assert cli.main(["--mock", "--banner", "off"]) == 0


def test_real_resume_after_restart(tmp_path, monkeypatch):
    db_path, binding, env = (tmp_path / name for name in ("db", "binding", "env"))
    binding.write_text('{"windows_sid":"S-1-5-21","user_ref":"owner"}')
    monkeypatch.setattr(tui_session, "windows_sid", lambda: "S-1-5-21")
    monkeypatch.setattr(tui_session, "discover_gpt_models", lambda *_: {})
    settings = dict(PLANNER_MODEL="planner", RESPONSE_MODEL="reply",
                    STEPHEN_PRIMARY_ENDPOINT="http://localhost/v1/chat/completions",
                    STEPHEN_PRIMARY_API_KEY="test", STEPHEN_FALLBACK_PROVIDER_ID="alternate",
                    STEPHEN_FALLBACK_MODEL="reply", STEPHEN_FALLBACK_APPROVAL="personal-context",
                    STEPHEN_FALLBACK_ENDPOINT="https://example.invalid/v1/chat/completions",
                    STEPHEN_FALLBACK_API_KEY="test-alternate")
    for key in settings:
        monkeypatch.delenv(key, raising=False)
    env.write_text("\n".join(f"{k}={v}" for k, v in settings.items()))
    settings = load_model_settings(env)
    primary = model_client("reply", settings=settings)
    alternate = planner_fallback_client(primary, settings=settings)
    requests = []

    def complete(client, request):
        requests.append((route_key(client), request))
        return json.dumps({"response": "answer to " + request["current_user_message"]})
    monkeypatch.setattr(LLMClient, "complete_response", complete)

    def send(session, text):
        async def collect():
            return [event async for event in session.send(text)]
        return asyncio.run(collect())[-1]["type"]

    with closing(connect(db_path)) as db:
        init_db(db)
        for access, client in ((PersonalPrimaryAccess(db), primary), (PersonalResponseAccess(db), alternate)):
            key = route_key(client)
            assert access.confirm("owner", key, access.preview("owner", key))
        with tui_session.open_real_session(db_path, binding, env) as original:
            old = original.session_id
            assert send(original, "prior question") == "done"
            assert send(original, "password 123") == "error"
            legacy = original.gateway.create_session("owner")
            db.execute("INSERT INTO harness_sessions VALUES ('foreign','another','now')")
            db.execute("INSERT INTO tui_sessions VALUES ('foreign')")
            db.execute("INSERT INTO harness_tasks VALUES ('foreign-task','foreign',NULL,'ready','{}','now')")
            pending = original.gateway.harness.append_turn(old, "owner", "pending question")

        with tui_session.open_real_session(db_path, binding, env) as fresh:
            assert set(fresh.history.sessions()) == {old}
            for forbidden in (legacy, "foreign", fresh.session_id):
                with pytest.raises(ValueError):
                    fresh.history.restore(forbidden, True)
            local, turns = fresh.history.restore(old, False)
            assert local.session_id == old
            assert turns == (("user", "prior question"), ("assistant", "answer to prior question"))
            assert len(requests) == 1
            assert send(local, "local followup") == "done"
            assert requests[-1][1]["session_context"] == []
        with tui_session.open_real_session(db_path, binding, env) as fresh:
            consented, turns = fresh.history.restore(old, True)
            assert len(requests) == 2
            assert send(consented, "shared followup") == "done"
            assert requests[-1][0] == route_key(primary)
            assert requests[-1][1]["session_context"] == [
                {"role": role, "text": text} for role, text in turns]
            assert db.execute("SELECT session_id FROM harness_tasks ORDER BY rowid DESC LIMIT 1").fetchone()[0] == old
            consented.reply_models.select("alternate/reply")
            assert send(consented, "alternate followup") == "done"
            assert requests[-1][0] == route_key(alternate) and requests[-1][1]["session_context"] == []
            assert db.execute("SELECT state FROM harness_tasks WHERE task_id=?", (pending,)).fetchone()[0] == "ready"
            consented.reply_models.select(consented.history.primary)
            PersonalPrimaryAccess(db).disable("owner")
            assert send(consented, "revoked") == "error" and len(requests) == 4
            with pytest.raises(ValueError):
                fresh.history.restore(old, True)
            access = PersonalPrimaryAccess(db)
            key = route_key(primary)
            assert access.confirm("owner", key, access.preview("owner", key))
            with tui_session.open_real_session(db_path, binding, env) as another:
                assert send(another, "separate conversation") == "done"
                switched, _ = consented.history.restore(another.session_id, False)
                assert send(switched, "after switching") == "done"
                assert requests[-1][1]["session_context"] == []
                assert send(consented, "old authorization expired") == "done"
                assert requests[-1][1]["session_context"] == []
        with tui_session.open_real_session(db_path, binding, env) as restarted:
            local, _ = restarted.history.restore(old, False)
            assert send(local, "after restart") == "done"
            assert requests[-1][1]["session_context"] == []
