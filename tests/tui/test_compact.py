import asyncio
from contextlib import closing
import json
from pathlib import Path
import sys

import pytest

from runtime.cli import tui_session
from runtime.conversation.wecom_dev import model_client, planner_fallback_client
from runtime.database.connection import connect, init_db
from runtime.harness.llm_client import LLMClient
from runtime.harness.provider_access import route_key
from runtime.harness.response_access import PersonalPrimaryAccess, PersonalResponseAccess
from stephen_tui import cli
from stephen_tui.agent import MockAgentSession
from stephen_tui.app import StephenApp
from stephen_tui.excerpt import HistoryExcerpt
from stephen_tui.prompt_input import PromptInput


def test_excerpt_prioritizes_matches_then_fills_newest_first():
    excerpt = HistoryExcerpt()
    older = "前" * 1100 + "主题"
    newer = "新" * 1100 + "主题"
    entries = [("old", older), ("new", newer)]
    assert excerpt.select(entries, "") == (2204, 1000)
    assert excerpt.text("old", older) == ""
    assert excerpt.text("new", newer) == newer[:1000]
    assert excerpt.select(entries, "主题") == (2204, 1000)
    assert excerpt.text("old", older) == "主题"
    assert excerpt.text("new", newer) == newer[-998:]
    with pytest.raises(ValueError):
        excerpt.select([], "")
    assert excerpt.text("old", older) == "主题"


def test_compact_mock_keyboard(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    fixture = tmp_path / "mock.json"
    fixture.write_text(json.dumps({"events": [], "history": {"old": [
        {"role": "user", "text": "needle"}, {"role": "assistant", "text": "x" * 1200}]}}))
    monkeypatch.setattr(cli, "MockAgentSession", lambda _: MockAgentSession(fixture))

    async def exercise(app):
        async with app.run_test(size=(100, 35)) as pilot:
            async def submit(text):
                app.query_one(PromptInput).set_value(text)
                await pilot.press("enter")
                await pilot.pause()

            def visible():
                return "\n".join(line.text for line in app.screen._compositor.render_strips())

            await submit("/compact")
            assert "没有本会话的历史授权" in visible()
            await submit("/resume")
            await pilot.press("enter", "down", "enter")
            await submit("/compact needle")
            assert "保留 1000 / 1206 字符" in visible()
            await submit("/compact missing")
            assert "没有匹配的原文" in visible()
    monkeypatch.setattr(StephenApp, "run", lambda app, **kw: asyncio.run(exercise(app)))
    assert cli.main(["--mock", "--banner", "off"]) == 0


def test_compact_real_request_and_retained_history(tmp_path, monkeypatch):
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
    primary = model_client("reply", settings=settings)
    alternate = planner_fallback_client(primary, settings=settings)
    requests = []
    long_answer = "x" * 1250 + " Focus phrase " + "z" * 100

    def complete(client, request):
        requests.append(request)
        return json.dumps({"response": long_answer if request["current_user_message"] == "seed" else "ok"})
    monkeypatch.setattr(LLMClient, "complete_response", complete)

    def send(session, question):
        async def collect():
            return [e async for e in session.send(question)]
        assert asyncio.run(collect())[-1]["type"] == "done"
        return [(t["role"], t["text"]) for t in requests[-1]["session_context"]]

    with closing(connect(db_path)) as db:
        init_db(db)
        for access, client in ((PersonalPrimaryAccess(db), primary), (PersonalResponseAccess(db), alternate)):
            key = route_key(client)
            assert access.confirm("owner", key, access.preview("owner", key))
        with tui_session.open_real_session(db_path, binding, env) as initial:
            old = initial.session_id
            send(initial, "seed")
            with pytest.raises(ValueError):
                initial.compact("")
        with tui_session.open_real_session(db_path, binding, env) as fresh:
            shared, original = fresh.history.restore(old, True)
            assert send(shared, "before") == [("user", "seed"), ("assistant", "x" * 1000)]
            _, before_compaction = fresh.history.restore(old, False)
            assert shared.compact("")[1] == 1000
            assert shared.compact("focus phrase") == (sum(len(t) for _, t in before_compaction), 1000)
            with pytest.raises(ValueError, match="没有匹配"):
                shared.compact("absent")
            assert len(requests) == 2
            compacted = send(shared, "after")
            assert sum(len(t) for _, t in compacted) == 1000
            assert compacted[-2:] == list(before_compaction[-2:])
            assert "Focus phrase" in compacted[0][1] and compacted[0][1] in long_answer
            assert send(shared, "next") == compacted + [("user", "after"), ("assistant", "ok")]
            shared.reply_models.select("alternate/reply")
            with pytest.raises(ValueError):
                shared.compact("")
            assert send(shared, "independent") == []
            shared.reply_models.select(shared.history.primary)
            # The source pair has aged out of the authorized four-pair window.
            assert all("Focus phrase" not in t for _, t in send(shared, "continue"))
            PersonalPrimaryAccess(db).disable("owner")
            with pytest.raises(ValueError):
                shared.compact("")
        access = PersonalPrimaryAccess(db)
        key = route_key(primary)
        assert access.confirm("owner", key, access.preview("owner", key))
        with tui_session.open_real_session(db_path, binding, env) as restarted:
            local, retained = restarted.history.restore(old, False)
            assert retained[:2] == original == (("user", "seed"), ("assistant", long_answer))
            assert retained[:len(before_compaction)] == before_compaction
            assert send(local, "local only") == []
