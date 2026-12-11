"""The personal TUI catalog route has its own plain-text wire and usage contract."""

import asyncio
from contextlib import closing
from io import BytesIO
from unittest.mock import Mock, call

from runtime.cli import proxy_catalog, tui_session
from runtime.database import connection
from runtime.harness import gateway, service, store
from tests.runtime.baseline_support import FrozenDateTime, fixed_uuids, synthetic_assistant


def test_catalog_chat_sends_only_this_turn_and_never_reserves_harness_budget(
    tmp_path, monkeypatch, synthetic_assistant
):
    sid = "S-1-5-21"
    binding = tmp_path / "binding.json"
    binding.write_text('{"windows_sid":"S-1-5-21","user_ref":"owner"}', encoding="utf-8")
    settings = tmp_path / "models.env"
    settings.write_text(
        "PLANNER_MODEL=planner\nRESPONSE_MODEL=configured\n"
        "STEPHEN_PRIMARY_ENDPOINT=http://127.0.0.1:8317/v1/chat/completions\n"
        "STEPHEN_PRIMARY_API_KEY=synthetic-key\n", encoding="utf-8"
    )
    monkeypatch.setattr(tui_session, "windows_sid", lambda: sid)
    monkeypatch.setattr(tui_session, "discover_gpt_models", lambda *_: {"gpt-baseline": ("high",)})
    new_id = fixed_uuids()
    for module in (service, gateway):
        monkeypatch.setattr(module, "uuid4", new_id)
    for module in (connection, service, gateway, store):
        monkeypatch.setattr(module, "datetime", FrozenDateTime)

    response_body = (b'{"choices":[{"message":{"content":"reply"}}],'
                     b'"usage":{"prompt_tokens":7,"completion_tokens":2}}')

    def response():
        stream = BytesIO(response_body)
        stream.status = 200
        return stream

    http = Mock()
    http.return_value.getresponse.side_effect = response
    monkeypatch.setattr(proxy_catalog, "HTTPConnection", http)

    async def send(session, question):
        return [event async for event in session.send(question)]

    database = tmp_path / "state.sqlite3"
    with closing(connection.connect(database)) as db:
        connection.init_db(db)
        with tui_session.open_real_session(database, binding, settings) as session:
            assert session.reply_models.current == "gpt-baseline"
            first = asyncio.run(send(session, "前一轮。"))
            session.reply_models.select("gpt-baseline", "high")
            second = asyncio.run(send(session, "再说一遍“乙”。"))

        expected_events = [{"type": "usage", "inputTokens": 7, "outputTokens": 2},
                           {"type": "text_delta", "text": "reply"}, {"type": "done"}]
        assert first == second == expected_events
        headers = {"Authorization": "Bearer synthetic-key", "Accept": "application/json",
                   "Content-Type": "application/json"}
        bodies = [
            '{"model": "gpt-baseline", "messages": [{"role": "user", "content": "前一轮。"}]}',
            '{"model": "gpt-baseline", "messages": [{"role": "user", "content": "再说一遍“乙”。"}],'
            ' "reasoning_effort": "high"}',
        ]
        assert http.call_args_list == [call("127.0.0.1", 8317, timeout=3.0)] * 2
        assert http.return_value.sock.settimeout.call_args_list == [call(120), call(120)]
        assert http.return_value.request.call_args_list == [
            call("POST", "/v1/chat/completions", body=body.encode("utf-8"), headers=headers)
            for body in bodies
        ]
        assert db.execute("SELECT count(*) FROM conversation_model_calls").fetchone()[0] == 0
        tasks = db.execute("SELECT state FROM harness_tasks WHERE session_id=? ORDER BY rowid",
                           (session.session_id,)).fetchall()
        assert [t["state"] for t in tasks] == ["completed", "completed"]
        trace = db.execute("""SELECT e.event_type, e.status, e.skill, e.tool_id
                              FROM harness_tasks t JOIN harness_trace_events e USING (task_id)
                              WHERE t.session_id=? ORDER BY t.rowid, e.sequence""", (session.session_id,))
        assert [tuple(row) for row in trace] == [
            ("task.created", "ready", None, None),
            ("model.route", "primary", "local-proxy", "gpt-baseline"),
            ("response.direct", "completed", None, None),
            ("task.finished", "completed", None, None),
        ] * 2
