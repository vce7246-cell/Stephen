import asyncio
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sys
from threading import Thread
from types import SimpleNamespace

import pytest

from runtime.cli import tui_session
from runtime.conversation.model_settings import MODEL_KEYS, load_model_settings
from runtime.conversation.wecom_dev import model_client
from runtime.database.connection import connect, init_db
from runtime.harness.llm_client import LLMClient, OpenAICompatibleProvider
from runtime.harness.provider_access import route_key
from runtime.harness.response_access import PersonalPrimaryAccess, PersonalResponseAccess
from stephen_tui import cli
from stephen_tui.app import StephenApp
from stephen_tui.model_picker import ModelPicker
from stephen_tui.prompt_input import PromptInput


@pytest.fixture
def local_proxy():
    class Handler(BaseHTTPRequestHandler):
        posts = []
        catalog_status = 200
        chat_status = 200

        def reply(self, status, data):
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

        def do_GET(self):
            assert self.path == "/v1/models"
            assert self.headers["Authorization"] == "Bearer fixture-key"
            levels = [{"value": "low"}, {"value": "high"}]
            self.reply(self.catalog_status, {"data": [{"id": "gpt-first"},
                       {"id": "gpt-second", "reasoning_efforts": levels}, {"id": "gpt-image-2"}]})

        def do_POST(self):
            assert self.path == "/v1/chat/completions"
            assert self.headers["Authorization"] == "Bearer fixture-key"
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.posts.append(body)
            if self.chat_status != 200:
                self.reply(self.chat_status, {"error": "private upstream details"})
                return
            content = (json.dumps({"response": "ordinary answer"}) if body["messages"][0]["role"] == "system"
                       else "wire reply")
            self.reply(200, {"choices": [{"message": {"content": content}}]})

        def log_message(self, *_):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1/chat/completions", Handler
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def harness(tmp_path, monkeypatch, local_proxy):
    endpoint, _ = local_proxy
    database, binding, env = (tmp_path / name for name in ("db", "binding.json", "models.env"))
    binding.write_text('{"windows_sid":"S-1-5-21","user_ref":"owner"}')
    monkeypatch.setattr(tui_session, "windows_sid", lambda: "S-1-5-21")
    for key in MODEL_KEYS:
        monkeypatch.delenv(key, raising=False)
    env.write_text(f"PLANNER_MODEL=planner\nRESPONSE_MODEL=original\n"
                   f"STEPHEN_PRIMARY_ENDPOINT={endpoint}\nSTEPHEN_PRIMARY_API_KEY=fixture-key\n")
    with closing(connect(database)) as db:
        init_db(db)
        yield db, database, binding, env


def test_normal_entry_switches_model_and_effort_in_the_same_harness_session(harness, local_proxy, monkeypatch, tmp_path):
    db, database, binding, env = harness
    _, server = local_proxy
    primary = model_client("original", settings=load_model_settings(env))
    access = PersonalPrimaryAccess(db)
    key = route_key(primary)
    assert access.confirm("owner", key, access.preview("owner", key))
    original_route = f"{primary.provider_id}/{primary.model_id}"
    previous_calls = []

    def answer_original(client, request):
        assert client.model_id == "original"
        previous_calls.append(request["current_user_message"])
        return json.dumps({"response": "original answer"})

    monkeypatch.setattr(LLMClient, "complete_response", answer_original)

    async def interact(app):
        async with app.run_test(size=(40, 36)) as pilot:
            session = app.session
            models = session.reply_models
            assert models.current == original_route
            assert set(models.available()) == {original_route, "gpt-first", "gpt-second"}

            async def send(message):
                events = [event async for event in session.send(message)]
                assert events[-1]["type"] == "done", events
                return "".join(event["text"] for event in events if event["type"] == "text_delta")

            assert "original answer" in await send("prior question")
            prompt = app.query_one(PromptInput)
            prompt.set_value("/model")
            await pilot.press("enter")

            async def wait_for_picker(route):
                while not isinstance(app.focused, ModelPicker) or route not in app.focused.routes:
                    await pilot.pause()
                return app.focused

            async def choose(route):
                picker = await asyncio.wait_for(wait_for_picker(route), 3)
                for _ in range((picker.routes.index(route) - picker.cursor) % len(picker.routes)):
                    await pilot.press("down")
                await pilot.press("enter")

            await choose("gpt-second")
            await choose("high")
            async def wait_for_selection():
                while models.selection != ("gpt-second", "high"):
                    await pilot.pause()
            await asyncio.wait_for(wait_for_selection(), 3)
            assert app.session is session
            assert "wire reply" in await send("second question")
            assert server.posts == [{"model": "gpt-second", "reasoning_effort": "high",
                   "messages": [{"role": "user", "content": "second question"}]}]

            server.catalog_status = 503
            assert models.available() == (original_route,)
            models.select(original_route)
            assert "original answer" in await send("back to original")
            assert len(server.posts) == 1

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(StephenApp, "run", lambda app, **kwargs: asyncio.run(interact(app)))
    args = ["--db", str(database), "--binding", str(binding), "--models-env", str(env)]
    assert cli.main(args) == 0
    assert previous_calls == ["prior question", "back to original"]
    [(session_id,)] = db.execute("SELECT session_id FROM tui_sessions").fetchall()
    assert db.execute("SELECT count(*) FROM harness_tasks WHERE session_id=? AND state='completed'",
                      (session_id,)).fetchone()[0] == 3
    route = db.execute("""SELECT e.skill,e.tool_id FROM harness_trace_events e
        JOIN harness_tasks t USING (task_id) WHERE t.session_id=? AND e.event_type='model.route'
        AND e.tool_id='gpt-second'""", (session_id,)).fetchone()
    assert route is not None and route["skill"]
    with tui_session.open_real_session(database, binding, env) as fresh:
        restored, turns = fresh.history.restore(session_id, False)
        assert restored.session_id == session_id
        assert turns == (("user", "prior question"), ("assistant", "original answer"),
                         ("user", "second question"), ("assistant", "wire reply"),
                         ("user", "back to original"), ("assistant", "original answer"))


