"""Goal-level evidence references retain provenance and revalidate only dependents."""

import json
import sqlite3
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
from pathlib import Path

from runtime.__main__ import tick
from runtime.conversation.control import ControlAgent
from runtime.goals.gateway import GoalGateway
from runtime.goals.progress import GoalProgressStore
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.scope.store import ScopeStore
from runtime.database import connection
from runtime.database.connection import connect, init_db, require_schema
from tests.runtime.test_goal_review_workflow import GoalReviewWorkflowTests, ReviewedAgent, RecordingOutbound


class Research:
    connection = SimpleNamespace(user_ref="user-a")

    def __init__(self, status="available"):
        self.status, self.calls = status, []

    def recheck_source(self, ref):
        self.calls.append(ref)
        return self.status


class NonTaskEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = GoalReviewWorkflowTests("test_explicit_approval_is_scoped_single_use_and_revocable")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.db, self.goals = self.fixture.db, self.fixture.goals
        self.gid = self.fixture.short_id
        self.progress = GoalProgressStore(self.db, self.goals)
        self.first = self.progress.add("user-a", self.gid, "研究结论", "标准一")
        self.second = self.progress.add("user-a", self.gid, "独立评审", "标准二")
        self.goals.confirm("user-a", self.gid)
        self.fixture.reviews.create_schedule_request("user-a", self.gid, "daily", None, "09:00", "Asia/Shanghai")
        self.schedule = self.fixture.activate()
        self.source = self.run_source()
        self.gateway = GoalGateway(ControlAgent(self.db), self.goals)
        self.session = self.gateway.create_session("user-a")

    def run_source(self):
        due = datetime.fromisoformat(self.fixture.repository.one(
            "schedules", "schedule_id", self.schedule)["next_run_at"])
        tick(self.fixture.repository, due, agent=ReviewedAgent(),
             channels=self.fixture.channels(RecordingOutbound()))
        return self.db.execute("SELECT * FROM goal_progress_evidence WHERE source_run_id IS NOT NULL "
                               "ORDER BY rowid DESC LIMIT 1").fetchone()

    def confirm(self, milestone, source=None, criterion="标准一"):
        suffix = f"；引用目标证据：{source['evidence_id'][:8]}={criterion}" if source else ""
        return self.gateway.interactive(self.session, "user-a",
            f"确认里程碑 {milestone.milestone_id[:8]}：本人验收{suffix}")

    def test_non_task_source_is_bound_to_standard(self):
        self.assertEqual("completed", self.confirm(self.first, self.source).state)
        acceptance = self.db.execute("SELECT * FROM goal_progress_evidence WHERE milestone_id=?",
                                     (self.first.milestone_id,)).fetchone()
        self.assertIsNotNone(acceptance["source_ref"])
        ref = json.loads(acceptance["source_ref"])["progress_evidence_refs"][0]
        self.assertEqual(self.source["evidence_id"], ref["evidence_id"])
        self.assertEqual("标准一", ref["criterion"])

    def test_authorization_loss_reopens_only_cited_milestone(self):
        self.confirm(self.first, self.source)
        self.confirm(self.second)
        self.assertTrue(self.progress.request_completion("user-a", self.gid)[0])
        self.assertEqual("authorization_required", self.progress.recheck_source(
            "user-a", self.source["evidence_id"][:8], Research("authorization_required")))
        self.assertFalse(self.progress.request_completion("user-a", self.gid)[0])
        milestones = {m.milestone_id: m.status for m in self.progress.list_for_goal("user-a", self.gid)}
        self.assertEqual("planned", milestones[self.first.milestone_id])
        self.assertEqual("verified", milestones[self.second.milestone_id])

    def test_identity_retains_goal_revision_user_run_and_original_references(self):
        identity = self.progress.evidence_identity("user-a", self.source["evidence_id"][:8])
        self.assertEqual(self.source["evidence_id"], identity["evidence_id"])
        self.assertEqual(self.fixture.goal.goal_id, identity["goal_id"])
        self.assertEqual("user-a", identity["user_ref"])
        self.assertIsNone(identity["project_id"])
        self.assertEqual(self.source["goal_revision"], identity["goal_revision"])
        self.assertEqual("tool_verified", identity["source_type"])
        self.assertEqual(self.source["source_run_id"], identity["source_run_id"])
        self.assertEqual(self.source["source_ref"], identity["source_ref"])
        self.assertEqual("available", identity["availability"])
        self.assertIsNone(self.progress.evidence_identity("other", self.source["evidence_id"][:8]))

    def test_one_source_supports_multiple_milestones_without_duplicate_outcomes(self):
        self.confirm(self.first, self.source, "标准一|" + self.source["evidence_id"][:8] + "=标准一")
        self.confirm(self.second, self.source, "标准二")
        targets = self.db.execute("SELECT * FROM goal_progress_evidence WHERE evidence_type='user_confirmation'").fetchall()
        self.assertEqual(2, len(targets))
        refs = [json.loads(r["source_ref"])["progress_evidence_refs"] for r in targets]
        self.assertTrue(all(len(items) == 1 for items in refs))
        self.assertEqual({self.source["evidence_id"]}, {items[0]["evidence_id"] for items in refs})
        self.assertEqual(1, self.db.execute("SELECT count(*) FROM goal_progress_evidence WHERE source_run_id IS NOT NULL").fetchone()[0])
        self.progress.recheck_source("user-a", self.source["evidence_id"][:8], Research("invalid"))
        self.assertTrue(all(m.status == "planned" for m in self.progress.list_for_goal("user-a", self.gid)))
        self.assertTrue(all(not r["valid"] for r in self.db.execute(
            "SELECT * FROM goal_progress_evidence WHERE evidence_type='user_confirmation'")))

    def test_repeated_execution_receipt_does_not_create_another_source_identity(self):
        run = self.fixture.repository.one("workflow_runs", "run_id", self.source["source_run_id"])
        event = self.fixture.repository.one("event_inbox", "event_id", run["trigger_event_id"])
        outcome = ReviewedAgent().invoke(SimpleNamespace(invocation_id=uuid4().hex, workflow_run_id=run["run_id"]))
        self.progress.record_automated(run, event, outcome, datetime.now(timezone.utc))
        rows = self.db.execute("SELECT * FROM goal_progress_evidence WHERE source_run_id=?", (run["run_id"],)).fetchall()
        self.assertEqual(1, len(rows))
        self.assertEqual(dict(self.source), dict(rows[0]))

    def test_temporary_and_authorization_states_do_not_destroy_source_or_restore_acceptance(self):
        self.confirm(self.first, self.source)
        self.confirm(self.second)
        for state in ("indeterminate", "authorization_required"):
            with self.subTest(state=state):
                self.assertEqual(state, self.progress.recheck_source("user-a", self.source["evidence_id"][:8], Research(state)))
                self.assertEqual(state, self.progress.evidence_identity("user-a", self.source["evidence_id"][:8])["availability"])
                self.assertEqual(1, self.db.execute("SELECT valid FROM goal_progress_evidence WHERE evidence_id=?",
                                                   (self.source["evidence_id"],)).fetchone()[0])
                self.assertFalse(self.progress.request_completion("user-a", self.gid)[0])
                self.progress.recheck_source("user-a", self.source["evidence_id"][:8], Research())
                self.assertFalse(self.progress.request_completion("user-a", self.gid)[0])
                self.assertEqual("completed", self.confirm(self.first, self.source).state)
                self.assertTrue(self.progress.request_completion("user-a", self.gid)[0])

    def test_explicit_invalid_source_requires_new_evidence_and_new_acceptance(self):
        self.confirm(self.first, self.source)
        self.confirm(self.second)
        self.progress.recheck_source("user-a", self.source["evidence_id"][:8], Research("invalid"))
        self.assertEqual("invalid", self.progress.evidence_identity("user-a", self.source["evidence_id"][:8])["availability"])
        self.progress.recheck_source("user-a", self.source["evidence_id"][:8], Research())
        self.assertEqual("invalid", self.progress.evidence_identity("user-a", self.source["evidence_id"][:8])["availability"])
        self.assertEqual("waiting_input", self.confirm(self.first, self.source).state)
        new = self.run_source()
        self.assertNotEqual(self.source["evidence_id"], new["evidence_id"])
        self.assertFalse(self.progress.request_completion("user-a", self.gid)[0])
        self.assertEqual("completed", self.confirm(self.first, new).state)
        self.assertTrue(self.progress.request_completion("user-a", self.gid)[0])
        self.assertTrue(self.progress.complete("user-a", self.gid))

    def test_unrelated_source_state_change_does_not_invalidate_completion_preview(self):
        self.confirm(self.first)
        self.confirm(self.second)
        self.assertTrue(self.progress.request_completion("user-a", self.gid)[0])
        self.progress.recheck_source("user-a", self.source["evidence_id"][:8], Research("authorization_required"))
        self.assertTrue(self.progress.complete("user-a", self.gid))

    def test_unrelated_withdrawal_does_not_invalidate_completion_preview(self):
        self.confirm(self.first)
        self.confirm(self.second)
        self.assertTrue(self.progress.request_completion("user-a", self.gid)[0])
        self.assertTrue(self.progress.invalidate_evidence("user-a", self.source["evidence_id"][:8], "无关资料撤回"))
        self.assertTrue(self.progress.complete("user-a", self.gid))

    def test_human_confirmation_can_be_referenced_with_transitive_revalidation(self):
        self.confirm(self.first, self.source)
        human = self.db.execute("SELECT * FROM goal_progress_evidence WHERE milestone_id=?", (self.first.milestone_id,)).fetchone()
        self.assertEqual("completed", self.confirm(self.second, human, "标准二").state)
        self.progress.recheck_source("user-a", self.source["evidence_id"][:8], Research("indeterminate"))
        self.assertTrue(all(m.status == "planned" for m in self.progress.list_for_goal("user-a", self.gid)))
        self.assertEqual("user_confirmation", self.progress.evidence_identity("user-a", human["evidence_id"][:8])["source_type"])
        self.assertFalse(self.progress.request_completion("user-a", self.gid)[0])

    def test_manual_goal_evidence_without_external_execution_can_support_direct_standards(self):
        goals, progress, gid, source = self.manual_source()
        self.assertTrue(progress.confirm_direct_evidence("user-a", gid,
            f"本人验证全部标准；引用目标证据：{source['evidence_id'][:8]}=标准一|{source['evidence_id'][:8]}=标准二"))
        self.assertIsNone(progress.evidence_identity("user-a", source["evidence_id"][:8])["source_run_id"])
        self.assertTrue(progress.request_completion("user-a", gid)[0])
        progress.invalidate_evidence("user-a", source["evidence_id"][:8], "人工结论撤回")
        self.assertFalse(progress.complete("user-a", gid))

    def manual_source(self, user="user-a", project_id=None):
        goals = GoalStore(self.db, project_id)
        goal = goals.create(user, "人工结果")
        gid = goal.goal_id[:8]
        for field, value in (("success_criteria", "标准一和标准二"), ("deadline_note", "无期限"),
                             ("review_rhythm", "手动"), ("completion_mode", "direct")):
            goals.set_field(user, gid, field, value)
        goals.confirm(user, gid)
        progress = GoalProgressStore(self.db, goals)
        progress.confirm_direct_evidence(user, gid, "用户原始观察")
        return goals, progress, gid, progress.evidence_for_goal(user, gid)[0]

    def test_tool_evidence_supports_direct_goal_standard(self):
        fixture = GoalReviewWorkflowTests("test_explicit_approval_is_scoped_single_use_and_revocable")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        fixture.goals.set_field("user-a", fixture.short_id, "completion_mode", "direct")
        fixture.goals.confirm("user-a", fixture.short_id)
        fixture.reviews.create_schedule_request("user-a", fixture.short_id, "daily", None, "09:00", "Asia/Shanghai")
        schedule = fixture.activate()
        due = datetime.fromisoformat(fixture.repository.one("schedules", "schedule_id", schedule)["next_run_at"])
        tick(fixture.repository, due, agent=ReviewedAgent(), channels=fixture.channels(RecordingOutbound()))
        progress = GoalProgressStore(fixture.db, fixture.goals)
        source = fixture.db.execute("SELECT * FROM goal_progress_evidence WHERE source_run_id IS NOT NULL").fetchone()
        self.assertFalse(progress.request_completion("user-a", fixture.short_id)[0])
        self.assertTrue(progress.confirm_direct_evidence("user-a", fixture.short_id,
            f"本人核验；引用目标证据：{source['evidence_id'][:8]}=完整标准"))
        self.assertTrue(progress.request_completion("user-a", fixture.short_id)[0])
        self.assertTrue(progress.complete("user-a", fixture.short_id))

    def test_pending_material_cannot_be_promoted_by_acknowledgement(self):
        eid = uuid4().hex
        self.db.execute("INSERT INTO goal_progress_evidence "
                        "(evidence_id,goal_id,user_ref,goal_revision,evidence_type,summary,valid,recorded_at) "
                        "VALUES (?,?,'user-a',?,'pending_verification','未核验材料',0,?)",
                        (eid, self.fixture.goal.goal_id, self.goals.get("user-a", self.gid).revision,
                         datetime.now(timezone.utc).isoformat()))
        pending = self.db.execute("SELECT * FROM goal_progress_evidence WHERE evidence_id=?", (eid,)).fetchone()
        self.assertEqual("waiting_input", self.confirm(self.first, pending).state)
        self.assertTrue(self.progress.acknowledge_pending("user-a", eid[:8], "仅处理未知效果"))
        self.assertEqual("indeterminate", self.progress.evidence_identity("user-a", eid[:8])["availability"])
        self.assertEqual("waiting_input", self.confirm(self.first, pending).state)

    def test_cross_goal_project_and_user_evidence_are_rejected(self):
        project = ScopeStore(self.db).create("user-a", "独立项目")
        for user, project_id in (("user-a", None), ("user-a", project.project_id), ("other", None)):
            with self.subTest(user=user, project_id=project_id):
                goals, progress, gid, source = self.manual_source(user, project_id)
                self.assertEqual("waiting_input", self.confirm(self.first, source).state)
                if project_id is not None or user != "user-a":
                    self.assertIsNone(self.progress.evidence_identity("user-a", source["evidence_id"][:8]))
                self.assertEqual(project_id, progress.evidence_identity(user, source["evidence_id"][:8])["project_id"])

    def test_source_snapshot_change_invalidates_reference(self):
        self.confirm(self.first, self.source)
        self.confirm(self.second)
        self.assertTrue(self.progress.request_completion("user-a", self.gid)[0])
        self.db.execute("UPDATE goal_progress_evidence SET source_ref='[\"other-source\"]' WHERE evidence_id=?",
                        (self.source["evidence_id"],))
        self.assertFalse(self.progress.complete("user-a", self.gid))
        self.assertEqual("planned", next(m.status for m in self.progress.list_for_goal("user-a", self.gid)
                                         if m.milestone_id == self.first.milestone_id))

    def test_recheck_does_not_apply_stale_concurrent_result(self):
        owner = self
        class Interleaved(Research):
            def recheck_source(self, ref):
                owner.progress.recheck_source("user-a", owner.source["evidence_id"][:8], Research("authorization_required"))
                return "available"
        self.assertIsNone(self.progress.recheck_source("user-a", self.source["evidence_id"][:8], Interleaved()))
        self.assertEqual("authorization_required", self.progress.latest_source_recheck("user-a", self.source["evidence_id"])["status"])

    def test_completed_history_requires_explicit_recheck_before_dispute_resolution(self):
        self.confirm(self.first, self.source)
        self.confirm(self.second)
        self.assertTrue(self.progress.request_completion("user-a", self.gid)[0])
        self.assertTrue(self.progress.complete("user-a", self.gid))
        before = tuple(self.db.execute("SELECT * FROM goal_completions WHERE goal_id=?", (self.fixture.goal.goal_id,)).fetchone())
        self.progress.recheck_source("user-a", self.source["evidence_id"][:8], Research("indeterminate"))
        disputes = self.progress.disputes_for_goal("user-a", self.gid)
        self.assertEqual(1, len(disputes))
        did = disputes[0]["dispute_id"][:8]
        self.assertFalse(self.progress.resolve_completed_dispute("user-a", did, "不能只写已处理"))
        self.assertEqual(1, len(self.progress.disputes_for_goal("user-a", self.gid)))
        self.progress.recheck_source("user-a", self.source["evidence_id"][:8], Research())
        self.assertEqual("open", self.progress.disputes_for_goal("user-a", self.gid)[0]["status"])
        self.assertTrue(self.progress.resolve_completed_dispute("user-a", did, "来源复核可用后人工确认"))
        self.assertEqual("user_resolved", self.progress.disputes_for_goal("user-a", self.gid)[0]["status"])
        self.assertEqual(before, tuple(self.db.execute("SELECT * FROM goal_completions WHERE goal_id=?",
                                                       (self.fixture.goal.goal_id,)).fetchone()))

    def test_identity_detail_is_available_through_cli(self):
        from runtime.cli.__main__ import execute
        command = f"目标证据详情 {self.source['evidence_id'][:8]}"
        response, _ = execute(self.db, "user-a", "S-1-5-21-123-456-789-1001", command, None, None)
        self.assertEqual("completed", response.status)
        self.assertIn(self.source["source_run_id"], response.text)
        self.assertIn("tool_verified", response.text)

    def test_mixed_task_and_non_task_references_keep_both_dependencies(self):
        tasks = GoalTaskStore(self.db, self.goals)
        task = tasks.create("user-a", self.gid, "参考交付", "用户核对")
        tasks.set_necessity("user-a", task.task_id[:8], "reference")
        self.goals.confirm("user-a", self.gid)
        self.fixture.reviews.create_schedule_request("user-a", self.gid, "daily", None, "09:00", "Asia/Shanghai")
        self.schedule = self.fixture.activate()
        source = self.run_source()
        tasks.start("user-a", task.task_id[:8])
        task_evidence = tasks.add_user_evidence("user-a", task.task_id[:8], "参考人工验收")
        result = self.gateway.interactive(self.session, "user-a",
            f"确认里程碑 {self.first.milestone_id[:8]}：本人验收；引用任务证据：{task_evidence.evidence_id[:8]}=交付标准"
            f"；引用目标证据：{source['evidence_id'][:8]}=来源标准")
        self.assertEqual("completed", result.state)
        target = self.db.execute("SELECT * FROM goal_progress_evidence WHERE milestone_id=? AND valid=1",
                                 (self.first.milestone_id,)).fetchone()
        self.assertEqual({"task_evidence_refs", "progress_evidence_refs"}, set(json.loads(target["source_ref"])))
        tasks.invalidate_evidence("user-a", task_evidence.evidence_id[:8], "参考交付撤回")
        self.assertEqual("planned", next(m.status for m in self.progress.list_for_goal("user-a", self.gid)
                                         if m.milestone_id == self.first.milestone_id))

    def test_recheck_result_cannot_overwrite_changed_origin_record(self):
        owner = self
        class Changed(Research):
            def recheck_source(self, ref):
                owner.db.execute("UPDATE goal_progress_evidence SET summary='并发更改的原始记录' WHERE evidence_id=?",
                                 (owner.source["evidence_id"],))
                return "available"
        self.assertIsNone(self.progress.recheck_source("user-a", self.source["evidence_id"][:8], Changed()))
        self.assertIsNone(self.progress.latest_source_recheck("user-a", self.source["evidence_id"]))

    def test_provider_exception_is_indeterminate_and_not_a_false_withdrawal(self):
        class Failed(Research):
            def recheck_source(self, ref):
                raise RuntimeError("synthetic unavailable")
        self.confirm(self.first, self.source)
        self.assertEqual("indeterminate", self.progress.recheck_source("user-a", self.source["evidence_id"][:8], Failed()))
        self.assertEqual("indeterminate", self.progress.evidence_identity("user-a", self.source["evidence_id"][:8])["availability"])
        self.assertEqual(1, self.db.execute("SELECT valid FROM goal_progress_evidence WHERE evidence_id=?",
                                           (self.source["evidence_id"],)).fetchone()[0])

    def test_missing_original_tool_references_are_not_available(self):
        self.db.execute("UPDATE goal_progress_evidence SET source_ref=NULL WHERE evidence_id=?",
                        (self.source["evidence_id"],))
        self.assertEqual("waiting_input", self.confirm(self.first, self.source).state)
        self.assertEqual("indeterminate", self.progress.evidence_identity("user-a", self.source["evidence_id"][:8])["availability"])

    def test_pending_source_never_becomes_verified_but_explicit_withdrawal_is_invalid(self):
        self.db.execute("UPDATE goal_progress_evidence SET evidence_type='pending_verification',valid=0 WHERE evidence_id=?",
                        (self.source["evidence_id"],))
        self.progress.recheck_source("user-a", self.source["evidence_id"][:8], Research())
        self.assertEqual("indeterminate", self.progress.evidence_identity("user-a", self.source["evidence_id"][:8])["availability"])
        self.progress.recheck_source("user-a", self.source["evidence_id"][:8], Research("invalid"))
        self.assertEqual("invalid", self.progress.evidence_identity("user-a", self.source["evidence_id"][:8])["availability"])

    def test_encrypted_wecom_and_cli_share_non_task_reference_state(self):
        from tests.runtime.test_wecom_adapter import WeComTests
        from runtime.conversation.wecom_dev import create_app
        from runtime.cli.__main__ import execute
        from runtime.cli.state import control_revision
        fixture = WeComTests("test_control_only_wecom_and_cli_share_goal_task_without_model")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        db = fixture.fixture.db
        with patch("runtime.conversation.wecom_dev.WeComConfig.from_environment", return_value=fixture.config), patch(
                "runtime.conversation.wecom_dev.model_client", side_effect=AssertionError("no external model")):
            app, service = create_app(fixture.delivery.database_path, None, control_only=True)
        service.adapter.outbound = fixture.outbound
        self.addCleanup(lambda: service._gateway_local.gateway.agent.harness.store.db.close())

        def mobile(command):
            query, body = fixture.callback(msg_id=uuid4().hex, text=command)
            self.assertEqual("200 OK", fixture.call_app(app, "POST", query, body)[0])
            self.assertTrue(service.process_one())
            return fixture.confirm_goal_write(app, service)

        def cli(command):
            project = ScopeStore(db).current("user")
            return execute(db, "user", "S-1-5-21-123-456-789-1001", command, uuid4().hex, command,
                           expected_mode=project.project_id if project else "personal",
                           expected_state=control_revision(db, "user"))[0]

        personal_source = None
        for project_mode in (False, True):
            with self.subTest(project_mode=project_mode):
                project = ScopeStore(db).create("user", "证据项目") if project_mode else None
                ScopeStore(db).select("user", project.project_id if project else None)
                mobile("创建目标：来源验收")
                goals = GoalStore(db, project.project_id if project else None)
                goal = goals.list("user")[0]
                gid = goal.goal_id[:8]
                for field in ("完成标准：本人核对来源与结果", "期限：无期限", "复查节奏：手动", "完成计划：无里程碑"):
                    cli(f"设置目标 {gid} {field}")
                mobile(f"确认目标 {gid}")
                mobile(f"确认目标直接证据 {gid}：本人原始观察")
                progress = GoalProgressStore(db, goals)
                source = progress.evidence_for_goal("user", gid)[0]
                if project_mode:
                    self.assertIsNone(progress.evidence_identity("user", personal_source[:8]))
                else:
                    personal_source = source["evidence_id"]
                self.assertIn("直接确认证据", mobile(
                    f"确认目标直接证据 {gid}：本人验收；引用目标证据：{source['evidence_id'][:8]}=结果标准"))
                self.assertIn("user_confirmation", cli(f"目标证据详情 {source['evidence_id'][:8]}").text)
                cli(f"申请完成目标 {gid}")
                cli(f"标记目标证据失效 {source['evidence_id'][:8]}：原观察撤回")
                self.assertIn("条件不足", mobile(f"确认完成目标 {gid}"))
                mobile(f"确认目标直接证据 {gid}：补充的新观察")
                new = progress.evidence_for_goal("user", gid)[-1]
                mobile(f"确认目标直接证据 {gid}：重新验收；引用目标证据：{new['evidence_id'][:8]}=结果标准")
                cli(f"申请完成目标 {gid}")
                self.assertIn("用户确认完成", mobile(f"确认完成目标 {gid}"))


