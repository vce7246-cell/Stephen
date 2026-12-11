"""R3.1 regressions for elapsed-time and authenticated confirmation gates."""

import re
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from runtime.__main__ import tick
from runtime.cli.__main__ import execute, preview_control
from runtime.goals.store import GoalStore
from runtime.scope.store import ScopeStore
from tests.runtime.test_goal_dual_entry import GoalDualEntryTests
from tests.runtime.test_goal_followup_notifications import GoalFollowupTests


class R3GateFixTests(unittest.TestCase):
    def setUp(self):
        self.entry = GoalDualEntryTests()
        self.entry.setUp()
        self.addCleanup(self.entry.doCleanups)
        self.db = self.entry.db
        self.gid = self.entry.gid
        self.goals = self.entry.goals

    def phone(self, text, room="room-a"):
        return self.entry.phone(text, room=room)

    def code(self, response):
        return self.entry.code(response)

    def review_code(self, room="room-a"):
        response = self.phone("预览目标复查授权 " + self.gid, room)
        match = re.search(r"确认目标复查授权 ([0-9a-f]{8})", response.text)
        self.assertIsNotNone(match, response.text)
        return match[1]

    def grant_id(self):
        return self.db.execute("SELECT grant_id FROM goal_review_authorizations WHERE goal_id=?",
                               (self.entry.f.fixture.goal.goal_id,)).fetchone()[0]

    def elapsed_review(self, boundary, *, at_send=False, elapsed_seconds=20):
        fixture = self.entry.f.fixture
        due = datetime.fromisoformat(fixture.repository.one(
            "schedules", "schedule_id", fixture.schedule)["next_run_at"])
        limit = (due + timedelta(seconds=10)).isoformat()
        if boundary == "deadline":
            self.db.execute("UPDATE personal_goals SET deadline_note=? WHERE goal_id=?",
                            (limit, fixture.goal.goal_id))
        elif boundary == "grant":
            self.db.execute("UPDATE automation_grants SET expires_at=? WHERE grant_id=?",
                            (limit, self.grant_id()))
        clock = [0]
        agent, outbound = self.entry.f.agent, self.entry.f.outbound
        original = fixture.repository.mark_sending
        def mark_sending(*args, **kwargs):
            result = original(*args, **kwargs)
            clock[0] = elapsed_seconds
            return result
        if not at_send:
            agent.after = lambda: clock.__setitem__(0, elapsed_seconds)
        with patch("runtime.workflows.runner.monotonic", side_effect=lambda: clock[0]):
            with patch.object(fixture.repository, "mark_sending",
                              side_effect=mark_sending if at_send else original):
                result = tick(fixture.repository, due, agent=agent,
                              channels=fixture.channels(outbound))["processed"][0]
        return result, outbound

    def test_f01_deadline_crossed_during_review_blocks_send(self):
        result, outbound = self.elapsed_review("deadline")
        self.assertEqual([], outbound.calls)
        self.assertNotEqual("succeeded", result["outcome"])

    def test_f01_grant_expires_during_review_blocks_send(self):
        result, outbound = self.elapsed_review("grant")
        self.assertEqual([], outbound.calls)
        self.assertNotEqual("succeeded", result["outcome"])

    def test_f01_deadline_crossed_after_delivery_claim_blocks_send(self):
        _, outbound = self.elapsed_review("deadline", at_send=True)
        self.assertEqual([], outbound.calls)

    def test_f01_grant_expires_after_delivery_claim_blocks_send(self):
        _, outbound = self.elapsed_review("grant", at_send=True)
        self.assertEqual([], outbound.calls)

    def test_f01_before_deadline_and_grant_expiry_still_sends(self):
        for boundary in ("deadline", "grant"):
            # Each boundary uses its own pending notification and run.
            case = GoalFollowupTests(); case.setUp()
            try:
                previous = self.entry.f
                self.entry.f = case
                self.db = case.db
                self.elapsed_review(boundary, elapsed_seconds=5)
                self.assertEqual(1, len(case.outbound.calls))
            finally:
                case.doCleanups()
                self.entry.f = previous
                self.db = previous.db

    def test_f02_canonical_pause_requires_preview_then_confirmation(self):
        response = self.phone("暂停目标 " + self.gid)
        self.assertEqual("confirmed", self.goals.get("user-a", self.gid).status)
        self.assertEqual("waiting_input", response.status)
        self.assertIn("修订", response.text)
        self.phone("确认操作 " + self.code(response))
        self.assertEqual("paused", self.goals.get("user-a", self.gid).status)

    def test_f02_other_room_cannot_confirm_fixed_pause(self):
        code = self.code(self.phone("暂停目标 " + self.gid))
        self.phone("确认操作 " + code, "room-b")
        self.assertEqual("confirmed", self.goals.get("user-a", self.gid).status)
        self.phone("确认操作 " + code)
        self.assertEqual("paused", self.goals.get("user-a", self.gid).status)

    def test_f02_goal_change_invalidates_fixed_command_preview(self):
        code = self.code(self.phone("暂停目标 " + self.gid))
        self.goals.set_field("user-a", self.gid, "review_rhythm", "每周人工复查")
        self.phone("确认操作 " + code)
        self.assertNotEqual("paused", self.goals.get("user-a", self.gid).status)

    def test_f02_canonical_edit_does_not_mutate_until_confirmed(self):
        original = self.goals.get("user-a", self.gid).title
        preview = self.phone("设置目标 " + self.gid + " 名称：新目标名称")
        self.assertEqual(original, self.goals.get("user-a", self.gid).title)
        self.phone("确认操作 " + self.code(preview))
        self.assertEqual("新目标名称", self.goals.get("user-a", self.gid).title)

    def test_f02_resume_requires_confirmation_without_restoring_grants(self):
        self.goals.pause("user-a", self.gid)
        preview = self.phone("恢复目标 " + self.gid)
        self.assertEqual("paused", self.goals.get("user-a", self.gid).status)
        self.phone("确认操作 " + self.code(preview))
        self.assertEqual("confirmed", self.goals.get("user-a", self.gid).status)
        self.assertEqual("revoked", self.db.execute("SELECT status FROM automation_grants WHERE grant_id=?",
                                                   (self.grant_id(),)).fetchone()[0])

    def test_f02_project_pause_uses_same_confirmation_gate(self):
        scopes = ScopeStore(self.db)
        project = scopes.create("user-a", "Gate project")
        scopes.select("user-a", project.project_id)
        goals = GoalStore(self.db, project.project_id)
        goal = goals.create("user-a", "Project goal")
        gid = goal.goal_id[:8]
        for field, value in (("success_criteria", "完成标准"), ("deadline_note", "无期限"),
                             ("review_rhythm", "手动复查")):
            goals.set_field("user-a", gid, field, value)
        goals.confirm("user-a", gid)
        preview = self.phone("暂停目标 " + gid)
        self.assertEqual("confirmed", goals.get("user-a", gid).status)
        self.phone("确认操作 " + self.code(preview))
        self.assertEqual("paused", goals.get("user-a", gid).status)

    def test_f02_cli_explicit_preview_and_confirmation_remain_valid(self):
        command = "暂停目标 " + self.gid
        _, scope, state, target = preview_control(self.db, "user-a", command)
        self.assertIn(self.gid, target)
        result, _ = execute(self.db, "user-a", self.entry.sender, command, uuid4().hex, command,
                            expected_mode=scope, expected_state=state)
        self.assertEqual("completed", result.status)
        self.assertEqual("paused", self.goals.get("user-a", self.gid).status)

    def test_f03_cross_room_review_code_rejected_without_consuming_original(self):
        original = self.grant_id()
        code = self.review_code()
        rejected = self.phone("确认目标复查授权 " + code, "room-b")
        self.assertEqual(original, self.grant_id())
        self.assertNotEqual("completed", rejected.status)
        accepted = self.phone("确认目标复查授权 " + code)
        self.assertEqual("completed", accepted.status)
        self.assertNotEqual(original, self.grant_id())

    def test_f03_new_room_fresh_preview_and_confirmation_succeed(self):
        original = self.grant_id()
        old = self.review_code()
        fresh = self.review_code("room-b")
        self.phone("确认目标复查授权 " + old)
        self.assertEqual(original, self.grant_id())
        response = self.phone("确认目标复查授权 " + fresh, "room-b")
        self.assertEqual("completed", response.status)
        self.assertNotEqual(original, self.grant_id())

    def test_f03_cli_can_repreview_foreign_entry_code_then_confirm_current_state(self):
        original = self.grant_id()
        command = "确认目标复查授权 " + self.review_code()
        _, scope, state, target = preview_control(self.db, "user-a", command)
        self.assertIn(self.gid, target)
        self.assertIn("复查", target)
        response, _ = execute(self.db, "user-a", self.entry.sender, command, uuid4().hex, command,
                              expected_mode=scope, expected_state=state)
        self.assertEqual("completed", response.status)
        self.assertNotEqual(original, self.grant_id())

    def test_f03_goal_change_rejects_same_room_review_confirmation(self):
        original = self.grant_id()
        code = self.review_code()
        self.goals.set_field("user-a", self.gid, "review_rhythm", "每周人工复查")
        self.phone("确认目标复查授权 " + code)
        self.assertEqual(original, self.grant_id())

    def test_f03_review_code_cannot_be_used_as_generic_confirmation(self):
        original = self.grant_id()
        code = self.review_code()
        self.phone("确认操作 " + code, "room-b")
        self.assertEqual(original, self.grant_id())

    def test_f02_stop_review_requires_its_own_confirmation(self):
        before = self.grant_id()
        preview = self.phone("停用目标复查 " + self.gid)
        self.assertEqual("active", self.db.execute("SELECT status FROM automation_grants WHERE grant_id=?",
                                                   (before,)).fetchone()[0])
        self.phone("确认操作 " + self.code(preview))
        self.assertNotEqual("active", self.db.execute("SELECT status FROM automation_grants WHERE grant_id=?",
                                                      (before,)).fetchone()[0])

    def test_f02_fixed_termination_retains_final_confirmation_gate(self):
        first = self.phone("终止目标 " + self.gid)
        self.assertIsNone(self.goals._row("user-a", self.gid)["termination_requested_at"])
        final = self.phone("确认操作 " + self.code(first))
        self.assertNotEqual("terminated", self.goals.get("user-a", self.gid).status)
        self.phone("确认操作 " + self.code(final))
        self.assertEqual("terminated", self.goals.get("user-a", self.gid).status)

    def test_f03_cli_cannot_confirm_after_state_changed_since_repreview(self):
        command = "确认目标复查授权 " + self.review_code()
        _, scope, state, _ = preview_control(self.db, "user-a", command)
        self.goals.pause("user-a", self.gid)
        with self.assertRaisesRegex(ValueError, "control state changed"):
            execute(self.db, "user-a", self.entry.sender, command, uuid4().hex, command,
                    expected_mode=scope, expected_state=state)
