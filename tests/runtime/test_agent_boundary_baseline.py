"""Frozen results at the synchronous tool, scheduled invocation and paid model boundaries."""

from contextlib import closing
from datetime import timedelta
import json
import queue
from threading import Event, current_thread
from types import SimpleNamespace

import pytest

from runtime.conversation.adapter import LocalMockAdapter
from runtime.conversation.orchestration import ChannelOrchestrationRuntime
from runtime.core.clock import utc_text
from runtime.database.connection import connect, init_db
from runtime.harness import HarnessGateway, HarnessStore, PlanCandidate
from runtime.scope.conversation_budget import activate_budget, BUDGET_GRANT
from runtime.scope.responder import project_model_identity
from runtime.scope.store import ScopeStore
from tests.runtime import test_codex_orchestration as orchestration
from tests.runtime import test_conversation_model_budget as budgets
from tests.runtime import test_harness_mvp as mvp
from tests.runtime import test_harness_v02 as durable
from tests.runtime.baseline_support import FrozenDateTime, fixed_uuids, synthetic_assistant


@pytest.fixture(autouse=True)
def fixed_runtime(monkeypatch, synthetic_assistant):
    new_id = fixed_uuids()
    for module in ("runtime.harness.service", "runtime.ai_research.skill",
                   "runtime.ai_research.integration", "runtime.gmail.integration",
                   "runtime.tool_adapters.ai_research", "runtime.database.repositories",
                   "runtime.scope.store", "runtime.scope.conversation_budget"):
        monkeypatch.setattr(module + ".uuid4", new_id)
    monkeypatch.setattr("runtime.credentials.broker.secrets", SimpleNamespace(token_urlsafe=lambda _: new_id().hex))
    for module in ("runtime.harness.service", "runtime.harness.store", "runtime.scope.store",
                   "runtime.database.connection", "runtime.ai_research.provenance",
                   "runtime.conversation.orchestration", "runtime.conversation.store"):
        monkeypatch.setattr(module + ".datetime", FrozenDateTime)


@pytest.fixture
def capabilities():
    fixture = durable.HarnessV02Tests()
    fixture.setUp()
    try:
        yield fixture
    finally:
        fixture.tearDown()


def events(store, task):
    return [(row["event_type"], row["status"], row["tool_id"], row["reason_code"])
            for row in store.trace(task)]


def test_same_question_observes_previous_completed_day_only_when_scheduled(capabilities):
    fixture = capabilities
    store = HarnessStore(fixture.db)
    steps = (PlanCandidate("tool", "ai_research", "ai_research.search"), PlanCandidate("finish"))
    planner = mvp.SequencePlanner(*steps, *steps)
    gateway = HarnessGateway(fixture.harness(planner, store=store), clock=lambda: mvp.NOW)
    request = fixture._invocation()
    scheduled = gateway.invoke(request)
    session = gateway.create_session("user")
    interactive = gateway.interactive(session, "user", "今天AI领域有什么更新")

    summary = "2026-09-23（指定来源）在本次覆盖的来源中未找到更新；这不代表整个 AI 领域没有新闻。"
    assert (scheduled.status, scheduled.summary, scheduled.proposed_notification.safe_summary) == (
        "completed", summary, summary)
    assert (interactive.state, interactive.text) == (
        "completed", "2026-09-24 截至 12:00（指定来源）检索到 1 条，已取得的正文不足以可靠判断哪些值得学习。"
        "这次不推荐具体条目。\n本次发现 1 条，已逐篇读取 1 条，其中可靠正文 0 条。")
    assert [[item.tool_id for item in ctx.capability_context] for ctx in planner.contexts] == [
        ["ai_research.search"], ["ai_research.search"],
        ["gmail.read", "ai_research.search"], ["gmail.read", "ai_research.search"]]
    assert fixture.public.calls == [mvp.GITHUB, mvp.BLOG] * 2
    assert fixture.mail.calls == []

    row = store.task_by_invocation(request.invocation_id)
    scheduled_state = json.loads(row["payload_json"])
    assert (scheduled_state["logical_day"], scheduled_state["allowed_tools"],
            scheduled_state["workflow_run_id"]) == (
        "2026-09-23", ["ai_research.search", "ai_research.read"], "run-1")
    interactive_state = json.loads(store.task(interactive.task_id)["payload_json"])
    assert (interactive_state["logical_day"], interactive_state["allowed_tools"],
            interactive_state["workflow_run_id"]) == (None, None, None)

    prefix = [("task.created", "ready", None, None),
              ("plan.proposed", "tool", "ai_research.search", None),
              ("tool.started", "running", "ai_research.search", None),
              ("tool.completed", "success", "ai_research.search", None)]
    suffix = [("plan.proposed", "finish", None, None), ("task.finished", "completed", None, None)]
    assert events(store, row["task_id"]) == prefix + suffix
    assert events(store, interactive.task_id) == prefix + [
        ("tool.completed", "success", "ai_research.read", None)] + suffix

    fixture.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='grant'")
    with pytest.raises(ValueError, match="workflow grant is not active"):
        gateway.invoke(request)
    assert events(store, row["task_id"]) == prefix + suffix
    assert len(planner.contexts) == 4
    assert fixture.public.calls == [mvp.GITHUB, mvp.BLOG] * 2


