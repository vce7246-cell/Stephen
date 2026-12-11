"""Task Skill, Harness, Scheduler and WeCom notification integration."""

import base64
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from runtime.__main__ import tick
from runtime.conversation import ConversationGateway, ConversationStore, LocalMockAdapter
from runtime.conversation.wecom import WeComConfig
from runtime.conversation.wecom_dev import create_app
from runtime.core.clock import utc_text
from runtime.database.connection import connect, init_db
from runtime.database.repositories import Repository
from runtime.harness import Harness, HarnessGateway, HarnessStore, MockPlanner
from runtime.memory.store import MemoryStore
from runtime.notifications.channels.wecom import wecom_channel_registry
from runtime.scheduler.service import Scheduler
from runtime.tasks.capability import TaskCapability, TaskConnection
from runtime.tasks.planner import TaskPlanner
from runtime.tasks.store import TaskStore


NOW = datetime(2026, 10, 2, 1, 0, tzinfo=timezone.utc)


class RecordingOutbound:
    def __init__(self):
        self.calls = []

    def send_text(self, recipient, message):
        self.calls.append((recipient, message))


def wecom_config():
    return WeComConfig("corp", 1, "callback", base64.b64encode(b"x" * 32).decode()[:-1],
                       "secret", {"member": "user"})


class PersonalTaskTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / "tasks.sqlite3")
        init_db(self.db)
        self.repo = Repository(self.db)
        self.db.execute("""INSERT INTO automation_grants
            (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
             status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
            VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""", (
            "task-grant", "personal-task-reminder", "user",
            json.dumps({"version": 1, "capabilities": ["task-manage"]}),
            json.dumps({"version": 1, "channels": ["wecom"]}), "Asia/Shanghai",
            utc_text(NOW - timedelta(days=1)), utc_text(NOW + timedelta(days=30)),
            utc_text(NOW), utc_text(NOW), utc_text(NOW)))
        self.store = TaskStore(self.db)
        capability = TaskCapability(self.repo, TaskConnection(
            "user", "task-grant", "Asia/Shanghai"), clock=lambda: NOW)
        harness = Harness(TaskPlanner(MockPlanner()), tasks=capability,
                          store=HarnessStore(self.db))
        self.gateway = ConversationGateway(HarnessGateway(harness), ConversationStore(self.db),
                                           (LocalMockAdapter({"alice": "user"}),))

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def send(self, text, message_id):
        return self.gateway.receive("local", {
            "message_id": message_id, "sender_ref": "alice",
            "conversation_ref": "tasks", "text": text,
            "received_at": utc_text(NOW)})

    def test_create_list_complete_and_cancel(self):
        self.assertEqual("completed", self.send("明天下午3点提醒我提交报告", "a").status)
        task = self.store.list_pending("user")[0]
        self.assertEqual("提交报告", task.title)
        self.assertEqual("2026-10-03T07:00:00+00:00", task.due_time)
        self.assertEqual("user_explicit", task.source)
        self.assertIn("提交报告", self.send("我还有什么待办？", "b").text)
        self.assertEqual("completed", self.send("完成提交报告", "c").status)
        self.assertEqual("completed", self.store.get("user", task.task_id).status)
        self.assertIsNotNone(self.store.get("user", task.task_id).completed_at)
        self.send("明天下午4点提醒我准备面试", "d")
        self.assertEqual("completed", self.send("取消提醒", "e").status)
        self.assertEqual("cancelled", self.store.get(
            "user", self.db.execute("SELECT task_id FROM personal_tasks WHERE title='准备面试'").fetchone()[0]
        ).status)
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM memories").fetchone()[0])

    def test_scheduler_delivers_once_through_notification_framework(self):
        self.send("明天下午3点提醒我提交报告", "a")
        due = datetime(2026, 10, 3, 7, tzinfo=timezone.utc)
        outbound = RecordingOutbound()
        channels = wecom_channel_registry(wecom_config(), outbound)
        self.assertEqual([], tick(self.repo, due - timedelta(minutes=1),
                                  channels=channels)["created_events"])
        result = tick(self.repo, due, channels=channels)
        self.assertEqual("succeeded", result["processed"][0]["outcome"])
        self.assertEqual([("member", "提醒：提交报告")], outbound.calls)
        self.assertEqual("delivered", self.db.execute(
            "SELECT status FROM notification_deliveries").fetchone()[0])
        tick(self.repo, due + timedelta(minutes=1), channels=channels)
        self.assertEqual(1, len(outbound.calls))

    def test_duplicate_prevention_and_user_isolation(self):
        first = self.send("明天下午3点提醒我提交报告", "a")
        self.assertEqual(first, self.send("明天下午3点提醒我提交报告", "a"))
        self.assertIn("已存在相同", self.send("明天下午3点提醒我提交报告", "b").text)
        self.assertEqual(1, self.db.execute("SELECT COUNT(*) FROM personal_tasks").fetchone()[0])
        self.assertEqual(1, self.db.execute("SELECT COUNT(*) FROM schedules").fetchone()[0])
        task = self.store.list_pending("user")[0]
        self.assertEqual((), self.store.list_pending("other"))
        self.assertIsNone(self.store.get("other", task.task_id))
        self.assertFalse(self.store.change_status("other", task.task_id, "completed", NOW))

    def test_missing_or_ambiguous_time_and_target_require_clarification(self):
        for index, text in enumerate(("下周提醒我准备面试", "提醒我以后学习", "提醒我提交报告")):
            self.assertEqual("waiting_input", self.send(text, f"q{index}").status)
        self.assertEqual((), self.store.list_pending("user"))
        self.send("明天下午3点提醒我提交报告", "a")
        self.send("明天下午4点提醒我准备面试", "b")
        self.assertEqual("waiting_input", self.send("取消提醒", "c").status)
        self.assertEqual(2, len(self.store.list_pending("user")))

    def test_explicit_relative_minutes_create_one_shot_schedule(self):
        response = self.send("3分钟后提醒我测试个人助理", "relative")
        self.assertEqual("completed", response.status)
        task = self.store.list_pending("user")[0]
        self.assertEqual("测试个人助理", task.title)
        self.assertEqual(utc_text(NOW + timedelta(minutes=3)), task.due_time)
        schedule = self.db.execute("SELECT * FROM schedules WHERE schedule_id=?",
                                   (f"task:{task.task_id}",)).fetchone()
        self.assertEqual(task.due_time, schedule["next_run_at"])
        self.assertEqual("once", schedule["expression"])

    def test_list_marks_overdue_tasks_and_migrates_state(self):
        self.send("明天下午3点提醒我提交报告", "first")
        self.send("后天下午3点提醒我准备面试", "second")
        first = self.store.list_pending("user")[0]
        self.db.execute("UPDATE schedules SET enabled=0 WHERE schedule_id=?",
                        (f"task:{first.task_id}",))
        capability = TaskCapability(self.repo, TaskConnection(
            "user", "task-grant", "Asia/Shanghai"),
            clock=lambda: NOW + timedelta(hours=31))
        reply = capability.ask("我还有什么待办？")
        self.assertEqual("success", reply.status)
        self.assertIn("提交报告｜10-03 15:00｜已过期｜提醒已停用", reply.text)
        self.assertIn("准备面试｜10-04 15:00｜ID：", reply.text)
        self.assertIn("已停用的提醒不会自动补发", reply.text)
        self.assertEqual("expired", self.store.get("user", first.task_id).status)

    def test_expired_task_can_be_deferred_and_schedule_is_reenabled(self):
        self.send("明天下午3点提醒我提交报告", "first")
        task = self.store.list_pending("user")[0]
        capability = TaskCapability(self.repo, TaskConnection(
            "user", "task-grant", "Asia/Shanghai"),
            clock=lambda: NOW + timedelta(days=2))
        self.assertEqual("success", capability.ask(
            "延期提醒后天下午4点提交报告").status)
        updated = self.store.get("user", task.task_id)
        self.assertEqual("pending", updated.status)
        self.assertEqual("2026-10-06T08:00:00+00:00", updated.due_time)
        self.assertEqual(1, self.db.execute(
            "SELECT enabled FROM schedules WHERE schedule_id=?",
            (f"task:{task.task_id}",)).fetchone()[0])

    def test_expired_task_can_be_cancelled(self):
        self.send("明天下午3点提醒我提交报告", "first")
        capability = TaskCapability(self.repo, TaskConnection(
            "user", "task-grant", "Asia/Shanghai"),
            clock=lambda: NOW + timedelta(days=2))
        self.assertEqual("success", capability.ask("取消提醒提交报告").status)
        self.assertEqual("cancelled", self.db.execute(
            "SELECT status FROM personal_tasks").fetchone()[0])

    def test_deferred_enqueued_task_gets_a_distinct_event_and_run(self):
        due = NOW + timedelta(minutes=3)
        task, _ = self.store.create("user", "task-grant", "报告", due, "Asia/Shanghai", NOW)
        schedule = f"task:{task.task_id}"
        def enqueue(at):
            ref = self.repo.enqueue_due_task(schedule, at)
            self.assertIsNotNone(ref)
            event = self.repo.one("event_inbox", "event_id", ref)
            return self.repo.get_or_create_run(event, at)["run_id"]
        first = enqueue(due)
        later = due + timedelta(hours=1)
        self.store.reconcile("user", due)
        self.assertTrue(self.store.defer("user", task.task_id, later, "Asia/Shanghai", due))
        self.assertNotEqual(first, enqueue(later))
        self.assertIsNone(self.repo.enqueue_due_task(schedule, later))

    def test_archive_boundary_and_repeated_reads(self):
        due = NOW + timedelta(minutes=1)
        task, _ = self.store.create("user", "task-grant", "报告", due, "Asia/Shanghai", NOW)
        boundary = due + timedelta(days=7)
        self.assertEqual("expired", self.store.list_open("user", boundary - timedelta(seconds=1))[0].status)
        self.assertEqual((), self.store.list_open("user", boundary))
        writes = self.db.total_changes
        self.assertEqual((), self.store.list_open("user", boundary + timedelta(days=1)))
        self.assertEqual(writes, self.db.total_changes)
        self.assertEqual(utc_text(boundary), self.store.get("user", task.task_id).archived_at)

    def test_expired_task_is_archived_after_seven_days_and_kept_in_history(self):
        self.send("明天下午3点提醒我提交报告", "first")
        task = self.store.list_pending("user")[0]
        capability = TaskCapability(self.repo, TaskConnection(
            "user", "task-grant", "Asia/Shanghai"),
            clock=lambda: NOW + timedelta(days=9))
        self.assertIn("没有待办", capability.ask("我还有什么待办？").text)
        row = self.db.execute(
            "SELECT status, archived_at FROM personal_tasks WHERE task_id=?",
            (task.task_id,)).fetchone()
        self.assertEqual("expired", row["status"])
        self.assertIsNotNone(row["archived_at"])
        self.assertEqual(1, self.db.execute(
            "SELECT COUNT(*) FROM personal_tasks WHERE task_id=?", (task.task_id,)).fetchone()[0])

    def test_grant_revocation_blocks_create_and_expires_due_task(self):
        self.send("明天下午3点提醒我提交报告", "a")
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='task-grant'")
        self.assertEqual("blocked", self.send("明天下午4点提醒我准备面试", "b").status)
        self.assertEqual(1, len(self.store.list_pending("user")))
        due = datetime(2026, 10, 3, 7, tzinfo=timezone.utc)
        self.assertEqual([], Scheduler(self.repo).tick(due))
        self.assertEqual("expired", self.db.execute(
            "SELECT status FROM personal_tasks").fetchone()[0])

    def test_cancel_after_scheduler_event_suppresses_delivery(self):
        self.send("明天下午3点提醒我提交报告", "a")
        due = datetime(2026, 10, 3, 7, tzinfo=timezone.utc)
        self.assertEqual(1, len(Scheduler(self.repo).tick(due)))
        task = self.store.list_pending("user")[0]
        self.store.change_status("user", task.task_id, "cancelled", due)
        outbound = RecordingOutbound()
        result = tick(self.repo, due, channels=wecom_channel_registry(
            wecom_config(), outbound))
        self.assertEqual("succeeded_silent", result["processed"][0]["outcome"])
        self.assertEqual([], outbound.calls)

    def test_task_grant_stays_minimum_scope_and_duplicate_keeps_original_binding(self):
        self.send("明天下午3点提醒我提交报告", "a")
        self.db.execute("""INSERT INTO automation_grants
            (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
             status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
            SELECT 'new-task-grant',workflow_id,user_ref,scope_json,notification_scope_json,
                   timezone,status,valid_from_at,expires_at,confirmed_at,created_at,updated_at
            FROM automation_grants WHERE grant_id='task-grant'""")
        alternate = TaskCapability(self.repo, TaskConnection(
            "user", "new-task-grant", "Asia/Shanghai"), clock=lambda: NOW)
        self.assertEqual("needs_input", alternate.ask(
            "明天下午3点提醒我提交报告").status)
        self.assertEqual("task-grant", self.db.execute(
            "SELECT grant_id FROM personal_tasks").fetchone()[0])
        self.assertEqual("task-grant", self.db.execute(
            "SELECT automation_grant_id FROM schedules").fetchone()[0])
        self.db.execute("UPDATE automation_grants SET scope_json=? WHERE grant_id='new-task-grant'",
                        (json.dumps({"version": 1, "capabilities":
                                     ["task-manage", "gmail-read"]}),))
        self.assertEqual("authorization_required", alternate.ask(
            "明天下午4点提醒我准备面试").status)
        self.assertEqual(1, self.db.execute("SELECT COUNT(*) FROM personal_tasks").fetchone()[0])

    def test_wecom_runtime_binds_task_skill_only_with_explicit_grant(self):
        class NoModelCalls:
            def complete_plan(self, request):
                raise AssertionError("task intent should be deterministic")

            def complete_response(self, request):
                raise AssertionError("response model not needed")

        path = Path(self.db.execute("PRAGMA database_list").fetchone()["file"])
        with patch("runtime.conversation.wecom_dev.WeComConfig.from_environment",
                   return_value=wecom_config()), patch(
                       "runtime.conversation.wecom_dev.model_client",
                       return_value=NoModelCalls()), patch(
                           "runtime.tasks.capability.datetime", wraps=datetime) as task_clock:
            task_clock.now.return_value = NOW
            _, service = create_app(path, None, task_grant_id="task-grant")
            gateway = service.gateway_factory()
        try:
            self.assertEqual({"task.create", "task.list", "task.complete", "task.cancel", "task.defer"},
                             set(gateway.agent.harness._bindings))
            self.assertIsInstance(gateway.agent.harness.planner, TaskPlanner)
        finally:
            gateway.agent.harness.store.db.close()


if __name__ == "__main__":
    unittest.main()
