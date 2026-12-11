"""R0 completion barriers using only temporary SQLite and existing fixtures."""

import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from runtime.database import connection
from runtime.database.connection import connect, init_db, require_schema
from runtime.goals.progress import GoalProgressStore
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.router.service import AgentRouter
from runtime.scope.store import ScopeStore
from tests.runtime.test_goal_progress import GoalProgressTests
from tests.runtime.test_goal_personal_task_links import GoalPersonalTaskLinkTests


class GoalCompletionGateTests(unittest.TestCase):
    def setUp(self):
        self.fixture = GoalProgressTests("test_milestone_confirmation_evidence_and_terminal_completion")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.db, self.goals, self.progress = self.fixture.db, self.fixture.goals, self.fixture.progress
        self.gid = self.fixture.short_id
        self.tasks = GoalTaskStore(self.db, self.goals)

    def milestone(self):
        item = self.progress.add("alice", self.gid, "报告", "本人核对结果")
        self.goals.confirm("alice", self.gid)
        return item

    def task(self):
        return self.tasks.create("alice", self.gid, "交付报告", "本人核对交付")

    def finish_task(self, task):
        self.assertIsNotNone(self.tasks.start("alice", task.task_id[:8]))
        self.assertIsNotNone(self.tasks.add_user_evidence("alice", task.task_id[:8], "交付已核对"))
        done, error = self.tasks.complete("alice", task.task_id[:8])
        self.assertIsNone(error)
        self.assertEqual("completed", done.status)

    def finish_goal(self):
        self.assertTrue(self.progress.request_completion("alice", self.gid)[0])
        self.assertTrue(self.progress.complete("alice", self.gid))

    def test_r0_p02_new_task_barrier(self):
        milestone = self.milestone()
        task = self.task()
        self.assertEqual("required", task.necessity)
        self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "阶段已检查")
        self.assertFalse(self.progress.request_completion("alice", self.gid)[0])
        self.assertFalse(self.progress.complete("alice", self.gid))
        self.assertEqual("confirmed", self.goals.get("alice", self.gid).status)
        self.finish_task(task)
        self.finish_goal()

    def test_cancelled_required_task_still_blocks(self):
        milestone = self.milestone()
        task = self.task()
        self.tasks.cancel("alice", task.task_id[:8])
        self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "已检查")
        self.assertFalse(self.progress.request_completion("alice", self.gid)[0])

    def test_reference_task_does_not_block_but_reclassification_reconfirms_plan(self):
        milestone = self.milestone()
        task = self.task()
        self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "旧标准已检查")
        self.assertTrue(self.tasks.set_necessity("alice", task.task_id[:8], "reference"))
        self.assertEqual("draft", self.goals.get("alice", self.gid).status)
        self.assertFalse(self.progress.request_completion("alice", self.gid)[0])
        self.goals.confirm("alice", self.gid)
        self.assertFalse(self.progress.request_completion("alice", self.gid)[0])
        self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "已核对调整后的全部标准")
        self.finish_goal()
        self.assertEqual("planned", self.tasks.get("alice", task.task_id[:8]).status)

    def test_milestone_support_requires_task_and_same_goal(self):
        milestone = self.milestone()
        task = self.task()
        self.assertFalse(self.progress.link_task("bob", milestone.milestone_id[:8], task.task_id[:8]))
        self.assertTrue(self.progress.link_task("alice", milestone.milestone_id[:8], task.task_id[:8]))
        self.goals.confirm("alice", self.gid)
        self.assertIsNone(self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "不能跳过支撑任务"))
        self.finish_task(task)
        self.assertIsNotNone(self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "支撑已核对"))
        self.finish_goal()

    def test_direct_plan_requires_explicit_selection_confirmation_and_evidence(self):
        self.goals.set_field("alice", self.gid, "completion_mode", "direct")
        self.assertFalse(self.progress.confirm_direct_evidence("alice", self.gid, "尚未确认计划"))
        self.goals.confirm("alice", self.gid)
        task = self.task()
        self.finish_task(task)
        self.assertFalse(self.progress.request_completion("alice", self.gid)[0])
        self.assertFalse(self.progress.confirm_direct_evidence("bob", self.gid, "冒充"))
        self.assertTrue(self.progress.confirm_direct_evidence("alice", self.gid, "全部完成标准已经人工核对"))
        self.finish_goal()
        self.assertEqual((), self.progress.list_for_goal("alice", self.gid))

    def test_implicit_no_milestone_is_not_allowed(self):
        self.goals.confirm("alice", self.gid)
        task = self.task()
        self.finish_task(task)
        self.assertFalse(self.progress.confirm_direct_evidence("alice", self.gid, "不能默认改变计划"))
        self.assertFalse(self.progress.request_completion("alice", self.gid)[0])

    def test_direct_plan_cannot_hide_existing_milestone(self):
        self.milestone()
        with self.assertRaises(ValueError):
            self.goals.set_field("alice", self.gid, "completion_mode", "direct")
        self.assertEqual("milestones", self.goals.get("alice", self.gid).completion_mode)

    def test_direct_result_only_goal_and_revision_invalidation(self):
        self.goals.set_field("alice", self.gid, "completion_mode", "direct")
        self.goals.confirm("alice", self.gid)
        self.progress.confirm_direct_evidence("alice", self.gid, "本人验收全部标准")
        self.assertTrue(self.progress.request_completion("alice", self.gid)[0])
        self.goals.set_field("alice", self.gid, "success_criteria", "修订后的新标准")
        self.goals.confirm("alice", self.gid)
        self.assertFalse(self.progress.complete("alice", self.gid))
        self.assertFalse(self.progress.request_completion("alice", self.gid)[0])
        self.progress.confirm_direct_evidence("alice", self.gid, "本人核对新标准")
        self.finish_goal()

    def test_invalid_task_evidence_blocks_final_confirmation(self):
        milestone = self.milestone()
        task = self.task()
        self.finish_task(task)
        self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "全部标准已核对")
        self.assertTrue(self.progress.request_completion("alice", self.gid)[0])
        evidence = self.tasks.evidence("alice", task.task_id[:8])[0]
        self.assertTrue(self.tasks.invalidate_evidence("alice", evidence.evidence_id[:8], "交付撤回"))
        self.assertFalse(self.progress.complete("alice", self.gid))
        self.assertFalse(self.progress.request_completion("alice", self.gid)[0])

    def test_new_task_after_preview_invalidates_snapshot_even_when_later_completed(self):
        milestone = self.milestone()
        self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "标准已核对")
        self.assertTrue(self.progress.request_completion("alice", self.gid)[0])
        task = self.task()
        self.finish_task(task)
        self.assertFalse(self.progress.complete("alice", self.gid))
        self.finish_goal()

    def test_pending_evidence_and_invalid_milestone_evidence_block(self):
        milestone = self.milestone()
        self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "已核对")
        evidence = self.progress.evidence_for_goal("alice", self.gid)[0]
        self.assertTrue(self.progress.request_completion("alice", self.gid)[0])
        self.progress.invalidate_evidence("alice", evidence["evidence_id"][:8], "需要复核")
        self.assertFalse(self.progress.complete("alice", self.gid))
        self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "重新核对")
        self.db.execute("INSERT INTO goal_progress_evidence "
                        "(evidence_id,goal_id,user_ref,goal_revision,evidence_type,summary,valid,recorded_at) "
                        "VALUES (?,?,?,?,'pending_verification','效果未知',0,?)",
                        (uuid4().hex, self.fixture.goal.goal_id, "alice",
                         self.goals.get("alice", self.gid).revision, datetime.now(timezone.utc).isoformat()))
        self.assertFalse(self.progress.request_completion("alice", self.gid)[0])

    def test_pending_handoff_and_cancelled_unknown_execution_block(self):
        project = ScopeStore(self.db).create("alice", "交付项目")
        ScopeStore(self.db).select("alice", project.project_id)
        self.goals = GoalStore(self.db, project.project_id)
        goal = self.goals.create("alice", "交付目标")
        self.gid = goal.goal_id[:8]
        for field, value in (("success_criteria", "人工验收"), ("deadline_note", "无期限"), ("review_rhythm", "手动")):
            self.goals.set_field("alice", self.gid, field, value)
        self.progress = GoalProgressStore(self.db, self.goals)
        self.tasks = GoalTaskStore(self.db, self.goals)
        milestone = self.milestone()
        task = self.task()
        router = AgentRouter(self.db)
        package = router.preview("alice", project.project_id, task.task_id[:8], "Codex")
        self.assertIsNotNone(package)
        self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "已核对")
        self.assertIn("交接", self.progress.request_completion("alice", self.gid)[1])
        self.assertTrue(router.cancel("alice", project.project_id, package[0][:8]))
        self.finish_task(task)
        self.db.execute("INSERT INTO codex_executions "
                        "(execution_id,handoff_id,user_ref,project_id,workspace,request_id,status,report_path,started_at) "
                        "VALUES (?,?,?,?,?,?,'unknown',?,?)",
                        (uuid4().hex, package[0], "alice", project.project_id, str(Path(self.fixture.temp.name)),
                         "synthetic", "synthetic-receipt", datetime.now(timezone.utc).isoformat()))
        self.assertIn("未知", self.progress.request_completion("alice", self.gid)[1])

    def test_pause_and_revoke_old_confirmation_do_not_restore_completion(self):
        milestone = self.milestone()
        self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "已核对")
        self.assertTrue(self.progress.request_completion("alice", self.gid)[0])
        self.goals.pause("alice", self.gid)
        self.assertFalse(self.progress.complete("alice", self.gid))
        self.goals.resume("alice", self.gid)
        self.assertFalse(self.progress.complete("alice", self.gid))

    def test_resumed_goal_reaccepts_milestone_evidence_and_completes(self):
        milestone = self.milestone()
        mid = milestone.milestone_id[:8]
        self.assertIsNotNone(self.progress.confirm_evidence("alice", mid, "暂停前核验"))
        old = self.progress.evidence_for_goal("alice", self.gid)[0]
        self.assertTrue(self.progress.request_completion("alice", self.gid)[0])
        self.assertIsNotNone(self.goals.pause("alice", self.gid))
        self.assertIsNotNone(self.goals.resume("alice", self.gid))
        self.assertFalse(self.progress.complete("alice", self.gid))
        self.assertFalse(self.progress.request_completion("alice", self.gid)[0])
        self.assertIsNotNone(self.progress.confirm_evidence("alice", mid, "恢复后重新核验"))
        evidence = self.progress.evidence_for_goal("alice", self.gid)
        previous = next(row for row in evidence if row["evidence_id"] == old["evidence_id"])
        current = next(row for row in evidence if row["evidence_id"] != old["evidence_id"])
        self.assertFalse(previous["valid"])
        self.assertEqual(old["goal_revision"], previous["goal_revision"])
        self.assertEqual(old["summary"], previous["summary"])
        self.assertIsNotNone(previous["resolved_at"])
        self.assertIn("恢复", previous["resolution_note"])
        self.assertEqual(self.goals.get("alice", self.gid).revision, current["goal_revision"])
        self.assertTrue(current["valid"])
        self.assertEqual("verified", self.progress.list_for_goal("alice", self.gid)[0].status)
        self.finish_goal()

    def test_required_task_checks_transitive_reference_dependencies(self):
        milestone = self.milestone()
        a, b, c, unrelated = (self.task() for _ in range(4))
        for task in (b, c, unrelated):
            self.assertTrue(self.tasks.set_necessity("alice", task.task_id[:8], "reference"))
        self.goals.confirm("alice", self.gid)
        self.assertTrue(self.tasks.add_dependency("alice", a.task_id[:8], b.task_id[:8]))
        self.assertTrue(self.tasks.add_dependency("alice", b.task_id[:8], c.task_id[:8]))
        for task in (c, b, a):
            self.finish_task(task)
        self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "依赖结果已核验")
        self.assertTrue(self.progress.request_completion("alice", self.gid)[0])
        evidence = self.tasks.evidence("alice", c.task_id[:8])[0]
        self.assertTrue(self.tasks.invalidate_evidence("alice", evidence.evidence_id[:8], "底层结果撤回"))
        self.assertFalse(self.tasks.prerequisites_ready("alice", a.task_id))
        self.assertFalse(self.progress.request_completion("alice", self.gid)[0])
        self.assertFalse(self.progress.complete("alice", self.gid))
        self.assertIsNotNone(self.tasks.add_user_evidence("alice", c.task_id[:8], "重新核对底层交付"))
        self.assertTrue(self.tasks.prerequisites_ready("alice", a.task_id))
        self.assertEqual("planned", self.tasks.get("alice", unrelated.task_id[:8]).status)
        self.finish_goal()

    def test_resume_preserves_invalid_history_and_unresolved_evidence(self):
        milestone = self.milestone()
        mid = milestone.milestone_id[:8]
        self.progress.confirm_evidence("alice", mid, "最初核验")
        original = self.progress.evidence_for_goal("alice", self.gid)[0]
        self.assertTrue(self.progress.invalidate_evidence("alice", original["evidence_id"][:8], "先前失效"))
        invalid = dict(self.db.execute("SELECT * FROM goal_progress_evidence WHERE evidence_id=?",
                                       (original["evidence_id"],)).fetchone())
        self.progress.confirm_evidence("alice", mid, "暂停前再次核验")
        pending_id = uuid4().hex
        self.db.execute("INSERT INTO goal_progress_evidence "
                        "(evidence_id,goal_id,user_ref,goal_revision,evidence_type,summary,valid,recorded_at) "
                        "VALUES (?,?,?,?,'pending_verification','效果未知',0,?)",
                        (pending_id, self.fixture.goal.goal_id, "alice",
                         self.goals.get("alice", self.gid).revision, datetime.now(timezone.utc).isoformat()))
        self.goals.pause("alice", self.gid)
        self.goals.resume("alice", self.gid)
        self.assertEqual(invalid, dict(self.db.execute(
            "SELECT * FROM goal_progress_evidence WHERE evidence_id=?", (original["evidence_id"],)).fetchone()))
        self.assertIsNone(self.db.execute("SELECT resolved_at FROM goal_progress_evidence WHERE evidence_id=?",
                                         (pending_id,)).fetchone()[0])
        self.assertIsNotNone(self.progress.confirm_evidence("alice", mid, "恢复后核验"))
        self.assertIn("待核验", self.progress.request_completion("alice", self.gid)[1])
        self.assertTrue(self.progress.acknowledge_pending("alice", pending_id[:8], "人工核对未知效果"))
        self.finish_goal()

    def test_direct_goal_requires_new_evidence_after_resume(self):
        self.goals.set_field("alice", self.gid, "completion_mode", "direct")
        self.goals.confirm("alice", self.gid)
        self.progress.confirm_direct_evidence("alice", self.gid, "暂停前全部标准确认")
        self.goals.pause("alice", self.gid)
        self.goals.resume("alice", self.gid)
        self.assertFalse(self.progress.evidence_for_goal("alice", self.gid)[0]["valid"])
        self.assertFalse(self.progress.request_completion("alice", self.gid)[0])
        self.assertTrue(self.progress.confirm_direct_evidence("alice", self.gid, "恢复后全部标准确认"))
        self.finish_goal()

    def test_transitive_dependencies_reject_foreign_goal_and_scope(self):
        self.goals.confirm("alice", self.gid)
        a, b = self.task(), self.task()
        self.assertTrue(self.tasks.add_dependency("alice", a.task_id[:8], b.task_id[:8]))
        self.finish_task(b)
        self.finish_task(a)
        self.assertFalse(self.tasks.prerequisites_ready("bob", a.task_id))
        project = ScopeStore(self.db).create("alice", "其他作用域")
        scoped = GoalTaskStore(self.db, GoalStore(self.db, project.project_id))
        self.assertFalse(scoped.prerequisites_ready("alice", a.task_id))
        other = self.goals.create("alice", "其他目标")
        for field, value in (("success_criteria", "用户验收"), ("deadline_note", "无期限"), ("review_rhythm", "手动")):
            self.goals.set_field("alice", other.goal_id[:8], field, value)
        self.goals.confirm("alice", other.goal_id[:8])
        c = self.tasks.create("alice", other.goal_id[:8], "其他目标任务", "用户验收")
        self.finish_task(c)
        self.assertFalse(self.tasks.add_dependency("alice", b.task_id[:8], c.task_id[:8]))
        # Model an inconsistent persisted edge without weakening the public service boundary.
        self.db.execute("INSERT INTO goal_task_dependencies VALUES (?,?)", (b.task_id, c.task_id))
        self.assertFalse(self.tasks.prerequisites_ready("alice", a.task_id))

    def test_legacy_personal_relations_are_not_necessity(self):
        fixture = GoalPersonalTaskLinkTests("test_pause_resume_and_terminate_only_affect_dedicated_task")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        progress = GoalProgressStore(fixture.db, fixture.goals)
        m = progress.add("alice", fixture.goal_id, "报告", "本人确认")
        fixture.goals.confirm("alice", fixture.goal_id)
        progress.confirm_evidence("alice", m.milestone_id[:8], "已核对")
        self.assertIn("待分类", progress.request_completion("alice", fixture.goal_id)[1])
        for task in (fixture.dedicated, fixture.reference):
            self.assertTrue(fixture.links.set_necessity("alice", fixture.goal_id, task.task_id, "reference"))
        relations = fixture.links.list_for_goal("alice", fixture.goal_id)
        self.assertEqual({"dedicated", "reference"}, {x["relation"] for x in relations})
        fixture.goals.confirm("alice", fixture.goal_id)
        progress.confirm_evidence("alice", m.milestone_id[:8], "重新确认标准覆盖")
        self.assertTrue(progress.request_completion("alice", fixture.goal_id)[0])
        self.assertTrue(progress.complete("alice", fixture.goal_id))

    def test_unclassified_task_requires_user_classification_and_new_confirmation(self):
        milestone = self.milestone()
        task = self.task()
        self.db.execute("UPDATE personal_goal_tasks SET necessity='unclassified' WHERE task_id=?", (task.task_id,))
        self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "旧确认")
        self.assertIn("待分类", self.progress.request_completion("alice", self.gid)[1])
        self.assertTrue(self.tasks.set_necessity("alice", task.task_id[:8], "required"))
        self.assertEqual("draft", self.goals.get("alice", self.gid).status)
        self.goals.confirm("alice", self.gid)
        self.finish_task(task)
        self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "重新核对")
        self.finish_goal()

    def test_invalid_accepted_artifact_is_rechecked_at_final_confirmation(self):
        milestone = self.milestone()
        task = self.task()
        self.finish_task(task)
        self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "验收结果")
        self.assertTrue(self.progress.request_completion("alice", self.gid)[0])
        with patch.object(GoalTaskStore, "_invalid_accepted_artifacts", return_value=True):
            self.assertFalse(self.progress.complete("alice", self.gid))
            self.assertFalse(self.progress.request_completion("alice", self.gid)[0])

    def test_many_to_many_support_and_foreign_goal_rejection(self):
        first = self.milestone()
        task = self.task()
        second = self.progress.add("alice", self.gid, "评审", "本人评审")
        self.assertTrue(self.progress.link_task("alice", first.milestone_id[:8], task.task_id[:8]))
        self.assertTrue(self.progress.link_task("alice", second.milestone_id[:8], task.task_id[:8]))
        other = self.goals.create("alice", "其他目标")
        foreign = self.progress.add("alice", other.goal_id[:8], "其他阶段", "独立核对")
        self.assertFalse(self.progress.link_task("alice", foreign.milestone_id[:8], task.task_id[:8]))
        self.goals.confirm("alice", self.gid)
        self.finish_task(task)
        for milestone in (first, second):
            self.assertIsNotNone(self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "已核对"))
        self.finish_goal()

    def test_legacy_pending_completion_requires_fresh_request(self):
        milestone = self.milestone()
        self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "已核对")
        self.assertTrue(self.progress.request_completion("alice", self.gid)[0])
        self.db.execute("UPDATE goal_completions SET gate_fingerprint=NULL")
        self.assertFalse(self.progress.complete("alice", self.gid))
        self.finish_goal()

    def test_tool_evidence_cannot_replace_direct_user_attestation(self):
        self.goals.set_field("alice", self.gid, "completion_mode", "direct")
        self.goals.confirm("alice", self.gid)
        self.db.execute("INSERT INTO goal_progress_evidence "
                        "(evidence_id,goal_id,user_ref,goal_revision,evidence_type,summary,valid,recorded_at) "
                        "VALUES (?,?,?,?,'tool_verified','工具结果不等于全部标准验收',1,?)",
                        (uuid4().hex, self.fixture.goal.goal_id, "alice",
                         self.goals.get("alice", self.gid).revision, datetime.now(timezone.utc).isoformat()))
        self.assertFalse(self.progress.request_completion("alice", self.gid)[0])

    def test_added_milestone_requires_revalidation_of_previous_plan(self):
        first = self.milestone()
        self.progress.confirm_evidence("alice", first.milestone_id[:8], "旧计划证据")
        second = self.progress.add("alice", self.gid, "新阶段", "新增结果")
        self.assertEqual("draft", self.goals.get("alice", self.gid).status)
        self.goals.confirm("alice", self.gid)
        self.assertIsNotNone(self.progress.confirm_evidence("alice", first.milestone_id[:8], "新计划重新核对"))
        self.assertIsNotNone(self.progress.confirm_evidence("alice", second.milestone_id[:8], "新结果核对"))
        self.finish_goal()

    def test_required_task_evidence_loss_reopens_only_supported_milestone(self):
        first = self.milestone()
        task = self.task()
        second = self.progress.add("alice", self.gid, "独立阶段", "独立结果")
        self.progress.link_task("alice", first.milestone_id[:8], task.task_id[:8])
        self.goals.confirm("alice", self.gid)
        self.finish_task(task)
        for milestone in (first, second):
            self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "已核对")
        evidence = self.tasks.evidence("alice", task.task_id[:8])[0]
        self.tasks.invalidate_evidence("alice", evidence.evidence_id[:8], "原结果失效")
        statuses = {m.milestone_id:m.status for m in self.progress.list_for_goal("alice", self.gid)}
        self.assertEqual("planned", statuses[first.milestone_id])
        self.assertEqual("verified", statuses[second.milestone_id])
        self.tasks.add_user_evidence("alice", task.task_id[:8], "重新核对结果")
        self.assertFalse(self.progress.request_completion("alice", self.gid)[0])
        self.progress.confirm_evidence("alice", first.milestone_id[:8], "重新核对阶段")
        self.finish_goal()

    def test_direct_evidence_must_be_reconfirmed_after_required_task_evidence_loss(self):
        self.goals.set_field("alice", self.gid, "completion_mode", "direct")
        self.goals.confirm("alice", self.gid)
        task = self.task()
        self.finish_task(task)
        self.progress.confirm_direct_evidence("alice", self.gid, "全部结果已检查")
        evidence = self.tasks.evidence("alice", task.task_id[:8])[0]
        self.tasks.invalidate_evidence("alice", evidence.evidence_id[:8], "原结果撤回")
        invalidated = self.progress.evidence_for_goal("alice", self.gid)[0]
        self.assertIn("原结果撤回", invalidated["resolution_note"])
        self.assertIsNotNone(invalidated["resolved_at"])
        self.tasks.add_user_evidence("alice", task.task_id[:8], "重新核对交付")
        self.assertFalse(self.progress.request_completion("alice", self.gid)[0])
        self.progress.confirm_direct_evidence("alice", self.gid, "重新验收全部标准")
        self.finish_goal()

    def test_migration_preserves_terminal_history_and_marks_old_tasks_unclassified(self):
        path = Path(self.fixture.temp.name) / "historical.sqlite3"
        db = connect(path)
        self.addCleanup(db.close)
        files = connection._files()
        before_r2 = next(i for i, path in enumerate(files) if path.name.startswith("0048_"))
        with patch.object(connection, "_files", return_value=files[:before_r2]):
            init_db(db)
        gid, tid = uuid4().hex, uuid4().hex
        now = datetime.now(timezone.utc).isoformat()
        db.execute("INSERT INTO personal_goals "
                   "(goal_id,user_ref,title,success_criteria,deadline_note,review_rhythm,status,confirmed_at,revision,created_at,updated_at) "
                   "VALUES (?,'alice','历史目标','旧验收','无期限','手动','confirmed',?,1,?,?)", (gid, now, now, now))
        db.execute("INSERT INTO personal_goal_tasks "
                   "(task_id,goal_id,user_ref,title,success_criteria,status,created_at,updated_at) "
                   "VALUES (?,?,'alice','历史任务','旧标准','planned',?,?)", (tid, gid, now, now))
        db.execute("INSERT INTO goal_completions VALUES (?,'alice',1,?,?)", (gid, now, now))
        before = tuple(db.execute("SELECT * FROM personal_goals").fetchone())
        init_db(db)
        require_schema(db)
        self.assertEqual(before, tuple(db.execute("SELECT * FROM personal_goals").fetchone())[:-1])
        self.assertEqual("unclassified", db.execute("SELECT necessity FROM personal_goal_tasks").fetchone()[0])
        self.assertEqual("completed", GoalStore(db).get("alice", gid[:8]).status)
        self.assertIsNone(GoalStore(db).pause("alice", gid[:8]))
        self.assertTrue(Path(str(path) + ".pre-0048_goal_completion_gate.bak").exists())