def test_restart_after_tool_started_preserves_unknown_effect(capabilities, monkeypatch):
    fixture = capabilities
    planner = mvp.SequencePlanner(PlanCandidate("tool", "gmail", "gmail.read"))
    store = HarnessStore(fixture.db)
    gateway = HarnessGateway(fixture.harness(planner, store=store))
    session = gateway.create_session("user")

    def stop_after_read(request, lease):
        fixture.mail.calls.append("list")
        raise KeyboardInterrupt("synthetic process stop before the tool receipt")

    monkeypatch.setattr(fixture.mail, "list_messages", stop_after_read)
    with pytest.raises(KeyboardInterrupt, match="synthetic process stop"):
        gateway.interactive(session, "user", "查看今天邮件")
    task, state = fixture.db.execute("SELECT task_id,state FROM harness_tasks").fetchone()
    assert state == "tool_inflight"
    before = [("task.created", "ready", None, None), ("plan.proposed", "tool", "gmail.read", None),
              ("tool.started", "running", "gmail.read", None)]
    assert events(store, task) == before
    db_file = fixture.db.execute("PRAGMA database_list").fetchone()["file"]
    with closing(connect(db_file)) as reopened:
        durable_store = HarnessStore(reopened)
        recovered_planner = mvp.SequencePlanner()
        recovered = HarnessGateway(fixture.harness(recovered_planner, store=durable_store))
        reply = recovered.resume(session, "user", task)
        assert (reply.task_id, reply.state, reply.text) == (task, "blocked", "执行效果未确认，需要人工检查。")
        assert events(durable_store, task) == before + [("task.finished", "blocked", None, "unknown_effect")]
        checkpoint = durable_store.task(task)
        payload = json.loads(checkpoint["payload_json"])
        assert (checkpoint["state"], payload["tool_count"], payload["call_refs"],
                payload["observations"]) == ("blocked", 1, [], [])
        assert not recovered_planner.contexts
    assert len(planner.contexts) == 1
    assert fixture.mail.calls == ["list"]
    assert fixture.public.calls == []


def fund(db, project_id, client):
    start, end = utc_text(mvp.NOW - timedelta(minutes=1)), utc_text(mvp.NOW + timedelta(hours=1))
    stamp = utc_text(mvp.NOW)
    for scope, project in (("user", None), ("project", project_id)):
        terms = dict(scope_type=scope, project_id=project, exact_model_identity=project_model_identity(client),
                     starts_at=start, expires_at=end, max_calls=10, max_per_call_amount="0.04",
                     max_window_amount="0.40", currency="USD", version=1)
        grant = "fixture-grant-" + scope
        db.execute("""INSERT INTO automation_grants
            (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,status,
             valid_from_at,expires_at,confirmed_at,created_at,updated_at)
            VALUES (?,?,'user',?,'{}','Asia/Shanghai','active',?,?,?,?,?)""",
                   (grant, BUDGET_GRANT, json.dumps(terms), start, end, stamp, stamp, stamp))
        activate_budget(db, grant, mvp.NOW)


def test_timeout_retains_first_receipt_after_worker_exit_and_exact_message_replay(tmp_path, monkeypatch):
    db_file = tmp_path / "budget.sqlite3"
    provider = budgets.FakeProvider()
    client = budgets.FakeClient(provider, provider_id="mock", model_id=provider.model)
    executor = orchestration.ControlledExecutor()
    entered, release = Event(), Event()
    workers = []

    def wait_for_release():
        workers.append(current_thread())
        entered.set()
        release.wait()

    provider.before_complete = wait_for_release

    class DeadlineQueue(queue.Queue):
        def get(self, *, timeout):
            assert timeout == client.timeout
            assert entered.wait(10), "The admitted fake provider did not start"
            raise queue.Empty

    monkeypatch.setattr("runtime.harness.llm_client.queue", SimpleNamespace(Queue=DeadlineQueue, Empty=queue.Empty))
    with closing(connect(db_file)) as db:
        init_db(db)
        scope = ScopeStore(db)
        project = scope.create("user", "合成项目")
        scope.select("user", project.project_id)
        identity = project_model_identity(client)
        code = scope.preview_model_access("user", project.project_id, identity)
        assert scope.confirm_model_access("user", project.project_id, identity, code)
        fund(db, project.project_id, client)
        with ChannelOrchestrationRuntime(db_file, executor, lambda conn: budgets.make_agent(conn, "user", client),
                                         lambda *args: None) as runtime:
            gateway = runtime.gateway(db, (LocalMockAdapter({"owner": "user"}, channel="cli"),), user_ref="user")
            message = dict(sender_ref="owner", conversation_ref="owner", text="请规划回复",
                           message_id="timeout-baseline", received_at=mvp.NOW.isoformat())
            try:
                reply = gateway.receive("cli", message)
                assert (reply.status, reply.text) == ("blocked", "暂时无法规划此任务。")
                row, = db.execute("SELECT * FROM conversation_model_calls").fetchall()
                assert (row["call_ordinal"], row["call_stage"], row["reserved_amount"], row["currency"],
                        row["status"], row["outcome"], row["actual_cost"], row["normalized_usage"]) == (
                    1, "planner", "0.04", "USD", "unknown", "timeout", None, None)
                assert row["reserved_at"] == row["dispatched_at"] == row["settled_at"] == utc_text(mvp.NOW)
                assert row["user_budget_id"] and row["project_budget_id"]
            finally:
                release.set()
                for worker in workers:
                    worker.join(timeout=10)
                    assert not worker.is_alive()

            assert gateway.receive("cli", message) == reply
            assert len(provider.preflights) == len(provider.calls) == 1
            assert executor.calls == []
            assert events(HarnessStore(db), reply.task_ref) == [
                ("task.created", "ready", None, None),
                ("model.route", "failed", provider.model, "provider_unavailable"),
                ("task.finished", "blocked", None, "planner_unavailable")]
            assert list(map(dict, db.execute("SELECT * FROM conversation_model_calls"))) == [dict(row)]
            msg = db.execute("SELECT status,response_json FROM conversation_messages WHERE message_id=?",
                             (message["message_id"],)).fetchone()
            assert (msg["status"], json.loads(msg["response_json"])["text"]) == ("completed", reply.text)
