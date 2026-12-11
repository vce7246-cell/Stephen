"""Frozen behavior at the CLI and verified WeCom message entry points."""
import base64
from contextlib import closing
from datetime import timedelta, timezone
from unittest.mock import Mock

import pytest

from runtime.cli.__main__ import execute
from runtime.conversation.business import business_gateway
from runtime.conversation.wecom import VerifiedWeComText, WeComAdapter, WeComConfig
from runtime.database.connection import connect, init_db
from runtime.memory.store import MemoryStore
from runtime.scope.store import ScopeStore
from runtime.tool_adapters.service import ExternalToolExecutor
from tests.runtime.baseline_support import FrozenDateTime, fixed_uuids, synthetic_assistant
from tests.runtime.test_unified_conversation import Model


OWNER = "synthetic-owner"
SENDER = "test-owner"
NOW = FrozenDateTime.now(timezone.utc)


@pytest.fixture
def routes(monkeypatch, synthetic_assistant):
    next_id = fixed_uuids()
    for module in ("scope.store", "scope.gateway", "memory.store", "memory.service",
                   "conversation.control", "conversation.control_approval", "cli.__main__"):
        monkeypatch.setattr("runtime." + module + ".uuid4", next_id)
    for module in ("scope.store", "memory.store", "conversation.control_approval",
                   "conversation.codex_interaction", "conversation.store", "harness.store",
                   "database.connection", "cli.__main__"):
        monkeypatch.setattr("runtime." + module + ".datetime", FrozenDateTime)

    model = Model()
    operations = Mock()
    for name in ("complete_plan", "complete_control_intent", "complete_response",
                 "complete_project_response"):
        operation = Mock(wraps=getattr(model, name))
        operations.attach_mock(operation, name)
        monkeypatch.setattr(model, name, operation)
    tool = Mock(spec=ExternalToolExecutor.invoke)
    monkeypatch.setattr(ExternalToolExecutor, "invoke", tool)
    executor = Mock(spec=["run", "is_mock"], is_mock=True)
    adapter = WeComAdapter(WeComConfig(
        "synthetic-corp", 7, "synthetic-token", base64.b64encode(b"0" * 32).decode().rstrip("="),
        "synthetic-secret", {SENDER: OWNER}), Mock())

    with closing(connect(":memory:")) as db:
        init_db(db)
        phone = business_gateway(db, (adapter,), user_ref=OWNER, response_model=model)

        def send(channel, message_id, text):
            if channel == "cli":
                response, _ = execute(db, OWNER, SENDER, text, message_id, None,
                                      response_model=model, presentation=True, codex_executor=executor)
                assert response.task_ref and response.trace_ref == "harness-trace:" + response.task_ref
            else:
                response = phone.receive("wecom", VerifiedWeComText(
                    message_id, SENDER, text, NOW.isoformat()))
                assert response.task_ref is None and response.trace_ref is None
            return response

        yield db, send
        # These local controls and omitted grants never reach a model or external tool.
        assert operations.mock_calls == []
        tool.assert_not_called()
        executor.run.assert_not_called()
        assert db.execute("SELECT COUNT(*) FROM conversation_model_calls").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM harness_trace_events").fetchone()[0] == 0


def approval(db):
    row = db.execute("SELECT command, approval_code, status, expires_at FROM natural_control_approvals").fetchone()
    return tuple(row)


def visible(response):
    return response.status, response.text


