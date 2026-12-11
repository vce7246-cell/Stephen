"""Opt-in Goal Review runner stays within an isolated, authorized v1.1 database."""

import base64
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from runtime.conversation import WeComConfig
from runtime.database.connection import connect, init_db
from runtime.database.repositories import Repository
from runtime.goals.review_runner import main, run_once
from runtime.goals.reviews import GoalReviewStore
from runtime.goals.store import GoalStore
from runtime.harness import PlanCandidate


class SearchPlanner:
    def propose(self, context):
        return (PlanCandidate("finish", response="有来源的进展") if context.tool_results
                else PlanCandidate("tool", "ai_research", "ai_research.search"))


class PublicSources:
    def __init__(self, due):
        self.due = due
        self.version = 1
        self.calls = []

    def get(self, url):
        self.calls.append(url)
        if "github.com/repos/huggingface/transformers/releases" in url:
            return json.dumps([{
                "id": 101, "name": "Release", "tag_name": "v1",
                "published_at": (self.due - timedelta(days=1)).isoformat(),
                "html_url": "https://github.com/huggingface/transformers/releases/tag/v1",
                "body": f"Official release notes version {self.version}", "draft": False,
            }]).encode()
        if url in {"https://openai.com/news/rss.xml", "https://huggingface.co/blog/feed.xml",
                   "https://pytorch.org/blog/feed/"}:
            return b"<rss><channel/></rss>"
        raise AssertionError(url)


class Outbound:
    def __init__(self):
        self.calls = []

    def send_text(self, recipient, message):
        self.calls.append((recipient, message))


class GoalReviewRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "v11.sqlite3"
        self.db = connect(self.path)
        init_db(self.db)
        self.config = WeComConfig("corp", 1, "callback",
            base64.b64encode(os.urandom(32)).decode().rstrip("="),
            "secret", {"member": "user"})

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def test_cli_confirmed_source_grant_is_accepted_then_revoked_by_runner(self):
        from runtime.ai_research.grants import ResearchSourceAccess
        from runtime.cli.__main__ import execute
        from runtime.cli.state import control_revision

        sid = "S-1-5-21-123-456-789-1001"
        def send(command, key):
            return execute(self.db, "user", sid, command, key, command,
                           expected_mode="personal",
                           expected_state=control_revision(self.db, "user"))[0]

        preview = send("预览研究来源授权", "research-runner-preview")
        code = preview.text.rsplit("确认研究来源授权 ", 1)[1][:8]
        self.assertFalse(ResearchSourceAccess(self.db).active("user"))
        command = f"确认研究来源授权 {code}"
        self.assertEqual("completed", send(command, "research-runner-confirm").status)
        grant_id = ResearchSourceAccess(self.db).active("user")[0]
        with patch("runtime.goals.review_runner.WeComConfig.from_environment",
                   return_value=self.config):
            self.assertEqual([], run_once(self.path, grant_id, planner=SearchPlanner(),
                transport=PublicSources(datetime.now(timezone.utc)),
                outbound=Outbound())["processed"])
            with patch("runtime.goals.review_runner.WeComConfig.from_environment",
                       side_effect=AssertionError("environment not used")):
                self.assertEqual([], run_once(self.path, grant_id, planner=SearchPlanner(),
                    transport=PublicSources(datetime.now(timezone.utc)), outbound=Outbound(),
                    wecom_config=self.config)["processed"])
            self.assertEqual("completed", send("停用研究来源授权",
                                               "research-runner-disable").status)
            with self.assertRaisesRegex(ValueError, "active AI Research Grant"):
                run_once(self.path, grant_id, planner=SearchPlanner(),
                         transport=PublicSources(datetime.now(timezone.utc)),
                         outbound=Outbound())

    def test_authorized_review_runs_once_and_restarts_without_repeat(self):
        goals = GoalStore(self.db)
        goal = goals.create("user", "研究动态")
        short = goal.goal_id[:8]
        for field, value in (("success_criteria", "有来源的周报"),
                             ("deadline_note", "无期限"),
                             ("review_rhythm", "每天复查")):
            goals.set_field("user", short, field, value)
        goals.confirm("user", short)
        reviews = GoalReviewStore(self.db, goals)
        reviews.create_schedule_request("user", short, "daily", None,
                                        "09:00", "Asia/Shanghai")
        approval, _ = reviews.preview_authorization("user", short)
        schedule_id = reviews.confirm_authorization("user", approval)
        due = datetime.fromisoformat(Repository(self.db).one(
            "schedules", "schedule_id", schedule_id)["next_run_at"])
        from runtime.ai_research.grants import ResearchSourceAccess
        access = ResearchSourceAccess(self.db)
        code = access.preview("user")
        grant_id = access.confirm("user", code)
        self.assertTrue(grant_id)
        self.db.close()
        sources, outbound = PublicSources(due), Outbound()
        with patch("runtime.goals.review_runner.WeComConfig.from_environment",
                   return_value=self.config):
            first = run_once(self.path, grant_id, now=due, planner=SearchPlanner(),
                             transport=sources, outbound=outbound)
            self.assertEqual("succeeded", first["processed"][0]["outcome"])
            self.assertEqual(1, len(outbound.calls))
            self.assertTrue(sources.calls)
            self.assertEqual([], run_once(self.path, grant_id, now=due,
                planner=SearchPlanner(), transport=sources, outbound=outbound)["processed"])
        self.assertEqual(1, len(outbound.calls))
        self.db = connect(self.path)
        self.assertIn("本次复查变化已通知", GoalReviewStore(self.db).latest_notification_reason(
            "user", short))
        next_due = datetime.fromisoformat(Repository(self.db).one(
            "schedules", "schedule_id", schedule_id)["next_run_at"])
        sources.due = next_due
        sources.version = 2
        with patch("runtime.goals.review_runner.WeComConfig.from_environment",
                   return_value=self.config):
            second = run_once(self.path, grant_id, now=next_due,
                              planner=SearchPlanner(), transport=sources, outbound=outbound)
            self.assertEqual("succeeded", second["processed"][0]["outcome"])
            self.assertEqual([], run_once(self.path, grant_id, now=next_due,
                planner=SearchPlanner(), transport=sources, outbound=outbound)["processed"])
        self.assertEqual(2, self.db.execute(
            "SELECT COUNT(*) FROM workflow_runs r JOIN event_inbox e "
            "ON e.event_id=r.trigger_event_id WHERE r.workflow_id='goal-review' "
            "AND e.subject_ref=? AND r.status IN ('succeeded','succeeded_silent')",
            (goal.goal_id,)).fetchone()[0])
        third_due = datetime.fromisoformat(Repository(self.db).one(
            "schedules", "schedule_id", schedule_id)["next_run_at"])
        with patch("runtime.goals.review_runner.WeComConfig.from_environment",
                   return_value=self.config):
            no_update = run_once(self.path, grant_id, now=third_due,
                                 planner=SearchPlanner(), transport=sources, outbound=outbound)
            self.assertEqual("blocked", no_update["processed"][0]["outcome"])
            self.assertEqual([], run_once(self.path, grant_id, now=third_due,
                planner=SearchPlanner(), transport=sources, outbound=outbound)["processed"])
        self.assertEqual(3, len(outbound.calls))
        self.assertIn("EVIDENCE_INSUFFICIENT", outbound.calls[-1][1])
        self.assertIn("EVIDENCE_INSUFFICIENT", GoalReviewStore(self.db).latest_automated_review("user", short))
        self.assertEqual(1, ResearchSourceAccess(self.db).disable("user"))
        with patch("runtime.goals.review_runner.WeComConfig.from_environment",
                   return_value=self.config):
            with self.assertRaisesRegex(ValueError, "active AI Research Grant"):
                run_once(self.path, grant_id, now=next_due, planner=SearchPlanner(),
                         transport=sources, outbound=outbound)
        self.assertEqual(3, len(outbound.calls))
        self.assertNotEqual(outbound.calls[0][1], outbound.calls[1][1])

    def test_foreground_checks_quietly_and_stops_on_interrupt(self):
        idle = {"created_events": [], "processed": []}
        changed = {"created_events": ["event"], "processed": []}
        output = StringIO()
        with patch("runtime.goals.review_runner.run_once",
                   side_effect=[idle, changed, idle]) as run, patch(
                       "runtime.goals.review_runner.time.sleep",
                       side_effect=[None, None, KeyboardInterrupt]) as sleep, redirect_stdout(output):
            main(["--db", str(self.path), "--research-grant-id", "research",
                  "--serve", "--interval", "0.01",
                  "--models-env", str(self.path.parent / "models.env.txt")])
        self.assertEqual(3, run.call_count)
        self.assertEqual(self.path.parent / "models.env.txt",
                         run.call_args.kwargs["models_path"])
        self.assertEqual(3, sleep.call_count)
        self.assertEqual(2, len(output.getvalue().splitlines()))
        self.assertIn("event", output.getvalue())

    def test_missing_research_grant_does_not_create_events(self):
        with patch("runtime.goals.review_runner.WeComConfig.from_environment",
                   return_value=self.config):
            with self.assertRaisesRegex(ValueError, "active AI Research Grant"):
                run_once(self.path, "missing", planner=SearchPlanner(),
                         transport=PublicSources(datetime.now(timezone.utc)),
                         outbound=Outbound())
        self.assertEqual(0, self.db.execute(
            "SELECT count(*) FROM event_inbox").fetchone()[0])
    def test_rejects_schedule_for_another_bound_user(self):
        goals = GoalStore(self.db)
        goal = goals.create("other", "私人目标")
        short = goal.goal_id[:8]
        for field, value in (("success_criteria", "有结果"),
                             ("deadline_note", "无期限"),
                             ("review_rhythm", "每天复查")):
            goals.set_field("other", short, field, value)
        goals.confirm("other", short)
        reviews = GoalReviewStore(self.db, goals)
        reviews.create_schedule_request("other", short, "daily", None,
                                        "09:00", "Asia/Shanghai")
        approval, _ = reviews.preview_authorization("other", short)
        reviews.confirm_authorization("other", approval)
        with patch("runtime.goals.review_runner.WeComConfig.from_environment",
                   return_value=self.config):
            with self.assertRaisesRegex(ValueError, "another user"):
                run_once(self.path, "research", planner=SearchPlanner(),
                         transport=PublicSources(datetime.now(timezone.utc)),
                         outbound=Outbound())
        self.assertEqual(0, self.db.execute(
            "SELECT count(*) FROM workflow_runs").fetchone()[0])
    def test_rejects_other_workflows_before_execution(self):
        now = datetime.now(timezone.utc)
        Repository(self.db).seed_demo(now, now, "Asia/Shanghai", "daily@09:00")
        with patch("runtime.goals.review_runner.WeComConfig.from_environment",
                   return_value=self.config):
            with self.assertRaisesRegex(ValueError, "isolated v1.1 database"):
                run_once(self.path, "research", now=now, planner=SearchPlanner(),
                         transport=PublicSources(now), outbound=Outbound())
        self.assertEqual(0, self.db.execute(
            "SELECT count(*) FROM workflow_runs").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