class GoalCompletionEntryTests(unittest.TestCase):
    def test_encrypted_wecom_and_cli_share_direct_completion_gate(self):
        from tests.runtime.test_wecom_adapter import WeComTests
        from runtime.cli.__main__ import execute
        from runtime.cli.state import control_revision
        from runtime.conversation.wecom_dev import create_app
        fixture = WeComTests("test_control_only_wecom_and_cli_share_goal_task_without_model")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        db = fixture.fixture.db
        with patch("runtime.conversation.wecom_dev.WeComConfig.from_environment",
                   return_value=fixture.config), patch(
                       "runtime.conversation.wecom_dev.model_client",
                       side_effect=AssertionError("control path must not use a model")):
            app, service = create_app(fixture.delivery.database_path, None, control_only=True)
        service.adapter.outbound = fixture.outbound
        self.addCleanup(lambda: service._gateway_local.gateway.agent.harness.store.db.close())

        def wecom(command):
            query, body = fixture.callback(msg_id=uuid4().hex, text=command)
            self.assertEqual("200 OK", fixture.call_app(app, "POST", query, body)[0])
            self.assertTrue(service.process_one())
            return fixture.confirm_goal_write(app, service)

        def cli(command):
            project = ScopeStore(db).current("user")
            return execute(db, "user", "S-1-5-21-123-456-789-1001", command,
                           uuid4().hex, command, expected_mode=project.project_id if project else "personal",
                           expected_state=control_revision(db, "user"))[0]

        for project_mode in (False, True):
            with self.subTest(project_mode=project_mode):
                project = ScopeStore(db).create("user", "项目验收") if project_mode else None
                ScopeStore(db).select("user", project.project_id if project else None)
                self.assertIn("草稿", wecom("创建目标：直接完成验收"))
                goals = GoalStore(db, project.project_id if project else None)
                goal = goals.list("user")[0]
                gid = goal.goal_id[:8]
                for field in ("完成标准：本人核对全部结果", "期限：无期限",
                              "复查节奏：手动", "完成计划：无里程碑"):
                    self.assertEqual("completed", cli(f"设置目标 {gid} {field}").status)
                self.assertIn("已确认", wecom(f"确认目标 {gid}"))
                cli(f"创建目标任务 {gid}：交付；完成标准：本人确认")
                task = GoalTaskStore(db, goals).list_for_goal("user", gid)[0]
                self.assertIn("必要任务", wecom(f"申请完成目标 {gid}"))
                cli(f"开始目标任务 {task.task_id[:8]}")
                cli(f"记录任务证据 {task.task_id[:8]} 用户确认：交付已核对")
                cli(f"完成目标任务 {task.task_id[:8]}")
                self.assertIn("直接确认证据", wecom(f"确认目标直接证据 {gid}：本人已核对全部标准"))
                self.assertIn("10 分钟", cli(f"申请完成目标 {gid}").text)
                self.assertIn("用户确认完成", wecom(f"确认完成目标 {gid}"))
                self.assertEqual("completed", goals.get("user", gid).status)
                self.assertIn("已完成", cli(f"目标详情 {gid}").text)


if __name__ == "__main__":
    unittest.main()
