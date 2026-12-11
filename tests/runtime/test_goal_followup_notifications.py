"""Goal follow-up uses durable business facts, never model wording as progress."""

import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import patch

from runtime.__main__ import tick
from runtime.ai_research.provenance import ResearchSourceRefs
from runtime.ai_research.sources import SourceItem
from runtime.core.contracts_v1 import AgentOutcomeV1, VERSION
from runtime.goals.reviews import GoalReviewStore
from tests.runtime.test_goal_review_workflow import GoalReviewWorkflowTests, ReviewedAgent, RecordingOutbound


class FactAgent(ReviewedAgent):
    def __init__(self, fixture):
        super().__init__()
        self.fixture = fixture
        self.version = "body v1"
        self.failure = None
        self.after = None
        self.wrong_owner = False
        from runtime.ai_research.grants import ResearchSourceAccess
        access = ResearchSourceAccess(fixture.db)
        self.grant_override = access.confirm("user-a", access.preview("user-a"))

    def invoke(self, request):
        self.source_ref = uuid4().hex
        grant = self.grant_override or self.fixture.repository.one("schedules", "schedule_id", self.fixture.schedule)["automation_grant_id"]
        item = SourceItem("github-transformers", "github", "101", "https://github.com/huggingface/transformers/releases/tag/v1",
                          "Release", "2026-01-01T00:00:00+00:00", None, "excerpt", "release_notes", False,
                          self.version, False)
        scope = json.loads(self.fixture.repository.one("automation_grants", "grant_id", grant)["scope_json"])
        ResearchSourceRefs(self.fixture.db).record(
            SimpleNamespace(user_ref="other" if self.wrong_owner else "user-a", grant_ref=grant),
            SimpleNamespace(version=scope.get("source_catalog_version", "1")),
            SimpleNamespace(status="success", provenance=[self.source_ref], call_id="research-search"),
            SimpleNamespace(items={self.source_ref: item}))
        result = super().invoke(request)
        if self.failure == "provider":
            result = replace(result, status="blocked", meaningful=None, result_ref=None, summary=None,
                             proposed_notification=None, tool_call_refs=[], provenance_refs=[],
                             error={"code": "provider_unavailable", "category": "execution",
                                    "safe_message": "untrusted provider text", "effect_certainty": "no_effect"})
        elif self.failure == "evidence":
            result = replace(result, tool_call_refs=[], provenance_refs=[])
        elif self.failure == "pending":
            result = replace(result, status="needs_confirmation", meaningful=None, result_ref=None,
                             proposed_notification=None, summary=None,
                             confirmation_request={"target_ref": "local-action", "proposed_effects": ["read-local"],
                                 "expires_at": (datetime.now(timezone.utc)+timedelta(minutes=5)).isoformat(),
                                 "required_user_action": "confirm exact action"})
        if self.after:
            self.after()
        return result