def test_normal_entry_uses_preferred_gpt_without_a_granted_primary(harness, local_proxy, monkeypatch, capsys):
    _, database, binding, env = harness
    _, server = local_proxy
    monkeypatch.setenv("RESPONSE_MODEL", "gpt-second")
    args = ["--db", str(database), "--binding", str(binding), "--models-env", str(env)]
    assert cli.main([*args, "-p", "new question"]) == 0
    assert "wire reply" in capsys.readouterr().out
    assert server.posts == [{"model": "gpt-second", "messages": [{"role": "user", "content": "new question"}]}]


def test_authorized_primary_gpt_keeps_history_and_uses_its_selected_effort(harness, local_proxy, monkeypatch):
    db, database, binding, env = harness
    endpoint, server = local_proxy
    monkeypatch.setenv("RESPONSE_MODEL", "gpt-second")

    # Both test clients dispatch to our HTTP fixture through the ordinary LLMClient worker.
    def client(model, provider_id):
        provider = OpenAICompatibleProvider(endpoint, model, "fixture-key")
        provider.assistant_snapshot = SimpleNamespace(require_ready=lambda: None, system_instructions=lambda: "")
        return LLMClient(provider, model_id=model, provider_id=provider_id)

    primary, independent = client("gpt-second", "local-proxy"), client("other", "alternate")
    monkeypatch.setattr(tui_session, "model_client", lambda model, **kw: client(model, "local-proxy"))
    monkeypatch.setattr(tui_session, "planner_fallback_client", lambda *args, **kw: independent)
    for access, model in ((PersonalPrimaryAccess(db), primary), (PersonalResponseAccess(db), independent)):
        key = route_key(model)
        assert access.confirm("owner", key, access.preview("owner", key))

    async def send(session, text):
        events = [event async for event in session.send(text)]
        assert events[-1]["type"] == "done", events

    with tui_session.open_real_session(database, binding, env) as initial:
        primary_route = initial.reply_models.current
        assert primary_route == "local-proxy/gpt-second"
        assert initial.reply_models.available() == (primary_route, "alternate/other", "gpt-first")
        assert initial.reply_models.efforts(primary_route) == ("low", "high")
        asyncio.run(send(initial, "prior question"))

    with tui_session.open_real_session(database, binding, env) as fresh:
        restored, turns = fresh.history.restore(initial.session_id, True)
        restored.reply_models.select(primary_route, "high")
        asyncio.run(send(restored, "shared question"))
        restored.reply_models.select("alternate/other")
        asyncio.run(send(restored, "independent question"))

    first, shared, alternate = server.posts
    assert "reasoning_effort" not in first
    assert shared["model"] == "gpt-second" and shared["reasoning_effort"] == "high"
    shared_prompt = json.loads(shared["messages"][1]["content"])
    assert shared_prompt["session_context"] == [{"role": role, "text": text} for role, text in turns]
    assert len(turns) == 2
    assert alternate["model"] == "other" and "reasoning_effort" not in alternate
    assert json.loads(alternate["messages"][1]["content"])["session_context"] == []


def test_print_reports_proxy_error_on_stderr(harness, local_proxy, monkeypatch, capsys):
    _, database, binding, env = harness
    _, server = local_proxy
    server.chat_status = 429
    monkeypatch.setenv("RESPONSE_MODEL", "gpt-second")
    args = ["--db", str(database), "--binding", str(binding), "--models-env", str(env)]
    assert cli.main([*args, "-p", "question"]) != 0
    output = capsys.readouterr()
    assert output.out == "" and "429" in output.err and "private" not in output.err
