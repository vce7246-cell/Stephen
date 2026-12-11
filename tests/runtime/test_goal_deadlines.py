"""Deadline authorization gates use synthetic Goals, Grants and a controlled clock."""

import unittest
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from tests.runtime.test_goal_review_workflow import GoalReviewWorkflowTests, ReviewedAgent, RecordingOutbound


class GoalDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.fixture = GoalReviewWorkflowTests("test_explicit_approval_is_scoped_single_use_and_revocable")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.db, self.goals = self.fixture.db, self.fixture.goals
        self.reviews, self.repo = self.fixture.reviews, self.fixture.repository
        self.gid = self.fixture.short_id

    def replan(self, deadline):
        self.goals.set_field("user-a", self.gid, "deadline_note", deadline)
        self.goals.confirm("user-a", self.gid)
        self.reviews.create_schedule_request("user-a", self.gid, "daily", None, "09:00", "Asia/Shanghai")

    def authorization(self, deadline):
        self.replan(deadline)
        schedule = self.fixture.activate()
        row = self.db.execute("SELECT * FROM goal_review_authorizations WHERE schedule_id=?", (schedule,)).fetchone()
        return schedule, row["grant_id"]

    def test_expired_goal_cannot_obtain_new_review_authorization(self):
        self.replan("2020-01-01T00:00:00+08:00")
        self.assertIsNone(self.reviews.preview_authorization("user-a", self.gid))
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM automation_grants").fetchone()[0])

    def test_existing_authorization_is_blocked_at_goal_deadline(self):
        deadline = datetime.now(timezone.utc) + timedelta(minutes=30)
        schedule, grant = self.authorization(deadline.isoformat())
        self.assertTrue(self.repo.valid_goal_review(schedule, grant, self.fixture.goal.goal_id,
                                                   deadline - timedelta(seconds=1)))
        self.assertFalse(self.repo.valid_goal_review(schedule, grant, self.fixture.goal.goal_id, deadline))
        self.assertFalse(self.repo.valid_goal_review(schedule, grant, self.fixture.goal.goal_id,
                                                    deadline + timedelta(seconds=1), notification=True))

    def test_equivalent_offset_times_and_boundary_have_identical_results(self):
        from runtime.core.goal_deadlines import deadline_state
        boundary = datetime(2030, 1, 1, tzinfo=timezone.utc)
        for note in ("2030-01-01T00:00:00Z", "2030-01-01T08:00:00+08:00", "2029-12-31T19:00:00-05:00"):
            with self.subTest(note=note):
                self.assertEqual("future", deadline_state(note, boundary - timedelta(microseconds=1)))
                self.assertEqual("expired", deadline_state(note, boundary))
                self.assertEqual("expired", deadline_state(note, boundary + timedelta(seconds=1)))

    def test_no_deadline_authorization_still_works(self):
        schedule, grant = self.authorization("无期限")
        self.assertTrue(self.repo.valid_goal_review(schedule, grant, self.fixture.goal.goal_id,
                                                   datetime.now(timezone.utc)))

    def test_unset_deadline_is_not_expired_or_implicitly_unlimited(self):
        from runtime.core.goal_deadlines import deadline_state
        from runtime.goals.store import GoalStore
        now = datetime.now(timezone.utc)
        for note in (None, "", "   "):
            self.assertEqual("unset", deadline_state(note, now))
        goal = self.goals.create("user-a", "待确认期限")
        self.goals.set_field("user-a", goal.goal_id[:8], "success_criteria", "用户核对")
        self.goals.set_field("user-a", goal.goal_id[:8], "review_rhythm", "手动")
        confirmed, error = self.goals.confirm("user-a", goal.goal_id[:8])
        self.assertIsNone(confirmed)
        self.assertIn("期限", error)
        self.assertEqual("pending_confirmation", GoalStore(self.db).lifecycle("user-a", goal.goal_id[:8]))

    def test_ambiguous_legacy_deadlines_are_preserved_and_need_confirmation(self):
        from runtime.core.goal_deadlines import deadline_state
        from runtime.goals.gateway import GoalGateway
        from runtime.conversation.control import ControlAgent
        for note in ("本月底", "明年完成", "2030-01-01", "2030-01-01T12:00:00", "none", "2030-02-30T12:00:00Z"):
            with self.subTest(note=note):
                self.replan(note)
                self.assertEqual("unconfirmed", deadline_state(note, datetime.now(timezone.utc)))
                self.assertIsNone(self.reviews.preview_authorization("user-a", self.gid))
                self.assertEqual(note, self.goals.get("user-a", self.gid).deadline_note)
                gateway = GoalGateway(ControlAgent(self.db), self.goals)
                self.assertIn("期限待确认", gateway._format(self.goals.get("user-a", self.gid)))

    def test_naive_comparison_clock_is_rejected(self):
        from runtime.core.goal_deadlines import deadline_state
        with self.assertRaises(ValueError):
            deadline_state("2030-01-01T00:00:00Z", datetime(2029, 1, 1))

    def test_cli_ambiguous_deadline_cannot_create_approval(self):
        from runtime.cli.__main__ import execute
        from runtime.cli.state import control_revision
        self.replan("本月")
        command = f"预览目标复查授权 {self.gid}"
        response, _ = execute(self.db, "user-a", "S-1-5-21-123-456-789-1001", command,
                              "deadline-approval-01", command, expected_mode="personal",
                              expected_state=control_revision(self.db, "user-a"))
        self.assertEqual("waiting_input", response.status)
        self.assertIn("模糊期限须先确认", response.text)
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM goal_review_approvals").fetchone()[0])

    def test_preview_does_not_allow_confirmation_after_deadline(self):
        boundary = datetime.now(timezone.utc) + timedelta(minutes=1)
        self.replan(boundary.isoformat())
        code, _ = self.reviews.preview_authorization("user-a", self.gid)
        with patch("runtime.goals.reviews.datetime", wraps=datetime) as clock:
            clock.now.return_value = boundary + timedelta(seconds=1)
            self.assertIsNone(self.reviews.confirm_authorization("user-a", code))
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM automation_grants").fetchone()[0])

    def test_extension_revokes_old_grant_and_requires_new_explicit_approval(self):
        schedule, grant = self.authorization((datetime.now(timezone.utc) + timedelta(days=2)).isoformat())
        original = dict(self.repo.one("automation_grants", "grant_id", grant))
        self.replan((datetime.now(timezone.utc) + timedelta(days=180)).isoformat())
        revoked = self.repo.one("automation_grants", "grant_id", grant)
        self.assertEqual("revoked", revoked["status"])
        self.assertEqual(original["scope_json"], revoked["scope_json"])
        self.assertEqual(original["expires_at"], revoked["expires_at"])
        self.assertFalse(self.repo.valid_goal_review(schedule, grant, self.fixture.goal.goal_id,
                                                    datetime.now(timezone.utc)))
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM automation_grants WHERE status='active'").fetchone()[0])
        new_schedule = self.fixture.activate()
        row = self.db.execute("SELECT grant_id FROM goal_review_authorizations WHERE schedule_id=?", (new_schedule,)).fetchone()
        new = self.repo.one("automation_grants", "grant_id", row["grant_id"])
        self.assertNotEqual(grant, new["grant_id"])
        self.assertEqual(json.loads(original["scope_json"])["capabilities"], json.loads(new["scope_json"])["capabilities"])
        self.assertEqual(original["notification_scope_json"], new["notification_scope_json"])
        self.assertEqual(timedelta(days=90), datetime.fromisoformat(new["expires_at"]) - datetime.fromisoformat(new["confirmed_at"]))

    def test_expired_resume_is_manual_takeover_not_autonomous_restart(self):
        from runtime.goals.gateway import GoalGateway
        from runtime.conversation.control import ControlAgent
        self.replan("2020-01-01T00:00:00+08:00")
        self.goals.pause("user-a", self.gid)
        resumed = self.goals.resume("user-a", self.gid)
        self.assertIsNotNone(resumed)
        self.assertEqual("blocked", self.goals.lifecycle("user-a", self.gid))
        self.assertIsNone(self.reviews.preview_authorization("user-a", self.gid))
        self.assertIsNotNone(self.reviews.record("user-a", self.gid, "blocked", "用户接管", "重新决定期限"))
        gateway = GoalGateway(ControlAgent(self.db), self.goals)
        self.assertIn("已逾期", gateway._format(resumed))
        self.assertIn("人工接管", gateway._format(resumed))

    def test_pause_then_resume_rechecks_newly_expired_deadline(self):
        boundary = datetime.now(timezone.utc) + timedelta(minutes=1)
        schedule, grant = self.authorization(boundary.isoformat())
        self.goals.pause("user-a", self.gid)
        with patch("runtime.goals.store.datetime", wraps=datetime) as clock:
            clock.now.return_value = boundary + timedelta(seconds=1)
            self.assertIsNotNone(self.goals.resume("user-a", self.gid))
            self.assertEqual("blocked", self.goals.lifecycle("user-a", self.gid))
        self.assertFalse(self.repo.valid_goal_review(schedule, grant, self.fixture.goal.goal_id,
                                                    boundary + timedelta(seconds=1)))
        self.assertEqual("revoked", self.repo.one("automation_grants", "grant_id", grant)["status"])

    def test_expired_goal_scheduler_does_not_invoke_agent_or_notify(self):
        from runtime.__main__ import tick
        schedule, _ = self.authorization((datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat())
        due = datetime.fromisoformat(self.repo.one("schedules", "schedule_id", schedule)["next_run_at"])
        # The next scheduled occurrence is deliberately beyond the short Goal deadline.
        agent, outbound = ReviewedAgent(), RecordingOutbound()
        tick(self.repo, due, agent=agent, channels=self.fixture.channels(outbound))
        self.assertEqual([], agent.calls)
        self.assertEqual([], outbound.calls)
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM event_inbox").fetchone()[0])

    def test_queued_review_is_stopped_if_deadline_passes_before_execution(self):
        from runtime.scheduler.service import Scheduler
        from runtime.__main__ import tick
        schedule, _ = self.authorization("无期限")
        due = datetime.fromisoformat(self.repo.one("schedules", "schedule_id", schedule)["next_run_at"])
        boundary = due + timedelta(minutes=1)
        schedule, _ = self.authorization(boundary.isoformat())
        self.assertEqual(1, len(Scheduler(self.repo).tick(due)))
        agent, outbound = ReviewedAgent(), RecordingOutbound()
        tick(self.repo, boundary, agent=agent, channels=self.fixture.channels(outbound))
        self.assertEqual([], agent.calls)
        self.assertEqual([], outbound.calls)
        self.assertEqual("cancelled", self.db.execute("SELECT status FROM workflow_runs").fetchone()[0])

    def test_expired_dedicated_reminders_stay_blocked_but_independent_tasks_continue(self):
        from tests.runtime.test_goal_personal_task_links import GoalPersonalTaskLinkTests
        from runtime.scheduler.service import Scheduler
        fixture = GoalPersonalTaskLinkTests("test_pause_resume_and_terminate_only_affect_dedicated_task")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        fixture.goals.set_field("alice", fixture.goal_id, "deadline_note", "2020-01-01T00:00:00Z")
        fixture.goals.confirm("alice", fixture.goal_id)
        fixture.goals.pause("alice", fixture.goal_id)
        fixture.goals.resume("alice", fixture.goal_id)
        self.assertFalse(fixture.repo.goal_task_allowed(fixture.dedicated.task_id, fixture.due))
        self.assertTrue(fixture.repo.goal_task_allowed(fixture.reference.task_id, fixture.due))
        events = Scheduler(fixture.repo).tick(fixture.due)
        self.assertEqual(1, len(events))
        self.assertEqual(fixture.reference.task_id, fixture.db.execute(
            "SELECT payload_ref FROM event_inbox").fetchone()[0])

    def test_expired_goal_manual_task_and_completion_remain_available(self):
        from runtime.goals.progress import GoalProgressStore
        from runtime.goals.tasks import GoalTaskStore
        self.replan("2020-01-01T00:00:00Z")
        self.goals.set_field("user-a", self.gid, "completion_mode", "direct")
        self.goals.confirm("user-a", self.gid)
        tasks = GoalTaskStore(self.db, self.goals)
        task = tasks.create("user-a", self.gid, "用户接管交付", "用户验收")
        self.assertIsNotNone(tasks.start("user-a", task.task_id[:8]))
        self.assertIsNotNone(tasks.add_user_evidence("user-a", task.task_id[:8], "人工交付已核对"))
        self.assertIsNone(tasks.complete("user-a", task.task_id[:8])[1])
        progress = GoalProgressStore(self.db, self.goals)
        self.assertTrue(progress.confirm_direct_evidence("user-a", self.gid, "用户接管后验收全部标准"))
        self.assertTrue(progress.request_completion("user-a", self.gid)[0])
        self.assertTrue(progress.complete("user-a", self.gid))