class GoalFollowupTests(unittest.TestCase):
    def setUp(self):
        self.fixture = GoalReviewWorkflowTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.fixture.schedule = self.fixture.activate()
        self.db = self.fixture.db
        self.agent = FactAgent(self.fixture)
        self.outbound = RecordingOutbound()

    def review(self):
        due = datetime.fromisoformat(self.fixture.repository.one("schedules", "schedule_id", self.fixture.schedule)["next_run_at"])
        return tick(self.fixture.repository, due, agent=self.agent,
                    channels=self.fixture.channels(self.outbound))["processed"][0]

    def detail(self):
        return self.fixture.reviews.latest_automated_review("user-a", self.fixture.short_id)

    def test_same_fact_reworded_and_random_reference_does_not_notify_again(self):
        self.review()
        self.agent.safe_summary = "another summary of the same fact"
        self.review()
        self.assertEqual(1, len(self.outbound.calls))
        self.assertIn("无变化", self.detail())

    def test_known_new_version_notifies_once_then_stays_quiet(self):
        self.review()
        self.agent.version = "body v2"
        self.review()
        self.review()
        self.assertEqual(2, len(self.outbound.calls))

    def test_catalog_metadata_change_is_not_a_new_business_fact(self):
        from runtime.ai_research.grants import ResearchSourceAccess
        from runtime.ai_research.sources import SourceCatalog
        self.review()
        access = ResearchSourceAccess(self.db)
        access.catalog = SourceCatalog("1")
        self.agent.grant_override = access.confirm("user-a", access.preview("user-a"))
        self.review()
        self.assertEqual(1, len(self.outbound.calls))

    def test_unknown_source_version_is_not_progress(self):
        self.agent.version = None
        self.review()
        self.assertEqual([], self.outbound.calls)
        self.assertIn("UNKNOWN", self.detail())
        self.assertIn("版本", self.detail())

    def test_provider_failure_has_actionable_blocker_without_fake_evidence(self):
        self.agent.failure = "provider"
        result = self.review()
        self.assertEqual("blocked", result["outcome"])
        self.assertIn("provider_unavailable", self.detail())
        self.assertIn("下一步", self.detail())
        self.assertIn("责任：用户", self.detail())
        self.assertNotIn("untrusted provider text", self.detail())
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM goal_progress_evidence WHERE valid=1").fetchone()[0])
        self.assertEqual(1, len(self.outbound.calls))

    def test_insufficient_evidence_records_blocker_and_never_completes_goal(self):
        self.agent.failure = "evidence"
        self.assertEqual("blocked", self.review()["outcome"])
        self.assertIn("EVIDENCE_INSUFFICIENT", self.detail())
        self.assertIn("已做", self.detail())
        self.assertIn("下一步", self.detail())
        self.assertFalse(self.fixture.goals.is_completed(self.fixture.goal.goal_id))

    def test_pause_termination_revoke_and_deadline_before_notice_prevent_send(self):
        for action in ("pause", "terminate", "revoke", "deadline"):
            with self.subTest(action=action):
                fixture = GoalReviewWorkflowTests()
                fixture.setUp()
                try:
                    fixture.schedule = fixture.activate()
                    agent, outbound = FactAgent(fixture), RecordingOutbound()
                    def stop():
                        if action == "pause":
                            fixture.goals.pause("user-a", fixture.short_id)
                        elif action == "terminate":
                            fixture.goals.request_termination("user-a", fixture.short_id)
                            fixture.goals.terminate("user-a", fixture.short_id)
                        elif action == "revoke":
                            fixture.db.execute("UPDATE automation_grants SET status='revoked' WHERE workflow_id='goal-review'")
                        else:
                            fixture.db.execute("UPDATE personal_goals SET deadline_note='2020-01-01T00:00:00+08:00'")
                    agent.after = stop
                    due = datetime.fromisoformat(fixture.repository.one("schedules", "schedule_id", fixture.schedule)["next_run_at"])
                    tick(fixture.repository, due, agent=agent, channels=fixture.channels(outbound))
                    self.assertEqual([], outbound.calls)
                finally:
                    fixture.tearDown()

    def test_unknown_receipt_cannot_be_replayed_with_new_random_reference(self):
        class Unknown(RecordingOutbound):
            def send_text(self, recipient, message):
                super().send_text(recipient, message)
                raise TimeoutError("unknown after send")
        self.outbound = Unknown()
        self.review()
        self.review()
        self.assertEqual(1, len(self.outbound.calls))
        self.assertIn("未确认", self.fixture.reviews.latest_notification_reason("user-a", self.fixture.short_id))

    def interrupt_notice_checkpoint(self, result):
        run = self.fixture.repository.one("workflow_runs", "run_id", result["run_id"])
        self.db.execute("UPDATE workflow_runs SET status='running',finished_at=NULL WHERE run_id=?", (run["run_id"],))
        self.db.execute("UPDATE event_inbox SET processing_status='claimed' WHERE event_id=?", (run["trigger_event_id"],))
        self.db.execute("UPDATE workflow_steps SET status='running',output_ref=NULL WHERE run_id=? AND step_key='review-notification'", (run["run_id"],))
        self.db.execute("UPDATE goal_notification_claims SET status='pending' WHERE run_id=?", (run["run_id"],))
        return datetime.fromisoformat(run["created_at"])

    def test_receipt_recovery_finishes_original_checkpoint_without_sending(self):
        result = self.review()
        now = self.interrupt_notice_checkpoint(result)
        recovered = tick(self.fixture.repository, now, agent=self.agent, channels=self.fixture.channels(self.outbound))
        self.assertEqual("succeeded", recovered["processed"][0]["outcome"])
        self.assertEqual(1, len(self.outbound.calls))
        step = self.fixture.repository.step(result["run_id"], "review-notification")
        self.assertEqual("succeeded", step["status"])

    def test_unknown_receipt_recovery_does_not_replay_original_step(self):
        class Unknown(RecordingOutbound):
            def send_text(self, recipient, message):
                super().send_text(recipient, message)
                raise TimeoutError("unknown")
        self.outbound = Unknown()
        result = self.review()
        now = self.interrupt_notice_checkpoint(result)
        recovered = tick(self.fixture.repository, now, agent=self.agent, channels=self.fixture.channels(self.outbound))
        self.assertEqual("blocked", recovered["processed"][0]["outcome"])
        self.assertEqual(1, len(self.outbound.calls))

    def test_invalid_agent_checkpoint_cannot_be_overridden_by_saved_progress(self):
        result = self.review()
        now = self.interrupt_notice_checkpoint(result)
        saved = self.db.execute("SELECT outcome_id,payload_json FROM agent_outcomes WHERE run_id=?", (result["run_id"],)).fetchone()
        data = json.loads(saved["payload_json"])
        data["invocation_id"] = "wrong-invocation"
        self.db.execute("UPDATE agent_outcomes SET payload_json=? WHERE outcome_id=?", (json.dumps(data), saved["outcome_id"]))
        recovered = tick(self.fixture.repository, now, agent=self.agent, channels=self.fixture.channels(self.outbound))
        self.assertEqual("blocked", recovered["processed"][0]["outcome"])
        self.assertEqual(1, len(self.outbound.calls))
        self.assertIn("INVALID_AGENT_CHECKPOINT", self.detail())

    def test_blocker_is_deduplicated_but_remains_blocked_after_delivery(self):
        self.agent.failure = "provider"
        for _ in range(2):
            self.assertEqual("blocked", self.review()["outcome"])
        self.assertEqual(1, len(self.outbound.calls))
        self.assertIn("受阻", self.detail())

    def test_new_blocker_after_recovery_is_a_new_business_transition(self):
        self.agent.failure = "provider"
        self.review()
        self.agent.failure = None
        self.review()
        self.agent.failure = "provider"
        self.review()
        self.review()
        self.assertEqual(3, len(self.outbound.calls))

    def test_shared_control_query_exposes_run_evidence_and_next_step(self):
        from runtime.cli.__main__ import execute
        result = self.review()
        response, _ = execute(self.db, "user-a", "S-1-5-21-123-456-789-1001",
                              "目标详情 " + self.fixture.short_id, None, None)
        self.assertIn("下一步", response.text)
        self.assertIn(result["run_id"], response.text)
        self.assertIn("新进展", response.text)

    def test_pending_confirmation_is_visible_and_does_not_grant_action(self):
        self.agent.failure = "pending"
        self.assertEqual("blocked", self.review()["outcome"])
        self.assertIn("待确认", self.detail())
        self.assertIn("原", self.detail())
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM goal_completions").fetchone()[0])

    def test_wrong_owner_provenance_is_unknown_not_progress(self):
        self.agent.wrong_owner = True
        self.review()
        self.assertEqual([], self.outbound.calls)
        self.assertIn("UNKNOWN", self.detail())

    def test_goal_grant_cannot_substitute_for_source_grant(self):
        self.agent.grant_override = self.fixture.repository.one("schedules", "schedule_id", self.fixture.schedule)["automation_grant_id"]
        self.review()
        self.assertIn("来源授权缺失", self.detail())
        self.assertTrue(all("新进展" not in text for _, text in self.outbound.calls))

    def source_grant(self):
        from runtime.ai_research.grants import ResearchSourceAccess
        access = ResearchSourceAccess(self.db)
        gid = access.confirm("user-a", access.preview("user-a"))
        self.assertIsNotNone(gid)
        self.agent.grant_override = gid
        return gid

    def test_revoked_source_grant_is_a_blocker_not_progress(self):
        gid = self.source_grant()
        self.agent.after = lambda: self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id=?", (gid,))
        self.review()
        self.assertIn("来源授权缺失", self.detail())
        self.assertTrue(all("新进展" not in text for _, text in self.outbound.calls))

    def test_source_revocation_between_claim_and_send_blocks_progress(self):
        from runtime.goals.notifications import GoalNotificationClaims
        gid = self.source_grant()
        original = GoalNotificationClaims.claim
        def revoke(store, *args):
            result = original(store, *args)
            self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id=?", (gid,))
            return result
        with patch.object(GoalNotificationClaims, "claim", revoke):
            self.review()
        self.assertEqual([], self.outbound.calls)

    def test_evidence_withdrawal_between_claim_and_send_blocks_progress(self):
        from runtime.goals.notifications import GoalNotificationClaims
        from runtime.goals.progress import GoalProgressStore
        original = GoalNotificationClaims.claim
        def withdraw(store, *args):
            result = original(store, *args)
            eid = self.db.execute("SELECT evidence_id FROM goal_progress_evidence WHERE valid=1").fetchone()[0]
            self.assertTrue(GoalProgressStore(self.db).invalidate_evidence("user-a", eid[:8], "原结果已撤回"))
            return result
        with patch.object(GoalNotificationClaims, "claim", withdraw):
            self.review()
        self.assertEqual([], self.outbound.calls)

    def test_unrecognized_version_marker_is_unknown(self):
        self.agent.after = lambda: self.db.execute("UPDATE ai_research_source_refs SET source_version='maybe'")
        self.review()
        self.assertEqual([], self.outbound.calls)
        self.assertIn("UNKNOWN", self.detail())

    def test_goal_revision_change_is_visible_without_new_progress(self):
        self.agent.after = lambda: self.fixture.goals.set_field("user-a", self.fixture.short_id, "success_criteria", "更严格的结果")
        self.review()
        self.assertEqual([], self.outbound.calls)
        self.assertIn("GOAL_STATE_CHANGED", self.detail())

    def test_historical_unmapped_unknown_claim_is_not_replayed(self):
        class Unknown(RecordingOutbound):
            def send_text(self, recipient, message):
                super().send_text(recipient, message)
                raise TimeoutError("unknown")
        self.outbound = Unknown()
        self.review()
        self.db.execute("DELETE FROM goal_review_feedback")  # Synthetic pre-0050 history.
        self.review()
        self.assertEqual(1, len(self.outbound.calls))
        self.assertIn("未确认", self.fixture.reviews.latest_notification_reason("user-a", self.fixture.short_id))

    def test_unknown_agent_exception_records_query_only_and_does_not_retry(self):
        calls = []
        def fail(request):
            calls.append(request)
            raise RuntimeError("do not expose exception details")
        self.agent.invoke = fail
        first = self.review()
        self.assertEqual("blocked", first["outcome"])
        self.assertIn("UNKNOWN_AGENT_EFFECT", self.detail())
        self.assertNotIn("exception details", self.detail())
        self.assertEqual([], self.outbound.calls)
        self.assertEqual([], tick(self.fixture.repository, datetime.now(timezone.utc), agent=self.agent,
                                 channels=self.fixture.channels(self.outbound))["processed"])
        self.assertEqual(1, len(calls))

    def test_feedback_does_not_bypass_r2_direct_acceptance_or_revalidation(self):
        from runtime.goals.progress import GoalProgressStore
        goals = self.fixture.goals
        goals.set_field("user-a", self.fixture.short_id, "completion_mode", "direct")
        goals.confirm("user-a", self.fixture.short_id)
        self.fixture.reviews.create_schedule_request("user-a", self.fixture.short_id, "daily", None, "09:00", "Asia/Shanghai")
        self.fixture.schedule = self.fixture.activate()
        self.review()
        progress = GoalProgressStore(self.db)
        self.assertFalse(progress.request_completion("user-a", self.fixture.short_id)[0])
        self.assertTrue(progress.confirm_direct_evidence("user-a", self.fixture.short_id, "用户验收全部标准"))
        self.assertTrue(progress.request_completion("user-a", self.fixture.short_id)[0])
        eid = self.db.execute("SELECT evidence_id FROM goal_progress_evidence WHERE evidence_type='user_confirmation'").fetchone()[0]
        self.assertTrue(progress.invalidate_evidence("user-a", eid[:8], "人工观察撤回"))
        self.assertFalse(progress.complete("user-a", self.fixture.short_id))
        progress.confirm_direct_evidence("user-a", self.fixture.short_id, "补充新证据重新验收")
        self.assertTrue(progress.request_completion("user-a", self.fixture.short_id)[0])
        self.assertTrue(progress.complete("user-a", self.fixture.short_id))

    def test_old_or_other_session_preview_does_not_pause_goal(self):
        from runtime.conversation.control import ControlAgent
        from runtime.conversation.control_approval import ControlApproval
        agent = ControlAgent(self.db)
        first, second = agent.create_session("user-a"), agent.create_session("user-a")
        approvals = ControlApproval(self.db)
        preview = approvals.preview(first, "user-a", "暂停目标 " + self.fixture.short_id, None)
        self.assertIsNotNone(preview)
        self.assertIsNone(approvals.claim(second, "user-a", preview[0])[0])
        self.fixture.goals.set_field("user-a", self.fixture.short_id, "success_criteria", "修订后的标准")
        self.assertIsNone(approvals.claim(first, "user-a", preview[0])[0])
        self.assertNotEqual("paused", self.fixture.goals.get("user-a", self.fixture.short_id).status)

    def test_new_blocker_feedback_invalidates_old_control_preview(self):
        from runtime.conversation.control import ControlAgent
        from runtime.conversation.control_approval import ControlApproval
        session = ControlAgent(self.db).create_session("user-a")
        approvals = ControlApproval(self.db)
        preview = approvals.preview(session, "user-a", "暂停目标 " + self.fixture.short_id, None)
        self.agent.failure = "provider"
        self.review()
        self.assertIsNone(approvals.claim(session, "user-a", preview[0])[0])

    def test_real_harness_mock_provider_failure_retains_safe_reason(self):
        from runtime.ai_research import AIResearchCapability, ResearchConnection
        from runtime.harness import Harness
        from runtime.harness.gateway import HarnessGateway
        from runtime.harness.store import HarnessStore
        from runtime.model_errors import LLMClientError
        grant = self.source_grant()
        due = datetime.fromisoformat(self.fixture.repository.one("schedules", "schedule_id", self.fixture.schedule)["next_run_at"])
        class FailedPlanner:
            def propose(self, context):
                raise LLMClientError("SECRET should not appear in feedback")
        class NoNetwork:
            def get(self, url):
                raise AssertionError("no source request allowed")
        research = AIResearchCapability(self.fixture.repository, ResearchConnection("user-a", grant, "Asia/Shanghai"),
                                       NoNetwork(), clock=lambda: due)
        self.agent = HarnessGateway(Harness(FailedPlanner(), ai_research=research, store=HarnessStore(self.db)), clock=lambda: due)
        self.assertEqual("blocked", self.review()["outcome"])
        self.assertIn("provider_unavailable", self.detail())
        self.assertNotIn("SECRET", self.detail())
        self.assertEqual(1, len(self.outbound.calls))
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM goal_progress_evidence").fetchone()[0])

    def test_encrypted_wecom_and_cli_read_the_same_feedback(self):
        from runtime.cli.__main__ import execute
        from runtime.conversation.wecom_dev import create_app
        from tests.runtime.test_wecom_adapter import WeComTests
        result = self.review()
        fixture = WeComTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        fixture.config = replace(fixture.config, sender_users={"alice": "user-a"})
        with patch("runtime.conversation.wecom_dev.WeComConfig.from_environment", return_value=fixture.config), patch(
                "runtime.conversation.wecom_dev.model_client", side_effect=AssertionError("no model")):
            app, service = create_app(self.fixture.path, None, control_only=True)
        service.adapter.outbound = fixture.outbound
        self.addCleanup(lambda: service._gateway_local.gateway.agent.harness.store.db.close())
        command = "目标详情 " + self.fixture.short_id
        query, body = fixture.callback(msg_id=uuid4().hex, text=command)
        self.assertEqual("200 OK", fixture.call_app(app, "POST", query, body)[0])
        self.assertTrue(service.process_one())
        mobile = fixture.outbound.calls[-1][1]
        cli = execute(self.db, "user-a", "S-1-5-21-123-456-789-1001", command, None, None)[0].text
        for text in (mobile, cli):
            self.assertIn(result["run_id"], text)
            self.assertIn("新进展", text)
            self.assertIn("责任：用户", text)

    def test_reference_revalidation_is_independent_of_timestamp_ties(self):
        from tests.runtime.test_goal_evidence_references import GoalEvidenceReferenceTests
        fixture = GoalEvidenceReferenceTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        stamp = datetime.now(timezone.utc)
        with patch("runtime.goals.progress.datetime") as clock, patch("runtime.goals.progress.uuid4", side_effect=[
                SimpleNamespace(hex="f" * 32), SimpleNamespace(hex="a" * 32)]):
            clock.now.return_value = stamp
            fixture.confirm(fixture.first, fixture.source)
            fixture.confirm(fixture.second)
        self.assertIsNotNone(fixture.tasks.cancel("alice", fixture.task.task_id[:8]))
        self.assertFalse(fixture.progress.request_completion("alice", fixture.gid)[0])
        rows = fixture.progress.evidence_for_goal("alice", fixture.gid)
        self.assertEqual(rows[0]["recorded_at"], rows[1]["recorded_at"])
        self.assertEqual(fixture.second.milestone_id, rows[0]["milestone_id"])
        self.assertTrue(rows[0]["valid"])  # The first sorted row is the unrelated acceptance.
        by_milestone = {r["milestone_id"]: r for r in rows}
        self.assertFalse(by_milestone[fixture.first.milestone_id]["valid"])
        self.assertTrue(by_milestone[fixture.second.milestone_id]["valid"])


