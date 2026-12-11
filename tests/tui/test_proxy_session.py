import asyncio
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from runtime.cli import proxy_reply
from runtime.cli.agent_session import RealAgentSession
from runtime.database.connection import connect, init_db
from runtime.harness import Harness, HarnessGateway, HarnessStore
from stephen_tui.agent import ReplyModels


def test_real_turn_snapshots_model_and_effort_before_the_gateway_runs(monkeypatch):
    started, release = Event(), Event()
    payloads = []

    def reply(*args, payload, **kwargs):
        payloads.append(payload)
        return {"choices": [{"message": {"content": "  answer\n"}}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1}}

    def interactive(session_id, user_ref, question):
        started.set()
        assert release.wait(2)
        turn = proxy_reply.current_reply_turn.get()
        answer = turn.complete("endpoint", "key", question, turn.route)
        return SimpleNamespace(task_id="task", state="completed", text=answer)

    monkeypatch.setattr(proxy_reply, "proxy_request", reply)
    harness = SimpleNamespace(trace=lambda *_: ())
    models = ReplyModels("gpt-first", lambda: ("gpt-first", "gpt-second"), efforts=lambda _: ("high",))
    models.select("gpt-first", "high")
    session = RealAgentSession(SimpleNamespace(harness=harness, interactive=interactive), "session", "user",
                               reply_models=models)

    async def ask(question):
        return [event async for event in session.send(question)]

    async def run():
        task = asyncio.create_task(ask("first"))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            models.select("gpt-second")
        finally:
            release.set()
        assert await task == [
            {"type": "usage", "inputTokens": 2, "outputTokens": 1},
            {"type": "text_delta", "text": "  answer\n"}, {"type": "done"}]
        await ask("second")

    asyncio.run(run())
    assert payloads == [
        {"model": "gpt-first", "reasoning_effort": "high", "messages": [{"role": "user", "content": "first"}]},
        {"model": "gpt-second", "messages": [{"role": "user", "content": "second"}]}]


def test_reply_cancelled_before_dispatch_never_opens_http(monkeypatch):
    monkeypatch.setattr(proxy_reply, "proxy_request", lambda *_a, **_k: pytest.fail("unexpected request"))
    turn = proxy_reply.ReplyTurn("gpt-first", None)
    turn.interrupt()
    with pytest.raises(ValueError, match="生成已中断"):
        turn.complete("endpoint", "key", "question", "gpt-first")
    assert turn.error == "生成已中断"


def test_unsuccessful_reply_shows_safe_proxy_error_through_session(monkeypatch):
    def interactive(session_id, user_ref, question):
        turn = proxy_reply.current_reply_turn.get()
        try:
            turn.complete("endpoint", "test-key", question, "gpt-first")
        except ValueError:
            return SimpleNamespace(task_id="task", state="blocked", text="暂时无法回复此消息。")
        pytest.fail("expected proxy response error")

    monkeypatch.setattr(proxy_reply, "proxy_request", lambda *_a, **_k: {"error": "sensitive response body"})
    gateway = SimpleNamespace(interactive=interactive, harness=SimpleNamespace(trace=lambda *_: ()))
    session = RealAgentSession(gateway, "session", "user")

    async def run():
        return [event async for event in session.send("hello")]

    assert asyncio.run(run()) == [{"type": "error", "message": "CLIProxyAPI 未返回文本回复。"}]


def test_interrupt_closes_the_in_flight_connection_and_allows_another_turn():
    connected, disconnected = Event(), Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            if disconnected.is_set():
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"choices":[{"message":{"content":"next reply"}}]}')
                return
            self.connection.settimeout(3)
            connected.set()
            if self.rfile.read(1) == b"":
                disconnected.set()

    async def run(session, db):
        async def ask(question):
            return [event async for event in session.send(question)]

        task = asyncio.create_task(ask("wait"))
        assert await asyncio.to_thread(connected.wait, 2)
        session.interrupt()
        assert await asyncio.wait_for(task, 2) == [{"type": "error", "message": "生成已中断"}]
        assert db.execute("SELECT state FROM harness_tasks").fetchone()[0] == "blocked"
        assert await asyncio.to_thread(disconnected.wait, 1)
        assert await ask("next") == [{"type": "text_delta", "text": "next reply"}, {"type": "done"}]

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"

            def respond(context):
                turn = proxy_reply.current_reply_turn.get()
                return turn.complete(endpoint, "test-key", context.current_user_message, turn.route)

            with closing(connect(":memory:", check_same_thread=False)) as db:
                init_db(db)
                planner = SimpleNamespace(propose=lambda *_: pytest.fail("unexpected planning"), respond=respond)
                harness = Harness(planner, model_only_user_ref="user", model_only_allowed=lambda _: True,
                                  store=HarnessStore(db))
                models = ReplyModels("gpt-first", lambda: ("gpt-first",))
                session = RealAgentSession(HarnessGateway(harness), harness.create_session("user"), "user",
                                           reply_models=models)
                asyncio.run(run(session, db))
        finally:
            server.shutdown()
            worker.join()
