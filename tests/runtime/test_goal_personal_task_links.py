"""Goal-dedicated versus independent personal Task reminder boundaries."""

import base64
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from runtime.__main__ import tick
from runtime.conversation.wecom import WeComConfig
from runtime.core.clock import utc_text
from runtime.database.connection import connect, init_db
from runtime.database.repositories import Repository
from runtime.goals.personal_task_links import GoalPersonalTaskLinks
from runtime.goals.gateway import GoalGateway
from runtime.goals.store import GoalStore
from runtime.notifications.channels.wecom import wecom_channel_registry
from runtime.scheduler.service import Scheduler
from runtime.tasks.store import TaskStore


class Outbound:
    def __init__(self):
        self.calls = []

    def send_text(self, recipient, message):
        self.calls.append((recipient, message))


class GoalPersonalTaskLinkTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / "links.sqlite3")
        init_db(self.db)
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.due = self.now + timedelta(days=2)
        self.db.execute("""INSERT INTO automation_grants
            (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
             status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
            VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""", (
            "grant", "personal-task-reminder", "alice",
            json.dumps({"version": 1, "capabilities": ["task-manage"]}),
            json.dumps({"version": 1, "channels": ["wecom"]}), "Asia/Shanghai",
            utc_text(self.now - timedelta(days=1)), utc_text(self.now + timedelta(days=30)),
            utc_text(self.now), utc_text(self.now), utc_text(self.now)))
        self.goals = GoalStore(self.db)
        goal = self.goals.create("alice", "发布报告")
        self.goal_id = goal.goal_id[:8]
        for field, value in (("success_criteria", "报告验收"),
                             ("deadline_note", "无期限"), ("review_rhythm", "手动复查")):
            self.goals.set_field("alice", self.goal_id, field, value)
        self.goals.confirm("alice", self.goal_id)
        self.tasks = TaskStore(self.db)
        self.dedicated, _ = self.tasks.create("alice", "grant", "目标专属", self.due,
                                              "Asia/Shanghai", self.now)
        self.reference, _ = self.tasks.create("alice", "grant", "独立任务", self.due,
                                              "Asia/Shanghai", self.now)
        self.links = GoalPersonalTaskLinks(self.db, self.goals)
        self.assertTrue(self.links.link("alice", self.goal_id, self.dedicated.task_id, "dedicated"))
        self.assertTrue(self.links.link("alice", self.goal_id, self.reference.task_id, "reference"))
        self.repo = Repository(self.db)
        outbound = Outbound()
        self.outbound = outbound
        config = WeComConfig("corp", 1, "callback", base64.b64encode(b"x" * 32).decode()[:-1],
                             "secret", {"member": "alice"})
        self.channels = wecom_channel_registry(config, outbound)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def test_authenticated_link_command_describes_independent_reference(self):
        class Agent:
            harness = None
        gateway = GoalGateway(Agent(), self.goals)
        state, message = gateway._handle(
            "alice", f"关联个人任务 {self.goal_id} {self.reference.task_id} 参考")
        self.assertEqual("completed", state)
        self.assertIn("独立参考提醒继续", message)
        state, _ = gateway._handle(
            "bob", f"关联个人任务 {self.goal_id} {self.dedicated.task_id} 专属")
        self.assertEqual("waiting_input", state)
        self.assertIn("独立参考", gateway._format(self.goals.get("alice", self.goal_id)))

    def test_pause_resume_and_terminate_only_affect_dedicated_task(self):
        self.assertFalse(self.links.link("bob", self.goal_id, self.dedicated.task_id, "reference"))
        self.assertFalse(self.links.link("alice", self.goal_id, self.reference.task_id, "dedicated"))
        self.goals.pause("alice", self.goal_id)
        self.assertFalse(self.repo.goal_task_allowed(self.dedicated.task_id))
        self.assertTrue(self.repo.goal_task_allowed(self.reference.task_id))
        self.assertEqual(0, self.db.execute("SELECT enabled FROM schedules WHERE schedule_id=?",
                          (f"task:{self.dedicated.task_id}",)).fetchone()[0])
        self.assertEqual(1, self.db.execute("SELECT enabled FROM schedules WHERE schedule_id=?",
                          (f"task:{self.reference.task_id}",)).fetchone()[0])
        self.goals.resume("alice", self.goal_id)
        self.assertTrue(self.repo.goal_task_allowed(self.dedicated.task_id))
        self.assertEqual(1, self.db.execute("SELECT enabled FROM schedules WHERE schedule_id=?",
                          (f"task:{self.dedicated.task_id}",)).fetchone()[0])
        self.goals.request_termination("alice", self.goal_id)
        self.goals.terminate("alice", self.goal_id)
        self.assertEqual("cancelled", self.tasks.get("alice", self.dedicated.task_id).status)
        self.assertEqual("pending", self.tasks.get("alice", self.reference.task_id).status)

    def test_resume_expires_overdue_dedicated_reminder_without_touching_reference(self):
        self.goals.pause("alice", self.goal_id)
        self.db.execute("UPDATE personal_tasks SET due_time=? WHERE task_id=?",
                        (utc_text(self.now - timedelta(days=1)), self.dedicated.task_id))
        self.goals.resume("alice", self.goal_id)
        self.assertEqual("expired", self.tasks.get("alice", self.dedicated.task_id).status)
        self.assertEqual("pending", self.tasks.get("alice", self.reference.task_id).status)
        self.assertEqual(0, self.db.execute("SELECT enabled FROM schedules WHERE schedule_id=?",
                          (f"task:{self.dedicated.task_id}",)).fetchone()[0])

    def test_queued_dedicated_reminder_is_cancelled_after_pause(self):
        self.assertEqual(2, len(Scheduler(self.repo).tick(self.due)))
        self.goals.pause("alice", self.goal_id)
        processed = tick(self.repo, self.due, channels=self.channels)["processed"]
        self.assertEqual({"cancelled", "succeeded"}, {row["outcome"] for row in processed})
        self.assertEqual([("member", "提醒：独立任务")], self.outbound.calls)
        self.assertEqual("pending", self.tasks.get("alice", self.dedicated.task_id).status)


if __name__ == "__main__":
    unittest.main()
