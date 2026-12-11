import asyncio
import sqlite3
import threading
import sys
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from runtime.cli.agent_session import RealAgentSession, create_agent_session


@dataclass
class Result:
    task_id: str
    state: str
    text: str


class Trace:
    def __init__(self, event_type, status=None, tool_id=None, call_id=None, event_id="event"):
        self.event_type = event_type
        self.status = status
        self.tool_id = tool_id
        self.call_id = call_id
        self.event_id = event_id


class Task:
    approval_id = None


class Harness:
    def __init__(self, store=None):
        self.store = store

    def trace(self, session_id, user_ref, task_id):
        return [Trace("tool.started", "running", "read_file", "call-1"),
                Trace("tool.completed", "success", "read_file", "call-1")]

    def _task(self, task_id):
        return Task()


class Gateway:
    def __init__(self, harness=None):
        self.harness = harness or Harness()

    def interactive(self, session_id, user_ref, msg):
        return Result("task-1", "completed", "真实核心回复")


def test_real_session_maps_harness_result_and_trace():
    async def run():
        session = RealAgentSession(Gateway(), "session", "user")
        return [event async for event in session.send("hello")]

    events = asyncio.run(run())
    assert events == [
        {"type": "tool_start", "id": "call-1", "name": "read_file", "input": {}},
        {"type": "tool_end", "id": "call-1", "ok": True, "output": ""},
        {"type": "text_delta", "text": "真实核心回复"},
        {"type": "done"},
    ]


def test_factory_keeps_mock_switch():
    session = create_agent_session(mock=True, fixture="fixtures/basic.json")
    assert session.__class__.__name__ == "MockAgentSession"


def test_real_session_emits_persisted_usage_without_inference():
    class Store:
        def __init__(self):
            self.db = sqlite3.connect(":memory:")
            self.db.row_factory = sqlite3.Row
            self.db.execute("CREATE TABLE conversation_model_calls (session_id TEXT, task_id TEXT, call_ordinal INTEGER, normalized_usage TEXT, actual_cost TEXT)")
            self.db.execute("INSERT INTO conversation_model_calls VALUES (?, ?, ?, ?, ?)",
                            ("session", "task-1", 1, '{"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14}', "0.12"))

    async def run():
        gateway = Gateway(Harness(Store()))
        session = RealAgentSession(gateway, "session", "user")
        return [event async for event in session.send("hello")]

    events = asyncio.run(run())
    assert {"type": "usage", "inputTokens": 10, "outputTokens": 4, "cost": 0.12} in events


def test_real_session_interrupts_active_gateway_wait():
    started = threading.Event()
    release = threading.Event()

    class SlowGateway(Gateway):
        def interactive(self, session_id, user_ref, msg):
            started.set()
            release.wait(1)
            return Result("task-1", "completed", "late")

    async def run():
        session = RealAgentSession(SlowGateway(), "session", "user")
        task = asyncio.create_task(session.send("hello").__anext__())
        await asyncio.to_thread(started.wait, 1)
        session.interrupt()
        try:
            return await task
        finally:
            release.set()

    assert asyncio.run(run()) == {"type": "error", "message": "生成已中断"}


class ApprovalGateway(Gateway):
    def __init__(self):
        super().__init__(self)
        self.messages = []
        self.decisions = []
        self.block = False

    def interactive(self, session_id, user_ref, msg):
        self.messages.append(msg)
        if msg.startswith("写入"):
            return Result(msg, "waiting_input", "请确认")
        return Result(msg, "completed", "reply: " + msg)

    def _task(self, task_id):
        return SimpleNamespace(approval_id="approval:" + task_id)

    def trace(self, session_id, user_ref, task_id):
        return [Trace("approval.requested", "waiting_input", "calendar.write")]

    def decide_approval(self, session_id, user_ref, decision, approval_id):
        self.decisions.append((session_id, decision, approval_id))
        text = "授权已失效" if self.block else ("已取消" if decision == "rejected" else "已执行")
        return Result(approval_id.removeprefix("approval:"), "blocked" if self.block else "completed", text)


