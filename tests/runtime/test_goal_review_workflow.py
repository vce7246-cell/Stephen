"""Goal Review authorization, scheduling, execution and delivery in an isolated database."""

import base64
import json
import hashlib
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from runtime.__main__ import tick
from runtime.core.agent_gateway import MockAgentGateway
from runtime.ai_research import AIResearchCapability, ResearchConnection
from runtime.harness import Harness, PlanCandidate
from runtime.harness.gateway import HarnessGateway
from runtime.harness.store import HarnessStore
from runtime.conversation.wecom import WeComConfig
from runtime.core.clock import utc_text
from runtime.core.contracts_v1 import AgentOutcomeV1, NotificationProposalV1, VERSION
from runtime.database.connection import connect, init_db, require_schema
from runtime.database.repositories import Repository
from runtime.goals.reviews import GoalReviewStore
from runtime.goals.progress import GoalProgressStore
from runtime.goals.gateway import GoalGateway
from runtime.goals.tasks import GoalTaskStore
from runtime.goals.store import GoalStore
from runtime.notifications.channels.wecom import wecom_channel_registry
from runtime.scheduler.service import Scheduler


class RecordingOutbound:
    def __init__(self):
        self.calls = []

    def send_text(self, recipient, message):
        self.calls.append((recipient, message))


class ReviewedAgent:
    def __init__(self, source_fixture=None):
        self.source_fixture = source_fixture
        self.source_version = "v1"
        self.calls = []
        self.notice_title = "reviewed new sourced material"
        self.safe_summary = "有来源的研究进展；目标仍需人工判断"
        self.source_ref = "official-source"

    def invoke(self, request):
        self.calls.append(request)
        source_ref = self.source_ref + (self.source_version if self.source_version != "v1" else "")
        if self.source_fixture:
            from runtime.ai_research.grants import ResearchSourceAccess, active_source_grants
            source_db = self.source_fixture.db
            user = request.authorization_context["user_ref"]
            grants = active_source_grants(source_db, user)
            access = ResearchSourceAccess(source_db)
            source_grant = grants[0] if grants else access.confirm(user, access.preview(user))
            self.source_fixture.db.execute(
                "INSERT OR IGNORE INTO ai_research_source_refs "
                "(provenance_ref,user_ref,grant_ref,search_call_ref,source_catalog_version,source_id,stable_id,"
                "canonical_url,published_at,observed_at,source_version) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (source_ref, request.authorization_context["user_ref"],
                 source_grant, "research-search", "2", "github-transformers", self.source_ref,
                 "https://example.org/" + self.source_ref, "2026-01-01T00:00:00+00:00",
                 "2026-01-01T00:00:00+00:00", "body:" + hashlib.sha256(self.source_version.encode()).hexdigest()))
        source_ref = source_ref if self.source_fixture else self.source_ref
        return AgentOutcomeV1(
            contract_version=VERSION, invocation_id=request.invocation_id,
            workflow_run_id=request.workflow_run_id, status="completed", meaningful=True,
            result_ref="research:verified", summary="有来源的研究进展；目标仍需人工判断",
            selected_skills=["ai-research"], tool_call_refs=["research-search"],
            observed_effects=["read-external"], provenance_refs=[source_ref],
            proposed_notification=NotificationProposalV1(
                VERSION, request.workflow_run_id, "goal-review", "normal", [source_ref],
                self.notice_title, self.safe_summary))


class GoalReviewWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "goal-review.sqlite3"
        self.db = connect(self.path)
        init_db(self.db)
        self.goals = GoalStore(self.db)
        self.reviews = GoalReviewStore(self.db, self.goals)
        self.repository = Repository(self.db)
        self.goal = self.goals.create("user-a", "持续整理 AI Agent 研究动态")
        self.short_id = self.goal.goal_id[:8]
        for field, value in (("success_criteria", "有来源的周报"),
                             ("deadline_note", "无期限"),
                             ("review_rhythm", "每天复查")):
            self.goals.set_field("user-a", self.short_id, field, value)
        self.goals.confirm("user-a", self.short_id)
        self.reviews.create_schedule_request("user-a", self.short_id,
                                             "daily", None, "09:00", "Asia/Shanghai")

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def activate(self):
        approval_id, _ = self.reviews.preview_authorization("user-a", self.short_id)
        schedule_id = self.reviews.confirm_authorization("user-a", approval_id)
        self.assertIsNotNone(schedule_id)
        return schedule_id

    def channels(self, outbound):
        config = WeComConfig("corp", 1, "callback", base64.b64encode(b"x" * 32).decode()[:-1],
                             "secret", {"member-a": "user-a"})
        return wecom_channel_registry(config, outbound)

    def test_explicit_approval_is_scoped_single_use_and_revocable(self):
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM schedules").fetchone()[0])
        self.assertEqual("blocked", self.goals.lifecycle("user-a", self.short_id))
        approval_id, _ = self.reviews.preview_authorization("user-a", self.short_id)
        self.assertIsNone(self.reviews.confirm_authorization("user-b", approval_id))
        schedule_id = self.reviews.confirm_authorization("user-a", approval_id)
        self.assertIsNotNone(schedule_id)
        self.assertIsNone(self.reviews.confirm_authorization("user-a", approval_id))
        grant_id = self.repository.one("schedules", "schedule_id", schedule_id)["automation_grant_id"]
        self.assertTrue(self.repository.valid_goal_review(schedule_id, grant_id, self.goal.goal_id,
                                                          datetime.now(timezone.utc)))
        self.assertFalse(self.repository.valid_goal_review(schedule_id, grant_id, "other-goal",
                                                           datetime.now(timezone.utc)))
        self.assertTrue(self.reviews.cancel_schedule_request("user-a", self.short_id))
        self.assertEqual("revoked", self.repository.one("automation_grants", "grant_id", grant_id)["status"])
        self.assertEqual(0, self.repository.one("schedules", "schedule_id", schedule_id)["enabled"])

    def test_incomplete_source_grant_does_not_claim_goal_review_ready(self):
        self.activate()
        now = datetime.now(timezone.utc)
        scope = {"version": 1, "capabilities": ["ai-research-search", "ai-research-read"]}
        self.db.execute("""INSERT INTO automation_grants
            (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
             status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
            VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""",
            ("incomplete-source", "daily-ai-research-briefing", "user-a",
             json.dumps(scope), json.dumps({"version": 1, "channels": []}),
             "Asia/Shanghai", utc_text(now - timedelta(seconds=1)),
             utc_text(now + timedelta(days=1)), utc_text(now), utc_text(now), utc_text(now)))
        self.assertTrue(self.repository.valid_grant(
            "incomplete-source", "daily-ai-research-briefing", now))
        self.assertEqual("blocked", self.goals.lifecycle("user-a", self.short_id))
        class Agent:
            harness = type("Harness", (), {"turns": lambda self, session, user: ()})()
        detail = GoalGateway(Agent(), GoalStore(self.db))._format(
            GoalStore(self.db).get("user-a", self.short_id))
        self.assertIn("缺少有效 AI Research 来源授权", detail)
        self.db.execute("UPDATE automation_grants SET scope_json='[]' "
                        "WHERE grant_id='incomplete-source'")
        self.assertEqual("blocked", self.goals.lifecycle("user-a", self.short_id))
        self.db.execute("UPDATE automation_grants SET scope_json=? "
                        "WHERE grant_id='incomplete-source'",
                        (json.dumps({"source_catalog_version": "1",
                                     "sources": ["github-transformers", "blog-openai"],
                                     "capabilities": None}),))
        self.assertEqual("blocked", self.goals.lifecycle("user-a", self.short_id))

    def test_changed_request_or_goal_invalidates_preview(self):
        approval_id, _ = self.reviews.preview_authorization("user-a", self.short_id)
        self.reviews.create_schedule_request("user-a", self.short_id,
                                             "weekly", 4, "09:00", "Asia/Shanghai")
        self.assertEqual("cancelled", self.db.execute(
            "SELECT status FROM goal_review_approvals WHERE substr(approval_id,1,8)=?",
            (approval_id,)).fetchone()[0])
        self.assertIsNone(self.reviews.confirm_authorization("user-a", approval_id))
        approval_id, _ = self.reviews.preview_authorization("user-a", self.short_id)
        self.goals.pause("user-a", self.short_id)
        self.assertIsNone(self.reviews.confirm_authorization("user-a", approval_id))
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM schedules").fetchone()[0])

    def test_user_rechecks_goal_source_without_changing_evidence(self):
        schedule_id = self.activate()
        due = datetime.fromisoformat(self.repository.one(
            "schedules", "schedule_id", schedule_id)["next_run_at"])
        self.assertEqual("succeeded", tick(self.repository, due, agent=ReviewedAgent(self),
                                            channels=self.channels(RecordingOutbound()))["processed"][0]["outcome"])
        evidence = self.db.execute(
            "SELECT * FROM goal_progress_evidence WHERE goal_id=? AND source_run_id IS NOT NULL",
            (self.goal.goal_id,)).fetchone()
        class Research:
            connection = type("Connection", (), {"user_ref": "user-a"})()
            status = "available"
            calls = []

            def recheck_source(self, ref):
                self.calls.append(ref)
                return self.status

        class Agent:
            harness = type("Harness", (), {"turns": lambda self, session, user: ()})()

        research = Research()
        gateway = GoalGateway(Agent(), GoalStore(self.db), research=research)
        reply = gateway.interactive("session", "user-a",
                                    f"复核目标证据 {evidence['evidence_id'][:8]}")
        self.assertEqual("completed", reply.state)
        self.assertIn("本次可访问", reply.text)
        self.assertEqual(["official-source"], research.calls)
        self.assertIn("来源复核", gateway._format(GoalStore(self.db).get("user-a", self.short_id)))
        research.status = "indeterminate"
        self.assertIn("暂不可判断", gateway.interactive("session", "user-a",
            f"复核目标证据 {evidence['evidence_id'][:8]}").text)
        research.status = "authorization_required"
        self.assertIn("来源授权缺失", gateway.interactive("session", "user-a",
            f"复核目标证据 {evidence['evidence_id'][:8]}").text)
        self.assertEqual(3, self.db.execute(
            "SELECT count(*) FROM goal_source_rechecks WHERE evidence_id=?",
            (evidence["evidence_id"],)).fetchone()[0])
        self.assertEqual(1, self.db.execute(
            "SELECT valid FROM goal_progress_evidence WHERE evidence_id=?",
            (evidence["evidence_id"],)).fetchone()[0])
        self.assertEqual("waiting_input", gateway.interactive("session", "user-b",
            f"复核目标证据 {evidence['evidence_id'][:8]}").state)
        self.db.close()
        self.db = connect(self.path)
        require_schema(self.db)
        self.assertEqual("authorization_required", GoalProgressStore(self.db).latest_source_recheck(
            "user-a", evidence["evidence_id"])["status"])

    def test_due_review_runs_once_and_restart_keeps_evidence(self):
        schedule_id = self.activate()
        schedule = self.repository.one("schedules", "schedule_id", schedule_id)
        due = datetime.fromisoformat(schedule["next_run_at"]) + timedelta(seconds=1)
        outbound, agent = RecordingOutbound(), ReviewedAgent(self)
        result = tick(self.repository, due, agent=agent, channels=self.channels(outbound))
        self.assertEqual("succeeded", result["processed"][0]["outcome"],
                         (result, [dict(row) for row in self.db.execute("SELECT * FROM workflow_runs")]))
        self.assertEqual(1, len(agent.calls))
        self.assertEqual([f"goal:{self.goal.goal_id}"], agent.calls[0].trigger["input_refs"])
        self.assertEqual(1, len(outbound.calls))
        self.assertEqual([], tick(self.repository, due, agent=agent,
                                  channels=self.channels(outbound))["processed"])
        self.db.close()
        self.db = connect(self.path)
        require_schema(self.db)
        self.repository = Repository(self.db)
        self.reviews = GoalReviewStore(self.db)
        self.assertIn("Tool 来源可追溯", self.reviews.latest_automated_review("user-a", self.short_id))
        self.assertEqual([], tick(self.repository, due, agent=agent,
                                  channels=self.channels(outbound))["processed"])
        self.assertEqual(1, len(outbound.calls))

    def test_review_only_shows_sources_registered_to_goal_owner(self):
        schedule_id = self.activate()
        due = datetime.fromisoformat(self.repository.one(
            "schedules", "schedule_id", schedule_id)["next_run_at"])
        agent = ReviewedAgent()
        self.assertEqual("blocked", tick(self.repository, due, agent=agent,
            channels=self.channels(RecordingOutbound()))["processed"][0]["outcome"])
        grant_id = self.repository.one("schedules", "schedule_id", schedule_id)["automation_grant_id"]
        source_url = "https://example.org/owner-source"
        self.db.execute("INSERT INTO ai_research_source_refs "
                        "(provenance_ref,user_ref,grant_ref,search_call_ref,"
                        "source_catalog_version,source_id,stable_id,canonical_url,"
                        "published_at,observed_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (agent.source_ref, "another-user", grant_id, "research-search",
                         "test", "official", "article-1", source_url,
                         due.isoformat(), due.isoformat()))
        detail = self.reviews.latest_automated_review("user-a", self.short_id)
        self.assertIn("来源待核验", detail)
        self.assertNotIn(source_url, detail)
        self.db.execute("UPDATE ai_research_source_refs SET user_ref='user-a' "
                        "WHERE provenance_ref=?", (agent.source_ref,))
        detail = self.reviews.latest_automated_review("user-a", self.short_id)
        self.assertIn("Tool 来源可追溯", detail)
        self.assertIn(source_url, detail)

    def test_two_review_cycles_and_restart_do_not_duplicate_delivery(self):
        schedule_id = self.activate()
        agent, outbound = ReviewedAgent(self), RecordingOutbound()
        for cycle in range(2):
            due = datetime.fromisoformat(
                self.repository.one("schedules", "schedule_id", schedule_id)["next_run_at"])
            self.assertEqual("succeeded" if cycle == 0 else "succeeded_silent",
                tick(self.repository, due, agent=agent,
                     channels=self.channels(outbound))["processed"][0]["outcome"])
            self.db.close()
            self.db = connect(self.path)
            require_schema(self.db)
            self.repository = Repository(self.db)
            if cycle == 0:
                # Simulate a crash after a durable receipt but before claim reconciliation.
                self.db.execute("UPDATE goal_notification_claims SET status='pending'")
            self.assertEqual([], tick(self.repository, due, agent=agent,
                channels=self.channels(outbound))["processed"])
            self.assertEqual(cycle + 1, len(agent.calls))
            self.assertEqual(1, len(outbound.calls))
        self.assertEqual(1, self.db.execute(
            "SELECT count(*) FROM workflow_runs WHERE workflow_id='goal-review' "
            "AND status='succeeded_silent'").fetchone()[0])
        self.assertEqual("delivered", self.db.execute(
            "SELECT status FROM goal_notification_claims").fetchone()[0])
        agent.safe_summary = "新证据已确认：需要重新评估目标"
        due = datetime.fromisoformat(
            self.repository.one("schedules", "schedule_id", schedule_id)["next_run_at"])
        self.assertEqual("succeeded_silent", tick(self.repository, due, agent=agent,
            channels=self.channels(outbound))["processed"][0]["outcome"])
        self.assertEqual(1, len(outbound.calls))
        agent.source_version = "v2"
        due = datetime.fromisoformat(self.repository.one(
            "schedules", "schedule_id", schedule_id)["next_run_at"])
        self.assertEqual("succeeded", tick(self.repository, due, agent=agent,
            channels=self.channels(outbound))["processed"][0]["outcome"])
        self.assertEqual(2, len(outbound.calls))
        agent.source_ref = "new-official-source"
        due = datetime.fromisoformat(
            self.repository.one("schedules", "schedule_id", schedule_id)["next_run_at"])
        self.assertEqual("succeeded", tick(self.repository, due, agent=agent,
            channels=self.channels(outbound))["processed"][0]["outcome"])
        self.assertEqual(3, len(outbound.calls))

    def test_unknown_delivery_blocks_same_content_next_review(self):
        schedule_id = self.activate()
        due = datetime.fromisoformat(self.repository.one(
            "schedules", "schedule_id", schedule_id)["next_run_at"])

        class UnknownOutbound(RecordingOutbound):
            def send_text(self, recipient, message):
                super().send_text(recipient, message)
                raise TimeoutError("effect unknown after outbound attempt")

        outbound = UnknownOutbound()
        agent = ReviewedAgent(self)
        first = tick(self.repository, due, agent=agent, channels=self.channels(outbound))
        self.assertEqual("blocked", first["processed"][0]["outcome"])
        self.assertEqual(1, len(outbound.calls))
        self.assertEqual("pending", self.db.execute(
            "SELECT status FROM goal_notification_claims").fetchone()[0])
        next_due = datetime.fromisoformat(self.repository.one(
            "schedules", "schedule_id", schedule_id)["next_run_at"])
        second = tick(self.repository, next_due, agent=agent,
                      channels=self.channels(outbound))
        self.assertEqual("blocked", second["processed"][0]["outcome"])
        self.assertEqual("GOAL_NOTICE_EFFECT_UNCERTAIN", self.db.execute(
            "SELECT failure_code FROM workflow_runs WHERE run_id=?",
            (second["processed"][0]["run_id"],)).fetchone()[0])
        self.assertEqual(1, len(outbound.calls))
        self.assertIn("发送效果未确认", GoalReviewStore(self.db).latest_notification_reason(
            "user-a", self.short_id))

    def test_request_change_revokes_existing_authorization(self):
        schedule_id = self.activate()
        grant_id = self.repository.one("schedules", "schedule_id", schedule_id)["automation_grant_id"]
        self.reviews.create_schedule_request("user-a", self.short_id,
                                             "weekly", 4, "09:00", "Asia/Shanghai")
        self.assertEqual("revoked", self.repository.one("automation_grants", "grant_id", grant_id)["status"])
        self.assertFalse(self.repository.valid_goal_review(schedule_id, grant_id, self.goal.goal_id,
                                                           datetime.now(timezone.utc)))
        self.assertEqual(0, self.repository.one("schedules", "schedule_id", schedule_id)["enabled"])

    def test_default_cli_tick_rejects_active_goal_review(self):
        self.activate()
        with self.assertRaisesRegex(RuntimeError, "explicitly configured Harness"):
            tick(self.repository, datetime.now(timezone.utc))
        with self.assertRaisesRegex(RuntimeError, "explicitly configured Harness"):
            tick(self.repository, datetime.now(timezone.utc), agent=MockAgentGateway())
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM event_inbox").fetchone()[0])

    def test_harness_requires_separate_research_grant(self):
        schedule_id = self.activate()
        due = datetime.fromisoformat(self.repository.one(
            "schedules", "schedule_id", schedule_id)["next_run_at"])
        clock = [due]

        class PublicSources:
            def __init__(self):
                self.calls = []

            def get(self, url):
                self.calls.append(url)
                if "github.com/repos/huggingface/transformers/releases" in url:
                    return json.dumps([{"id": 101, "name": "Release", "tag_name": "v1",
                        "published_at": (clock[0] - timedelta(days=1)).isoformat(),
                        "html_url": "https://github.com/huggingface/transformers/releases/tag/v1",
                        "body": "Official release notes", "draft": False}]).encode()
                if url == "https://openai.com/news/rss.xml":
                    return b"<rss><channel/></rss>"
                raise AssertionError(url)

        class SearchPlanner:
            def propose(self, context):
                return (PlanCandidate("finish", response="有来源的进展") if context.tool_results
                        else PlanCandidate("tool", "ai_research", "ai_research.search"))

        transport = PublicSources()
        research = AIResearchCapability(
            self.repository, ResearchConnection("user-a", "research-grant", "Asia/Shanghai"),
            transport, clock=lambda: clock[0])
        gateway = HarnessGateway(Harness(SearchPlanner(), ai_research=research,
                                         store=HarnessStore(self.db)), clock=lambda: clock[0])
        outbound = RecordingOutbound()
        first = tick(self.repository, due, agent=gateway, channels=self.channels(outbound))
        self.assertEqual("blocked", first["processed"][0]["outcome"])
        self.assertEqual([], transport.calls)
        self.assertEqual(1, len(outbound.calls))
        self.assertIn("受阻", outbound.calls[-1][1])
        self.assertIn("来源授权缺失", self.reviews.latest_automated_review("user-a", self.short_id))

        scope = {"version": 1, "capabilities": ["ai-research-search", "ai-research-read"],
                 "source_catalog_version": "1", "sources": ["github-transformers", "blog-openai"]}
        self.db.execute("""INSERT INTO automation_grants
            (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
             status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
            VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""",
            ("research-grant", "daily-ai-research-briefing", "user-a", json.dumps(scope),
             json.dumps({"version": 1, "channels": ["mock"]}), "Asia/Shanghai",
             utc_text(due - timedelta(days=1)), utc_text(due + timedelta(days=3)),
             utc_text(due - timedelta(days=1)), utc_text(due - timedelta(days=1)),
             utc_text(due - timedelta(days=1))))
        next_due = datetime.fromisoformat(self.repository.one(
            "schedules", "schedule_id", schedule_id)["next_run_at"])
        clock[0] = next_due
        research = AIResearchCapability(
            self.repository, ResearchConnection("user-a", "research-grant", "Asia/Shanghai"),
            transport, clock=lambda: clock[0])
        gateway = HarnessGateway(Harness(SearchPlanner(), ai_research=research,
                                         store=HarnessStore(self.db)), clock=lambda: clock[0])
        second = tick(self.repository, next_due, agent=gateway, channels=self.channels(outbound))
        self.assertTrue(transport.calls)
        self.assertEqual("succeeded", second["processed"][0]["outcome"])
        self.assertEqual(2, len(outbound.calls))
        evidence = self.db.execute("SELECT evidence_id FROM goal_progress_evidence "
            "WHERE goal_id=? AND source_run_id=?", (self.goal.goal_id,
            second["processed"][0]["run_id"])).fetchone()
        self.assertIsNotNone(evidence)
        progress = GoalProgressStore(self.db)
        self.assertEqual("available", progress.recheck_source(
            "user-a", evidence["evidence_id"][:8], research))
        calls_before_revocation = len(transport.calls)
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='research-grant'")
        self.assertEqual("authorization_required", progress.recheck_source(
            "user-a", evidence["evidence_id"][:8], research))
        self.assertEqual(calls_before_revocation, len(transport.calls))
        third_due = datetime.fromisoformat(self.repository.one(
            "schedules", "schedule_id", schedule_id)["next_run_at"])
        clock[0] = third_due
        third = tick(self.repository, third_due, agent=gateway, channels=self.channels(outbound))
        self.assertEqual("blocked", third["processed"][0]["outcome"])
        self.assertEqual(3, len(outbound.calls))  # After recovery, revoked access is a new blocker transition.

        self.reviews.create_schedule_request("user-a", self.short_id,
                                             "weekly", 4, "09:00", "Asia/Shanghai")
        weekly_id = self.activate()
        self.db.execute("UPDATE automation_grants SET status='active',expires_at=? "
                        "WHERE grant_id='research-grant'",
                        (utc_text(third_due + timedelta(days=30)),))
        weekly_due = datetime.fromisoformat(self.repository.one(
            "schedules", "schedule_id", weekly_id)["next_run_at"])
        clock[0] = weekly_due
        weekly = tick(self.repository, weekly_due, agent=gateway, channels=self.channels(outbound))
        self.assertEqual("succeeded_silent", weekly["processed"][0]["outcome"])
        self.assertEqual(3, len(outbound.calls))  # Same observed source version, no new progress.
        self.assertIsNone(self.db.execute(
            "SELECT json_extract(payload_json, '$.logical_day') FROM harness_tasks "
            "ORDER BY updated_at DESC LIMIT 1").fetchone()[0])
        original_get = transport.get
        def partial_get(url):
            if url == "https://openai.com/news/rss.xml":
                raise OSError("source unavailable")
            return original_get(url)
        transport.get = partial_get
        next_week = datetime.fromisoformat(self.repository.one(
            "schedules", "schedule_id", weekly_id)["next_run_at"])
        clock[0] = next_week
        partial = tick(self.repository, next_week, agent=gateway, channels=self.channels(outbound))
        self.assertEqual("blocked", partial["processed"][0]["outcome"])
        self.assertEqual(4, len(outbound.calls))
        self.assertIn("受阻", outbound.calls[-1][1])
        pending = self.db.execute("SELECT evidence_type,valid FROM goal_progress_evidence "
                                  "ORDER BY recorded_at DESC LIMIT 1").fetchone()
        self.assertEqual(("pending_verification", 0), tuple(pending))
        self.assertEqual("needs_verification", self.goals.lifecycle("user-a", self.short_id,
                                                                    next_week))
        pending_id = self.db.execute("SELECT evidence_id FROM goal_progress_evidence "
                                     "ORDER BY recorded_at DESC LIMIT 1").fetchone()[0][:8]
        progress = GoalProgressStore(self.db, self.goals)
        self.assertFalse(progress.acknowledge_pending("other", pending_id, "已核对"))
        class Agent:
            harness = None
        gateway_command = GoalGateway(Agent(), self.goals)
        state, message = gateway_command._handle(
            "user-a", f"确认待核验证据 {pending_id}：已知晓来源不完整")
        self.assertEqual("completed", state)
        self.assertIn("不会升级", message)
        self.assertFalse(progress.acknowledge_pending("user-a", pending_id, "重复处理"))
        self.assertEqual("active", self.goals.lifecycle("user-a", self.short_id, next_week))

    def test_automatic_evidence_never_completes_milestone_and_completion_stops_schedule(self):
        progress = GoalProgressStore(self.db, self.goals)
        milestone = progress.add("user-a", self.short_id, "用户验收报告", "本人确认交付")
        self.goals.confirm("user-a", self.short_id)
        self.reviews.create_schedule_request("user-a", self.short_id,
                                             "daily", None, "09:00", "Asia/Shanghai")
        schedule_id = self.activate()
        due = datetime.fromisoformat(self.repository.one("schedules", "schedule_id", schedule_id)["next_run_at"])
        outbound = RecordingOutbound()
        self.assertEqual("succeeded", tick(self.repository, due, agent=ReviewedAgent(self),
                         channels=self.channels(outbound))["processed"][0]["outcome"])
        evidence = progress.evidence_for_goal("user-a", self.short_id)
        self.assertEqual(1, len(evidence))
        self.assertEqual("tool_verified", evidence[0]["evidence_type"])
        self.assertEqual("planned", progress.list_for_goal("user-a", self.short_id)[0].status)
        self.assertFalse(progress.request_completion("user-a", self.short_id)[0])
        progress.confirm_evidence("user-a", milestone.milestone_id[:8], "报告已由我验收")
        self.assertTrue(progress.request_completion("user-a", self.short_id)[0])
        self.assertTrue(progress.complete("user-a", self.short_id))
        self.assertEqual(0, self.repository.one("schedules", "schedule_id", schedule_id)["enabled"])
        self.assertFalse(self.repository.valid_goal_review(
            schedule_id, self.repository.one("schedules", "schedule_id", schedule_id)["automation_grant_id"],
            self.goal.goal_id, due + timedelta(days=1)))
        self.assertEqual([], Scheduler(self.repository).tick(due + timedelta(days=1)))
        self.assertEqual(1, len(outbound.calls))

    def test_completed_goal_task_triggers_one_review_and_pause_blocks_queued_event(self):
        self.activate()
        tasks = GoalTaskStore(self.db, self.goals)
        task = tasks.create("user-a", self.short_id, "整理材料", "用户核对材料")
        tasks.start("user-a", task.task_id[:8])
        tasks.add_user_evidence("user-a", task.task_id[:8], "材料已由我核对")
        self.assertIsNotNone(tasks.complete("user-a", task.task_id[:8])[0])
        events = self.db.execute(
            "SELECT * FROM event_inbox WHERE event_type='goal.task.completed'").fetchall()
        self.assertEqual(1, len(events))
        self.assertIsNone(tasks.complete("user-a", task.task_id[:8])[0])
        outbound = RecordingOutbound()
        result = tick(self.repository, datetime.now(timezone.utc), agent=ReviewedAgent(self),
                      channels=self.channels(outbound))
        self.assertEqual("succeeded", result["processed"][0]["outcome"])
        self.assertEqual(1, len(outbound.calls))
        self.assertEqual(1, self.db.execute(
            "SELECT count(*) FROM goal_progress_evidence WHERE source_run_id IS NOT NULL").fetchone()[0])

        other = tasks.create("user-a", self.short_id, "整理第二批", "用户核对")
        tasks.start("user-a", other.task_id[:8])
        tasks.add_user_evidence("user-a", other.task_id[:8], "第二批已由我核对")
        tasks.complete("user-a", other.task_id[:8])
        self.goals.pause("user-a", self.short_id)
        result = tick(self.repository, datetime.now(timezone.utc), agent=ReviewedAgent(self),
                      channels=self.channels(outbound))
        self.assertEqual("cancelled", result["processed"][0]["outcome"], result)
        self.assertEqual(1, len(outbound.calls))

    def test_missing_tool_evidence_blocks_notification(self):
        schedule_id = self.activate()
        due = datetime.fromisoformat(self.repository.one("schedules", "schedule_id", schedule_id)["next_run_at"])
        class UnsupportedAgent(ReviewedAgent):
            def invoke(self, request):
                outcome = super().invoke(request)
                return AgentOutcomeV1(
                    contract_version=VERSION, invocation_id=outcome.invocation_id,
                    workflow_run_id=outcome.workflow_run_id, status="completed", meaningful=True,
                    result_ref="model:summary", summary="无法核实", selected_skills=[],
                    tool_call_refs=[], observed_effects=[], provenance_refs=[],
                    proposed_notification=outcome.proposed_notification)
        outbound = RecordingOutbound()
        result = tick(self.repository, due, agent=UnsupportedAgent(),
                      channels=self.channels(outbound))
        self.assertEqual("blocked", result["processed"][0]["outcome"])
        self.assertEqual(1, len(outbound.calls))
        self.assertIn("EVIDENCE_INSUFFICIENT", outbound.calls[0][1])
        self.assertNotIn("无法核实", outbound.calls[0][1])
        self.assertEqual("EVIDENCE_INSUFFICIENT", self.db.execute(
            "SELECT failure_code FROM workflow_runs").fetchone()[0])

    def test_pause_between_agent_and_notification_blocks_delivery(self):
        schedule_id = self.activate()
        due = datetime.fromisoformat(self.repository.one("schedules", "schedule_id", schedule_id)["next_run_at"])
        class PausingAgent(ReviewedAgent):
            def invoke(inner_self, request):
                outcome = super(PausingAgent, inner_self).invoke(request)
                self.goals.pause("user-a", self.short_id)
                return outcome
        outbound = RecordingOutbound()
        result = tick(self.repository, due, agent=PausingAgent(),
                      channels=self.channels(outbound))
        self.assertEqual("cancelled", result["processed"][0]["outcome"])
        self.assertEqual([], outbound.calls)

    def test_expired_preview_cannot_grant(self):
        approval_id, _ = self.reviews.preview_authorization("user-a", self.short_id)
        self.db.execute("UPDATE goal_review_approvals SET expires_at=? WHERE substr(approval_id,1,8)=?",
                        (utc_text(datetime.now(timezone.utc) - timedelta(minutes=1)), approval_id))
        self.assertIsNone(self.reviews.confirm_authorization("user-a", approval_id))
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM automation_grants").fetchone()[0])

    def test_pause_and_grant_revocation_block_queued_event(self):
        for mutate in ("pause", "revoke"):
            with self.subTest(mutate=mutate):
                schedule_id = self.activate()
                schedule = self.repository.one("schedules", "schedule_id", schedule_id)
                due = datetime.fromisoformat(schedule["next_run_at"]) + timedelta(seconds=1)
                self.assertEqual(1, len(Scheduler(self.repository).tick(due)))
                if mutate == "pause":
                    self.goals.pause("user-a", self.short_id)
                else:
                    self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id=?",
                                    (schedule["automation_grant_id"],))
                agent, outbound = ReviewedAgent(self), RecordingOutbound()
                result = tick(self.repository, due, agent=agent, channels=self.channels(outbound))
                self.assertEqual("cancelled", result["processed"][0]["outcome"])
                self.assertEqual([], agent.calls)
                self.assertEqual([], outbound.calls)
                if mutate == "pause":
                    self.goals.resume("user-a", self.short_id)
                    self.reviews.create_schedule_request("user-a", self.short_id,
                        "daily", None, "09:00", "Asia/Shanghai")
                else:
                    self.reviews.create_schedule_request("user-a", self.short_id,
                        "daily", None, "09:00", "Asia/Shanghai")


if __name__ == "__main__":
    unittest.main()