class NonTaskMigrationTests(unittest.TestCase):
    def old_database(self, name):
        import tempfile
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        path = Path(self.temp.name) / name
        db = connect(path)
        self.addCleanup(db.close)
        files = connection._files()
        prior = [p for p in files if p.name < "0049_"]
        with patch.object(connection, "_files", return_value=prior):
            init_db(db)
        gid, eid, stamp = uuid4().hex, uuid4().hex, datetime.now(timezone.utc).isoformat()
        db.execute("INSERT INTO personal_goals (goal_id,user_ref,title,status,revision,created_at,updated_at) "
                   "VALUES (?,'user-a','历史记录','draft',1,?,?)", (gid, stamp, stamp))
        db.execute("INSERT INTO goal_progress_evidence "
                   "(evidence_id,goal_id,user_ref,goal_revision,evidence_type,summary,valid,recorded_at) "
                   "VALUES (?,?,'user-a',1,'user_confirmation','原始历史',1,?)", (eid, gid, stamp))
        for status in ("available", "indeterminate", "authorization_required"):
            db.execute("INSERT INTO goal_source_rechecks VALUES (?,?,?,'user-a',?,?)",
                       (uuid4().hex, eid, gid, status, stamp))
        return db, path, prior, gid, eid, stamp

    def test_0049_preserves_history_supports_invalid_and_is_not_reapplied(self):
        db, path, prior, gid, eid, stamp = self.old_database("old.sqlite3")
        before = [tuple(row) for row in db.execute("SELECT * FROM goal_source_rechecks ORDER BY rowid")]
        source = tuple(db.execute("SELECT * FROM goal_progress_evidence").fetchone())
        init_db(db)
        require_schema(db)
        self.assertEqual(before, [tuple(row) for row in db.execute("SELECT * FROM goal_source_rechecks ORDER BY rowid")])
        self.assertEqual(source, tuple(db.execute("SELECT * FROM goal_progress_evidence").fetchone()))
        self.assertTrue(Path(str(path) + ".pre-0049_goal_source_states.bak").exists())
        db.execute("INSERT INTO goal_source_rechecks VALUES (?,?,?,'user-a','invalid',?)", (uuid4().hex, eid, gid, stamp))
        init_db(db)
        self.assertEqual(4, db.execute("SELECT count(*) FROM goal_source_rechecks").fetchone()[0])
        self.assertEqual(len(connection._files()), db.execute("SELECT count(*) FROM schema_migrations").fetchone()[0])

    def test_failed_0049_rolls_back_table_rebuild_without_losing_audit(self):
        db, path, prior, gid, eid, stamp = self.old_database("failure.sqlite3")
        before = [tuple(row) for row in db.execute("SELECT * FROM goal_source_rechecks ORDER BY rowid")]
        migration = next(p for p in connection._files() if p.name.startswith("0049_"))
        broken = Path(self.temp.name) / migration.name
        broken.write_text(migration.read_text(encoding="utf-8") + "\nINSERT INTO absent_table VALUES (1);", encoding="utf-8")
        with patch.object(connection, "_files", return_value=[*prior, broken]):
            with self.assertRaises(sqlite3.OperationalError):
                init_db(db)
        self.assertEqual(before, [tuple(row) for row in db.execute("SELECT * FROM goal_source_rechecks ORDER BY rowid")])
        with patch.object(connection, "_files", return_value=prior):
            require_schema(db)
        self.assertFalse(db.in_transaction)