@pytest.mark.parametrize("decision,block,body", [
    ("allow", False, "已执行"), ("deny", False, "已取消"),
    ("allow_always", False, "已执行"), ("allow", True, "授权已失效")])
def test_manual_approval_finishes_original_stream(decision, block, body):
    async def run():
        gateway = ApprovalGateway()
        gateway.block = block
        session = RealAgentSession(gateway, "s", "user")
        stream = session.send("写入一")
        request = await anext(stream)
        assert request["type"] == "permission_request"
        session.respond_permission(request["id"], decision)
        session.respond_permission(request["id"], decision)
        terminal = {"type": "error", "message": body} if block else {"type": "done"}
        assert [event async for event in stream] == [{"type": "text_delta", "text": body}, terminal]
        assert gateway.decisions == [("s", "rejected" if decision == "deny" else "approved", request["id"])]
        assert [event async for event in session.send("下一条")][-1] == {"type": "done"}
        assert gateway.messages == ["写入一", "下一条"]
    asyncio.run(run())


def test_allow_always_rechecks_core_and_is_instance_local():
    async def run():
        gateway = ApprovalGateway()
        session = RealAgentSession(gateway, "s", "user")
        stream = session.send("写入一")
        session.respond_permission((await anext(stream))["id"], "allow_always")
        assert [e async for e in stream][-1]["type"] == "done"
        gateway.block = True
        events = [e async for e in session.send("写入二")]
        assert [e["type"] for e in events] == ["text_delta", "error"]
        other = RealAgentSession(gateway, "other", "user")
        stream = other.send("写入三")
        request = await anext(stream)
        assert request["type"] == "permission_request"
        other.respond_permission(request["id"], "deny")
        assert [e async for e in stream][-1]["type"] == "error"
        assert gateway.decisions == [("s", "approved", "approval:写入一"),
                                     ("s", "approved", "approval:写入二"),
                                     ("other", "rejected", "approval:写入三")]
    asyncio.run(run())


def test_real_entry_queue_during_approval(tmp_path, monkeypatch):
    from runtime.cli import tui_session
    from stephen_tui import cli
    from stephen_tui.app import StephenApp
    from stephen_tui.messages import AssistantMessage
    from stephen_tui.permission import PermissionDialog
    from stephen_tui.prompt_input import PromptInput

    gateway = ApprovalGateway()
    session = RealAgentSession(gateway, "s", "user")
    monkeypatch.setattr(tui_session, "open_real_session", lambda *args: nullcontext(session))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    async def exercise(app):
        async with app.run_test(size=(100, 40)) as pilot:
            prompt = app.query_one(PromptInput)
            async def submit(text):
                prompt.focus()
                prompt.set_value(text)
                await pilot.press("enter")

            async def wait_for(condition):
                async with asyncio.timeout(4):
                    while not condition():
                        await pilot.pause()

            await submit("写入一")
            await wait_for(lambda: app.focused is not None and isinstance(app.focused, PermissionDialog))
            dialog = app.focused
            await submit("queued  原文")
            assert list(prompt.queue) == ["queued  原文"] and gateway.messages == ["写入一"]
            dialog.focus()
            await pilot.press("1")
            await wait_for(lambda: not prompt.running)
            await submit("later  原文")
            await wait_for(lambda: not prompt.running)
            assert gateway.messages == ["写入一", "queued  原文", "later  原文"]
            assert gateway.decisions == [("s", "approved", "approval:写入一")]
            assert [a.message_text for a in app.query(AssistantMessage)] == [
                "已执行", "reply: queued  原文", "reply: later  原文"]

    monkeypatch.setattr(StephenApp, "run", lambda app, **kwargs: asyncio.run(exercise(app)))
    assert cli.main(["--real", "--db", "test", "--binding", "test"]) == 0