@pytest.mark.parametrize("channel", ["cli", "wecom"])
def test_pending_switch_needs_a_new_target_before_confirmation(routes, channel, monkeypatch):
    db, send = routes
    store = ScopeStore(db)
    first = store.create(OWNER, "甲组")
    second = store.create(OWNER, "乙组")
    writes = Mock(wraps=ScopeStore.select)
    monkeypatch.setattr(ScopeStore, "select", lambda self, user, target: writes(self, user, target))

    preview = send(channel, "preview-A", "切到甲组项目")
    assert visible(preview) == ("waiting_input", "当前模式：个人；拟切换至项目 甲组。本次未执行，10 分钟内在此会话回复“确认”。"
                               "也可回复“取消”。只切换当前模式，不执行任务，也不增加授权。")
    pending_a = approval(db)
    assert pending_a[0] == "进入项目 " + first.project_id[:8]
    assert pending_a[2:] == ("pending", (NOW + timedelta(minutes=10)).isoformat())

    # The fixed command asks for a new target. The old approval row still exists.
    assert visible(send(channel, "ask-which", "切换项目")) == (
        "waiting_input", "项目指向尚未确认。候选：甲组、乙组。请告诉我项目名称；本次未切换。")
    assert visible(send(channel, "ambiguous-confirm", "确认")) == (
        "waiting_input", "项目指向尚未确认。请先告诉我想进入哪个项目，再确认切换。")
    assert approval(db) == pending_a

    replacement = send(channel, "preview-B", "乙组")
    assert visible(replacement) == ("waiting_input", "当前模式：个人；拟切换至项目 乙组。本次未执行，10 分钟内在此会话回复“确认”。"
                                   "也可回复“取消”。只切换当前模式，不执行任务，也不增加授权。")
    pending_b = approval(db)
    assert pending_b[0] == "进入项目 " + second.project_id[:8]
    assert pending_b[1] != pending_a[1] and pending_b[2:] == pending_a[2:]
    assert store.current(OWNER) is None
    writes.assert_not_called()

    other = "wecom" if channel == "cli" else "cli"
    assert visible(send(other, "foreign-confirm", "确认")) == ("waiting_input", "当前会话没有待确认的操作。")
    assert approval(db) == pending_b
    confirmed = send(channel, "confirm-B", "确认")
    assert visible(confirmed) == ("completed", "当前模式：项目｜乙组（普通）。")
    assert send(channel, "confirm-B", "确认") == confirmed
    assert visible(send(channel, "confirm-again", "确认")) == ("waiting_input", "当前会话没有待确认的操作。")
    assert store.current(OWNER) == second
    assert approval(db) == (pending_b[0], pending_b[1], "consumed", pending_b[3])
    assert [(args[1], args[2]) for args, _ in writes.call_args_list] == [(OWNER, second.project_id)]
    assert [tuple(row) for row in db.execute(
        "SELECT channel, message_id, status FROM conversation_messages ORDER BY rowid")] == [
            (entry, message_id, "completed") for entry, message_id in (
                (channel, "preview-A"), (channel, "ask-which"), (channel, "ambiguous-confirm"),
                (channel, "preview-B"), (other, "foreign-confirm"), (channel, "confirm-B"),
                (channel, "confirm-again"))]


@pytest.mark.parametrize("channel", ["cli", "wecom"])
def test_personal_memory_read_wins_only_in_personal_scope(routes, channel, monkeypatch):
    db, send = routes
    store = ScopeStore(db)
    project = store.create(OWNER, "甲组")
    saved = MemoryStore(db).save(OWNER, "Preference", "response.language", "中文")
    reads = Mock(wraps=MemoryStore.list)
    monkeypatch.setattr(MemoryStore, "list", lambda self, *args, **kwargs: reads(self, *args, **kwargs))
    question = "列出我的偏好"
    reply = send(channel, "personal-memory", question)
    assert visible(reply) == ("completed", "当前记忆｜第 1 页／共 1 条：\n"
        f"Preference｜response.language：中文（ID：{saved.memory_id}；来源：用户明确保存；"
        f"可信程度：用户确认，未外部核验；形成：{saved.created_at}；更新：{saved.updated_at}）")
    assert reads.call_count == 1
    store.select(OWNER, project.project_id)
    assert visible(send(channel, "project-memory", question)) == (
        "waiting_input", "请先进入个人模式管理个人记忆；当前项目未读取或修改个人记忆。")
    assert reads.call_count == 1
    assert MemoryStore(db).get(OWNER, saved.memory_id) == saved
    assert db.execute("SELECT count(*) FROM project_memories").fetchone()[0] == 0


@pytest.mark.parametrize("channel", ["cli", "wecom"])
def test_unauthorized_project_question_leaves_switch_pending_until_expiry(routes, channel, monkeypatch):
    db, send = routes
    store = ScopeStore(db)
    project = store.create(OWNER, "甲组")
    store.select(OWNER, project.project_id)
    assert visible(send(channel, "new-switch", "切回个人模式")) == (
        "waiting_input", "当前模式：甲组；拟切换至个人模式。本次未执行，10 分钟内在此会话回复“确认”。"
        "也可回复“取消”。只切换当前模式，不执行任务，也不增加授权。")
    pending = approval(db)
    assert visible(send(channel, "question", "请解释二进制")) == (
        "waiting_input", "当前模式：项目｜甲组。当前项目没有已授权且可用的问答模型，"
        "这条请求未执行。可说“项目问答模型”查看状态，或先“查看当前依据”。")
    assert approval(db) == pending

    class AtExpiry(FrozenDateTime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + timedelta(minutes=10)

    monkeypatch.setattr("runtime.conversation.control_approval.datetime", AtExpiry)
    assert visible(send(channel, "expired-confirm", "确认")) == (
        "waiting_input", "模式、对象、授权或状态已变化，或确认已过期；请重新提出操作。")
    assert approval(db) == (pending[0], pending[1], "expired", pending[3])
    assert store.current(OWNER) == project
