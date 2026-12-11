"""A terminal owner reviews the exact delivery produced by a controlled local executor."""

from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from runtime.cli.task_review import accept_result, completion_summary, render_result
from runtime.router import windows_job  # Import the real Windows process class before fixtures patch Popen.
from tests.runtime import test_codex_orchestration as fixtures


class DailyTaskReviewTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.CodexOrchestrationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        task = self.fixture.f
        self.db, self.user, self.session = task.db, task.f.user, task.session
        self.service = self.fixture.service
        self.tree = task.tree
        self.goal_id = task.f.task.goal_id

    def run_delivery(self, mode="success"):
        self.fixture.executor.mode = mode
        job = self.fixture.submit()
        self.fixture.wait(job)
        return job["execution_id"]

    def render(self, execution):
        return render_result(self.db, self.user, self.session, self.service, execution)

    def accept(self, execution):
        return accept_result(self.db, self.user, self.session, self.service, execution)

    def test_preview_then_accept_only_the_displayed_delivery_once(self):
        execution = self.run_delivery()
        summary = completion_summary(self.db, self.user, self.session, self.service, execution)
        self.assertIn("执行成功。变更文件：app.py", summary)
        self.assertIn("test_app 通过（运行 1 项）", summary)
        self.assertNotIn("+VALUE", summary)
        with self.assertRaisesRegex(ValueError, "先.*查看"):
            self.accept(execution)
        with self.assertRaises(ValueError):
            render_result(self.db, self.user, "other-session", self.service, execution)
        text = self.render(execution)
        self.assertIn("+VALUE = 1", text)
        self.assertIn("test_app｜退出码 0", text)
        self.assertIn("确认验收当前任务", text)
        self.assertIn("已签收", self.accept(execution))
        self.assertIn("已签收", self.accept(execution))
        row = self.db.execute("SELECT h.status,t.status,a.status,e.summary FROM agent_handoffs h "
                              "JOIN personal_goal_tasks t ON t.task_id=h.task_id "
                              "JOIN agent_artifacts a ON a.handoff_id=h.handoff_id "
                              "JOIN goal_evidence e ON e.evidence_id=h.verification_evidence_id").fetchone()
        self.assertEqual(("user_verified","completed","checked"), tuple(row)[:3])
        self.assertIn(execution, row[3])
        self.assertIsNotNone(self.db.execute("SELECT resolved_at FROM goal_progress_evidence").fetchone()[0])
        self.assertEqual(1, self.db.execute("SELECT COUNT(*) FROM goal_evidence").fetchone()[0])
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM goal_completions").fetchone()[0])

    def test_changed_receipt_and_worktree_after_preview_block_acceptance(self):
        execution = self.run_delivery()
        self.render(execution)
        unexpected = self.tree / "another.py"
        unexpected.write_text("extra edit")
        with self.assertRaises(ValueError):
            self.accept(execution)
        unexpected.unlink()
        path = Path(self.service.collect_result(self.user, self.session, execution)["diff_path"])
        path.write_bytes(b"changed saved patch")
        with self.assertRaises(ValueError):
            self.accept(execution)
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM goal_evidence").fetchone()[0])
        self.assertEqual("pending", self.db.execute("SELECT status FROM agent_artifacts").fetchone()[0])

    def test_independent_test_failed_cannot_be_accepted(self):
        execution = self.run_delivery("test_failure")
        summary = completion_summary(self.db, self.user, self.session, self.service, execution)
        self.assertIn("执行失败", summary)
        self.assertIn("test_app 失败（退出码 1）", summary)
        self.assertIn("test_app｜退出码 1", self.render(execution))
        with self.assertRaises(ValueError):
            self.accept(execution)
        self.assertEqual("planned", self.db.execute("SELECT status FROM personal_goal_tasks").fetchone()[0])

    def test_skipped_independent_suite_cannot_authorize_completion(self):
        repo = self.fixture.f.root
        (repo / "test_app.py").write_text("import unittest\nclass Skipped(unittest.TestCase):\n"
                                          "    @unittest.skip('unavailable')\n    def test_value(self): pass\n")
        subprocess.run(["git", "-C", str(repo), "add", "test_app.py"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "-qm", "skipped independent suite"], check=True, capture_output=True)
        self.fixture.preview = self.fixture.f.preview()
        execution = self.run_delivery()
        with self.assertRaisesRegex(ValueError, "没有实际通过"):
            self.render(execution)
        with self.assertRaisesRegex(ValueError, "没有实际通过"):
            completion_summary(self.db, self.user, self.session, self.service, execution)
        with self.assertRaises(ValueError):
            self.accept(execution)
        self.assertEqual("planned", self.db.execute("SELECT status FROM personal_goal_tasks").fetchone()[0])

    def test_summary_reports_case_count_and_partial_skip_from_verified_log(self):
        repo = self.fixture.f.root
        with (repo / "test_app.py").open("a", encoding="utf-8") as test:
            test.write("\nclass Additional(unittest.TestCase):\n"
                       "    @unittest.skip('unavailable')\n    def test_optional(self): pass\n")
        subprocess.run(["git", "-C", str(repo), "add", "test_app.py"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "-qm", "one optional case"], check=True, capture_output=True)
        self.fixture.preview = self.fixture.f.preview()
        execution = self.run_delivery()
        summary = completion_summary(self.db, self.user, self.session, self.service, execution)
        self.assertIn("test_app 通过（运行 2 项，跳过 1 项）", summary)

    def test_failure_halfway_rolls_back_all_user_review_changes(self):
        execution = self.run_delivery()
        self.render(execution)
        with patch("runtime.cli.task_review.GoalTaskStore.complete", return_value=(None,"验收失败")):
            with self.assertRaises(ValueError):
                self.accept(execution)
        self.assertEqual("pending", self.db.execute("SELECT status FROM agent_artifacts").fetchone()[0])
        self.assertEqual("needs_verification", self.db.execute("SELECT status FROM agent_handoffs").fetchone()[0])
        self.assertEqual("planned", self.db.execute("SELECT status FROM personal_goal_tasks").fetchone()[0])
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM goal_evidence").fetchone()[0])
        self.assertIsNone(self.db.execute("SELECT resolved_at FROM goal_progress_evidence").fetchone()[0])
        self.assertIn("已签收", self.accept(execution))
