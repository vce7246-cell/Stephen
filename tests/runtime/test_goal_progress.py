"""Goal milestone, evidence and terminal completion in isolated persistence."""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from runtime.database.connection import connect, init_db, require_schema
from runtime.goals.progress import GoalProgressStore
from runtime.goals.reviews import GoalReviewStore
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore


class GoalProgressTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "goal.sqlite3"
        self.db = connect(self.path)
        init_db(self.db)
        self.goals = GoalStore(self.db)
        self.progress = GoalProgressStore(self.db, self.goals)
        self.goal = self.goals.create("alice", "完成研究报告")
        self.short_id = self.goal.goal_id[:8]
        for field, value in (("success_criteria", "用户验收有来源的报告"),
                             ("deadline_note", "无期限"), ("review_rhythm", "手动复查")):
            self.goals.set_field("alice", self.short_id, field, value)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def test_milestone_confirmation_evidence_and_terminal_completion(self):
        first = self.progress.add("alice", self.short_id, "起草", "用户确认草稿")
        second = self.progress.add("alice", self.short_id, "评审", "用户确认评审")
        self.assertIsNone(self.progress.list_for_goal("bob", self.short_id))
        self.assertEqual("pending_confirmation", self.goals.lifecycle("alice", self.short_id))
        self.assertFalse(self.progress.request_completion("alice", self.short_id)[0])
        self.goals.confirm("alice", self.short_id)
        self.assertEqual("active", self.goals.lifecycle("alice", self.short_id))
        self.assertFalse(self.progress.request_completion("alice", self.short_id)[0])
        self.assertIsNone(self.progress.confirm_evidence("bob", first.milestone_id[:8], "伪造证据"))
        self.progress.confirm_evidence("alice", first.milestone_id[:8], "草稿已由我检查")
        self.assertFalse(self.progress.request_completion("alice", self.short_id)[0])
        self.progress.confirm_evidence("alice", second.milestone_id[:8], "评审已由我确认")
        self.assertTrue(self.progress.request_completion("alice", self.short_id)[0])
        self.assertFalse(self.progress.complete("bob", self.short_id))
        self.db.close()
        self.db = connect(self.path)
        require_schema(self.db)
        self.goals = GoalStore(self.db)
        self.progress = GoalProgressStore(self.db, self.goals)
        self.assertTrue(self.progress.complete("alice", self.short_id))
        self.assertEqual("completed", self.goals.get("alice", self.short_id).status)
        self.assertEqual("completed", self.goals.lifecycle("alice", self.short_id))
        self.assertEqual("completed", self.goals.list("alice")[0].status)
        self.assertFalse(self.progress.complete("alice", self.short_id))
        self.assertIsNone(self.goals.pause("alice", self.short_id))
        self.assertIsNone(self.goals.set_field("alice", self.short_id, "title", "不能修改"))
        self.assertIsNone(GoalTaskStore(self.db, self.goals).create(
            "alice", self.short_id, "新任务", "完成"))
        self.assertIsNone(GoalReviewStore(self.db, self.goals).create_schedule_request(
            "alice", self.short_id, "daily", None, "09:00", "Asia/Shanghai"))

    def test_completed_goal_evidence_dispute_keeps_terminal_history(self):
        milestone = self.progress.add("alice", self.short_id, "验收", "用户确认")
        self.goals.confirm("alice", self.short_id)
        self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "已人工验收")
        evidence = self.progress.evidence_for_goal("alice", self.short_id)[0]
        self.assertTrue(self.progress.request_completion("alice", self.short_id)[0])
        self.assertTrue(self.progress.complete("alice", self.short_id))
        self.assertIsNone(self.progress.report_completed_dispute(
            "bob", evidence["evidence_id"][:8], "无法核对"))
        dispute_id = self.progress.report_completed_dispute(
            "alice", evidence["evidence_id"][:8], "原人工依据存在疑问")
        self.assertIsNotNone(dispute_id)
        self.assertIsNone(self.progress.report_completed_dispute(
            "alice", evidence["evidence_id"][:8], "重复"))
        self.assertEqual("open", self.progress.disputes_for_goal(
            "alice", self.short_id)[0]["status"])
        self.assertEqual("completed", self.goals.get("alice", self.short_id).status)
        self.assertEqual(1, self.progress.evidence_for_goal("alice", self.short_id)[0]["valid"])
        self.db.close()
        self.db = connect(self.path)
        require_schema(self.db)
        self.goals = GoalStore(self.db)
        self.progress = GoalProgressStore(self.db, self.goals)
        self.assertEqual("open", self.progress.disputes_for_goal(
            "alice", self.short_id)[0]["status"])
        self.assertFalse(self.progress.resolve_completed_dispute(
            "bob", dispute_id[:8], "冒充处理"))
        self.assertTrue(self.progress.resolve_completed_dispute(
            "alice", dispute_id[:8], "我已重新人工核对原依据"))
        self.assertFalse(self.progress.resolve_completed_dispute(
            "alice", dispute_id[:8], "重复处理"))
        self.assertEqual("user_resolved", self.progress.disputes_for_goal(
            "alice", self.short_id)[0]["status"])
        self.assertIsNotNone(self.progress.report_completed_dispute(
            "alice", evidence["evidence_id"][:8], "再次发现问题"))
        self.assertEqual("completed", self.goals.get("alice", self.short_id).status)

    def test_revision_invalidates_old_evidence_and_completion_request(self):
        milestone = self.progress.add("alice", self.short_id, "报告", "本人验收")
        self.goals.confirm("alice", self.short_id)
        self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "已核对")
        self.assertTrue(self.progress.request_completion("alice", self.short_id)[0])
        self.goals.set_field("alice", self.short_id, "success_criteria", "新标准")
        self.assertFalse(self.progress.complete("alice", self.short_id))
        self.assertEqual("planned", self.progress.list_for_goal("alice", self.short_id)[0].status)
        self.assertFalse(self.progress.evidence_for_goal("alice", self.short_id)[0]["valid"])
        self.goals.confirm("alice", self.short_id)
        self.assertFalse(self.progress.request_completion("alice", self.short_id)[0])
        self.progress.confirm_evidence("alice", milestone.milestone_id[:8], "按新标准重新验收")
        self.assertTrue(self.progress.request_completion("alice", self.short_id)[0])
        self.db.execute("UPDATE goal_completions SET requested_at=? WHERE goal_id=?",
                        ((datetime.now(timezone.utc) - timedelta(minutes=11)).isoformat(),
                         self.goal.goal_id))
        self.assertFalse(self.progress.complete("alice", self.short_id))



if __name__ == "__main__":
    unittest.main()
