"""Project pending-evidence acknowledgement uses existing confirmation gates."""
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from runtime.cli.__main__ import execute, preview_control
from runtime.database.connection import connect, init_db
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.harness.store import HarnessStore
from runtime.scope import ScopeGateway, ScopeStore
from tests.runtime import test_project_scope as fixtures


class ProjectEvidenceAckRouteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = connect(Path(tmp.name) / "test.sqlite3")
        init_db(self.db)
        self.addCleanup(self.db.close)
        self.store = ScopeStore(self.db)
        self.project = self.store.create("alice", "Synthetic project")
        self.store.select("alice", self.project.project_id)
        self.goal = fixtures.historical_goal(self.db, "alice", "Synthetic Goal", self.project.project_id)
        self.task = fixtures.historical_task(self.db, self.goal.goal_id, "alice", "Review", "Owner acceptance", "in_progress")
        self.eid = uuid4().hex
        self.db.execute("INSERT INTO goal_progress_evidence "
            "(evidence_id,goal_id,user_ref,goal_revision,evidence_type,summary,valid,recorded_at) "
            "VALUES (?,?,?,1,'pending_verification','Synthetic result',0,?)",
            (self.eid, self.goal.goal_id, "alice", datetime.now(timezone.utc).isoformat()))
        self.agent = fixtures.FakeAgent(self.db)
        self.session = self.agent.create_session("alice")
        self.other_session = "other-session"
        HarnessStore(self.db).create_session(self.other_session, "alice")
        self.agent.harness.sessions[self.other_session] = "alice"
        self.gateway = ScopeGateway(self.agent, self.store)
        self.command = "确认待核验证据 " + self.eid[:8] + "：Owner已人工核对本次交付"

    def send(self, text, session=None):
        return self.gateway.interactive(session or self.session, "alice", text)

    def row(self):
        return dict(self.db.execute("SELECT * FROM goal_progress_evidence WHERE evidence_id=?", (self.eid,)).fetchone())

    def preview(self):
        before = self.row()
        response = self.send(self.command)
        self.assertEqual("waiting_input", response.state)
        match = re.search(r"确认操作 ([0-9a-f]{8})", response.text)
        self.assertIsNotNone(match, response.text)
        self.assertEqual(before, self.row())
        self.assert_unresolved_task_only()
        return match[1]

    def assert_unresolved(self):
        self.assertIsNone(self.row()["resolved_at"])
        self.assertEqual("in_progress", self.db.execute("SELECT status FROM personal_goal_tasks WHERE task_id=?", (self.task.task_id,)).fetchone()[0])

    def test_same_session_confirmation_reaches_project_handler(self):
        code = self.preview()
        result = self.send("确认操作 " + code)
        self.assertEqual("completed", result.state)
        self.assertIn("已记录", result.text)
        self.assertIsNotNone(self.row()["resolved_at"])

    def test_only_resolution_fields_change_and_task_goal_stay_open(self):
        before = self.row()
        self.send("确认操作 " + self.preview())
        after = self.row()
        self.assertIsNotNone(after["resolved_at"])
        self.assertEqual("Owner已人工核对本次交付", after["resolution_note"])
        self.assertEqual(before, {**after, "resolved_at": before["resolved_at"], "resolution_note": before["resolution_note"]})
        self.assertEqual(("pending_verification", 0), (after["evidence_type"], after["valid"]))
        self.assertEqual("in_progress", GoalTaskStore(self.db, GoalStore(self.db, self.project.project_id)).get("alice", self.task.task_id[:8]).status)
        self.assertEqual("confirmed", GoalStore(self.db, self.project.project_id).get("alice", self.goal.goal_id[:8]).status)
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM automation_grants").fetchone()[0])

    def test_cross_session_confirmation_denied(self):
        code = self.preview()
        self.assertEqual("waiting_input", self.send("确认操作 " + code, self.other_session).state)
        self.assert_unresolved()
        self.assertEqual("completed", self.send("确认操作 " + code).state)

    def test_expired_confirmation_denied(self):
        code = self.preview()
        self.db.execute("UPDATE natural_control_approvals SET expires_at=? WHERE session_id=?", ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), self.session))
        self.assertEqual("waiting_input", self.send("确认操作 " + code).state)
        self.assert_unresolved()

    def test_wrong_code_denied(self):
        code = self.preview()
        wrong = "0" * 8 if code != "0" * 8 else "1" * 8
        self.assertEqual("waiting_input", self.send("确认操作 " + wrong).state)
        self.assert_unresolved()

    def test_project_switch_invalidates_confirmation(self):
        code = self.preview()
        other = self.store.create("alice", "Other project")
        self.store.select("alice", other.project_id)
        self.assertEqual("waiting_input", self.send("确认操作 " + code).state)
        self.assert_unresolved()

    def test_paused_goal_cannot_acknowledge(self):
        code = self.preview()
        GoalStore(self.db, self.project.project_id).pause("alice", self.goal.goal_id[:8])
        self.assertEqual("waiting_input", self.send("确认操作 " + code).state)
        self.assert_unresolved()

    def test_other_user_evidence_cannot_be_acknowledged(self):
        self.db.execute("UPDATE goal_progress_evidence SET user_ref='bob' WHERE evidence_id=?", (self.eid,))
        code = self.preview()
        self.assertEqual("waiting_input", self.send("确认操作 " + code).state)
        self.assert_unresolved()

    def test_evidence_in_another_project_cannot_be_acknowledged(self):
        other = self.store.create("alice", "Other project")
        goal = fixtures.historical_goal(self.db, "alice", "Other Goal", other.project_id)
        self.db.execute("UPDATE goal_progress_evidence SET goal_id=? WHERE evidence_id=?", (goal.goal_id, self.eid))
        code = self.preview()
        self.assertEqual("waiting_input", self.send("确认操作 " + code).state)
        self.assert_unresolved()

    def test_sensitive_note_cannot_be_saved(self):
        self.command = "确认待核验证据 " + self.eid[:8] + "：password=synthetic-only"
        code = self.preview()
        self.assertEqual("waiting_input", self.send("确认操作 " + code).state)
        self.assert_unresolved()

    def test_duplicate_confirmation_does_not_reapply_resolution(self):
        code = self.preview()
        self.assertEqual("completed", self.send("确认操作 " + code).state)
        before = self.row()
        self.assertEqual("waiting_input", self.send("确认操作 " + code).state)
        self.assertEqual(before, self.row())

    def test_cli_requires_exact_confirmation_and_supports_same_project(self):
        with self.assertRaises(ValueError):
            execute(self.db, "alice", "cli-alice", self.command, None, None)
        self.assert_unresolved()
        _, scope, state, _ = preview_control(self.db, "alice", self.command)
        self.assertEqual(self.project.project_id, scope)
        self.assert_unresolved()
        response, _ = execute(self.db, "alice", "cli-alice", self.command, uuid4().hex, self.command,
                              expected_mode=scope, expected_state=state)
        self.assertEqual("completed", response.status)
        self.assertIsNotNone(self.row()["resolved_at"])
        self.assertEqual(("pending_verification", 0), (self.row()["evidence_type"], self.row()["valid"]))

    def test_acknowledgement_does_not_replace_task_acceptance_evidence(self):
        self.assertEqual("completed", self.send("确认操作 " + self.preview()).state)
        tasks = GoalTaskStore(self.db, GoalStore(self.db, self.project.project_id))
        task, error = tasks.complete("alice", self.task.task_id[:8])
        self.assertIsNone(task)
        self.assertIsNotNone(error)
        self.assert_unresolved_task_only()

    def assert_unresolved_task_only(self):
        self.assertEqual("in_progress", self.db.execute("SELECT status FROM personal_goal_tasks WHERE task_id=?", (self.task.task_id,)).fetchone()[0])