class GoalFeedbackMigrationTests(unittest.TestCase):
    def old_fixture(self):
        from runtime.database import connection
        fixture = GoalReviewWorkflowTests()
        prior = [p for p in connection._files() if p.name < "0050_"]
        with patch.object(connection, "_files", return_value=prior):
            fixture.setUp()
        self.addCleanup(fixture.tearDown)
        schedule = fixture.activate()
        grant = fixture.repository.one("schedules", "schedule_id", schedule)["automation_grant_id"]
        fixture.db.execute("INSERT INTO ai_research_source_refs VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("old-source", "user-a", grant, "old-call", "1", "github-transformers", "101",
             "https://example.org/old", "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
        return fixture, prior

    def test_0050_keeps_historical_versions_unknown_and_reentry_preserves_rows(self):
        from runtime.database.connection import init_db, require_schema
        fixture, prior = self.old_fixture()
        source = tuple(fixture.db.execute("SELECT * FROM ai_research_source_refs").fetchone())
        goal = tuple(fixture.db.execute("SELECT * FROM personal_goals").fetchone())
        init_db(fixture.db)
        require_schema(fixture.db)
        row = fixture.db.execute("SELECT * FROM ai_research_source_refs").fetchone()
        self.assertEqual(source, tuple(row)[:-1])
        self.assertIsNone(row["source_version"])
        self.assertEqual(goal, tuple(fixture.db.execute("SELECT * FROM personal_goals").fetchone()))
        self.assertEqual(0, fixture.db.execute("SELECT count(*) FROM goal_review_feedback").fetchone()[0])
        init_db(fixture.db)
        self.assertEqual(1, fixture.db.execute("SELECT count(*) FROM ai_research_source_refs").fetchone()[0])

    def test_0050_failure_rolls_back_without_changing_old_evidence(self):
        from runtime.database import connection
        import sqlite3
        from pathlib import Path
        fixture, prior = self.old_fixture()
        source = tuple(fixture.db.execute("SELECT * FROM ai_research_source_refs").fetchone())
        original = next(p for p in connection._files() if p.name.startswith("0050_"))
        broken = Path(fixture.temp.name)/original.name
        broken.write_text(original.read_text(encoding="utf-8")+"\nINSERT INTO missing_table VALUES (1);", encoding="utf-8")
        with patch.object(connection, "_files", return_value=[*prior, broken]):
            with self.assertRaises(sqlite3.OperationalError):
                connection.init_db(fixture.db)
        self.assertEqual(source, tuple(fixture.db.execute("SELECT * FROM ai_research_source_refs").fetchone()))
        self.assertNotIn("source_version", [row[1] for row in fixture.db.execute("PRAGMA table_info(ai_research_source_refs)")])
        self.assertFalse(fixture.db.in_transaction)

