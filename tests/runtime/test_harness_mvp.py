"""Harness decisions over real Capability -> Skill -> Tool Adapter paths."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from runtime.ai_research import AIResearchCapability, ResearchConnection
from runtime.credentials import MockCredentialBroker
from runtime.database.connection import connect, init_db
from runtime.database.repositories import Repository
from runtime.gmail import GmailCapability, GmailConnection, GmailGrantChecker
from runtime.harness import Harness, PlanCandidate
from runtime.tool_adapters.google_gmail import GMAIL_BINDING, GMAIL_READ_SCOPE, GmailReply


NOW = datetime(2026, 9, 24, 4, tzinfo=timezone.utc)
GITHUB = "https://api.github.com/repos/huggingface/transformers/releases?per_page=50&page=1"
BLOG = "https://openai.com/news/rss.xml"


class PublicTransport:
    def __init__(self):
        self.calls = []

    def get(self, url):
        self.calls.append(url)
        if url == GITHUB:
            return json.dumps([{ "id": 1, "name": "Library update", "tag_name": "v1",
                "published_at": "2026-09-24T01:00:00Z", "draft": False,
                "html_url": "https://github.com/huggingface/transformers/releases/tag/v1",
                "body": "Release notes"}]).encode()
        if url == BLOG:
            return b"<rss><channel/></rss>"
        raise AssertionError("unexpected URL")


class MailTransport:
    def __init__(self):
        self.calls = []

    def list_messages(self, request, lease):
        self.calls.append("list")
        return GmailReply(200, {"messages": [{"id": "m1"}]})

    def get_message(self, request, lease):
        self.calls.append("get")
        return GmailReply(200, {"id": "m1", "internalDate": str(int(NOW.timestamp() * 1000)),
                                "labelIds": ["INBOX"],
                                "payload": {"headers": [
                                    {"name": "From", "value": "Alice <alice@example.com>"},
                                    {"name": "Subject", "value": "PRIVATE_SUBJECT"}]}})


class SequencePlanner:
    def __init__(self, *candidates):
        self.candidates = list(candidates)
        self.contexts = []

    def propose(self, context):
        self.contexts.append(context)
        return self.candidates.pop(0)


class HarnessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / "state.sqlite3")
        init_db(self.db)
        repo = Repository(self.db)
        stamp = NOW.isoformat(timespec="seconds")
        self.db.execute("""INSERT INTO automation_grants
            (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
             status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
            VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""", (
            "grant", "daily-ai-research-briefing", "user",
            json.dumps({"version": 1, "capabilities": ["ai-research-search", "ai-research-read"],
                        "source_catalog_version": "1",
                        "sources": ["github-transformers", "blog-openai"]}),
            json.dumps({"version": 1, "channels": ["mock"]}), "Asia/Shanghai",
            (NOW - timedelta(days=1)).isoformat(timespec="seconds"),
            (NOW + timedelta(days=1)).isoformat(timespec="seconds"), stamp, stamp, stamp))
        self.public = PublicTransport()
        research = AIResearchCapability(repo, ResearchConnection("user", "grant", "Asia/Shanghai"),
                                        self.public, clock=lambda: NOW)
        broker = MockCredentialBroker(lambda *args: True, clock=lambda: NOW)
        credential = broker.bind_mock(
            provider="google", local_user_ref="user", account_ref="account",
            client_binding_ref="client", provider_binding_ref=GMAIL_BINDING,
            granted_scopes=(GMAIL_READ_SCOPE,), access_expires_at=NOW + timedelta(hours=1))
        connection = GmailConnection("user", "account", "inbox", "mail-grant", "client",
                                     "Asia/Shanghai", credential.credential_ref)
        self.mail = MailTransport()
        gmail = GmailCapability(broker, self.mail, connection,
                                GmailGrantChecker(connection, lambda *args: True),
                                clock=lambda: NOW)
        self.capabilities = {"gmail": gmail, "ai_research": research}

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def harness(self, planner, **kwargs):
        return Harness(planner, **self.capabilities, **kwargs)

    def test_research_loop_context_trace_and_adapter(self):
        planner = SequencePlanner(PlanCandidate("tool", "ai_research", "ai_research.search"),
                                  PlanCandidate("finish", response="unsupported invented claim"))
        harness = self.harness(planner)
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "今天AI领域有什么更新")
        reply = harness.continue_task(session, "user", task)
        self.assertEqual("completed", reply.state, (reply, harness.trace(session, "user", task)))
        self.assertIn("不足以可靠判断哪些值得学习", reply.text)
        self.assertNotIn("unsupported invented claim", reply.text)
        self.assertEqual([GITHUB, BLOG], self.public.calls)
        self.assertEqual(["task.created", "plan.proposed", "tool.started", "tool.completed",
                          "tool.completed", "plan.proposed", "task.finished"],
                         [event.event_type for event in harness.trace(session, "user", task)])
        self.assertEqual("ai_research.search", harness.trace(session, "user", task)[3].tool_id)
        self.assertEqual("ai_research.read", harness.trace(session, "user", task)[4].tool_id)
        self.assertTrue(harness.trace(session, "user", task)[3].call_id)
        self.assertEqual(1, len(planner.contexts[1].tool_results))
        self.assertEqual("success", planner.contexts[1].tool_results[0].result_status)
        self.assertEqual("今天AI领域有什么更新", planner.contexts[0].current_user_message)
        self.assertEqual("assistant", harness.turns(session, "user")[-1].role)
        self.assertNotIn("Library update", str(harness.trace(session, "user", task)))

    def test_research_only_finishes_after_validated_read(self):
        planner = SequencePlanner(PlanCandidate("tool", "ai_research", "ai_research.search"))
        harness = Harness(planner, ai_research=self.capabilities["ai_research"])
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "最近AI有什么更新？")
        with self.assertLogs("runtime.conversation.timing", level="INFO") as captured:
            reply = harness.continue_task(session, "user", task)
        self.assertEqual("completed", reply.state)
        self.assertEqual(1, len(planner.contexts))
        self.assertIn("不足以可靠判断哪些值得学习", reply.text)
        self.assertNotIn("https://github.com/huggingface/transformers/releases/tag/v1", reply.text)
        self.assertEqual("research_resolved",
                         harness.trace(session, "user", task)[-1].reason_code)
        self.assertIn("planner_round_1", {record.stage for record in captured.records})
        self.assertNotIn("planner_round_2", {record.stage for record in captured.records})

    def test_partial_research_only_keeps_warning_and_skips_finish_plan(self):
        original = self.public.get

        def one_source_fails(url):
            if url == BLOG:
                raise OSError("private transport detail")
            return original(url)

        self.public.get = one_source_fails
        planner = SequencePlanner(PlanCandidate("tool", "ai_research", "ai_research.search"))
        harness = Harness(planner, ai_research=self.capabilities["ai_research"])
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "最近AI有什么更新？")
        reply = harness.continue_task(session, "user", task)
        self.assertEqual("completed", reply.state)
        self.assertEqual(1, len(planner.contexts))
        self.assertIn("检索或正文获取不完整", reply.text)
        self.assertNotIn("https://github.com/huggingface/transformers/releases/tag/v1", reply.text)

    def test_research_needing_input_or_more_intent_keeps_planning(self):
        planner = SequencePlanner(PlanCandidate("needs_input", response="请说明时间。"),
                                  PlanCandidate("tool", "ai_research", "ai_research.search"),
                                  PlanCandidate("finish"))
        harness = Harness(planner, ai_research=self.capabilities["ai_research"])
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "帮我查 AI")
        self.assertEqual("waiting_input", harness.continue_task(session, "user", task).state)
        harness.append_turn(session, "user", "最近AI有什么更新？", task_id=task)
        self.assertEqual("completed", harness.continue_task(session, "user", task).state)
        self.assertEqual(3, len(planner.contexts))

        planner = SequencePlanner(PlanCandidate("tool", "ai_research", "ai_research.search"),
                                  PlanCandidate("finish"))
        harness = Harness(planner, ai_research=self.capabilities["ai_research"])
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "最近AI有什么更新？顺便查邮件")
        self.assertEqual("completed", harness.continue_task(session, "user", task).state)
        self.assertEqual(2, len(planner.contexts))

    def test_research_permission_failure_does_not_finish(self):
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='grant'")
        planner = SequencePlanner(PlanCandidate("tool", "ai_research", "ai_research.search"))
        harness = Harness(planner, ai_research=self.capabilities["ai_research"])
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "最近AI有什么更新？")
        reply = harness.continue_task(session, "user", task)
        self.assertEqual("blocked", reply.state)
        self.assertEqual(1, len(planner.contexts))
        self.assertEqual([], self.public.calls)

    def test_research_without_read_result_keeps_planner_decision(self):
        original = self.public.get

        def source_unavailable(url):
            if url == GITHUB:
                raise OSError("source unavailable")
            return original(url)

        self.public.get = source_unavailable
        planner = SequencePlanner(PlanCandidate("tool", "ai_research", "ai_research.search"),
                                  PlanCandidate("needs_input", response="请稍后再试。"))
        harness = Harness(planner, ai_research=self.capabilities["ai_research"])
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "最近AI有什么更新？")
        reply = harness.continue_task(session, "user", task)
        self.assertEqual("waiting_input", reply.state)
        self.assertEqual(2, len(planner.contexts))

    def test_gmail_result_not_in_trace_or_replaced_by_model(self):
        planner = SequencePlanner(PlanCandidate("tool", "gmail", "gmail.read"),
                                  PlanCandidate("finish", response="Nothing in inbox"))
        harness = self.harness(planner)
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "查看今天邮件")
        reply = harness.continue_task(session, "user", task)
        self.assertEqual(["list", "get"], self.mail.calls)
        self.assertIn("PRIVATE_SUBJECT", reply.text)
        self.assertNotIn("Nothing in inbox", reply.text)
        trace = str(harness.trace(session, "user", task))
        self.assertNotIn("PRIVATE_SUBJECT", trace)
        self.assertNotIn("alice@example.com", trace)
        self.assertNotIn(self.capabilities["gmail"].connection.credential_ref, trace)

    def test_unread_request_matches_gmail_capability(self):
        planner = SequencePlanner(PlanCandidate("tool", "gmail", "gmail.read"),
                                  PlanCandidate("finish"))
        harness = self.harness(planner)
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "有没有未读邮件")
        reply = harness.continue_task(session, "user", task)
        self.assertEqual("completed", reply.state)
        self.assertIn("未读", reply.text)
        self.assertEqual(["list", "get"], self.mail.calls)

    def test_yesterday_request_matches_gmail_capability(self):
        planner = SequencePlanner(PlanCandidate("tool", "gmail", "gmail.read"),
                                  PlanCandidate("finish"))
        harness = self.harness(planner)
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "昨天收到了哪些邮件")
        reply = harness.continue_task(session, "user", task)
        self.assertEqual("completed", reply.state)
        self.assertIn("2026-09-23", reply.text)
        self.assertEqual(["list", "get"], self.mail.calls)

    def test_yesterday_files_request_matches_gmail_capability(self):
        planner = SequencePlanner(PlanCandidate("tool", "gmail", "gmail.read"),
                                  PlanCandidate("finish"))
        harness = self.harness(planner)
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "昨天收到了哪些文件")
        reply = harness.continue_task(session, "user", task)
        self.assertEqual("completed", reply.state)
        self.assertIn("未找到附件文件名", reply.text)
        self.assertEqual(["list", "get"], self.mail.calls)

    def test_subject_keyword_request_matches_gmail_capability(self):
        planner = SequencePlanner(PlanCandidate("tool", "gmail", "gmail.read"),
                                  PlanCandidate("finish"))
        harness = self.harness(planner)
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "今天主题包含PRIVATE的邮件")
        reply = harness.continue_task(session, "user", task)
        self.assertEqual("completed", reply.state)
        self.assertIn("PRIVATE_SUBJECT", reply.text)
        self.assertEqual(["list", "get"], self.mail.calls)

    def test_dotted_date_request_matches_gmail_capability(self):
        planner = SequencePlanner(PlanCandidate("tool", "gmail", "gmail.read"),
                                  PlanCandidate("finish"))
        harness = self.harness(planner)
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "查看9.24的邮件")
        reply = harness.continue_task(session, "user", task)
        self.assertEqual("completed", reply.state)
        self.assertIn("2026-09-24", reply.text)
        self.assertEqual(["list", "get"], self.mail.calls)

    def test_recent_three_days_request_matches_gmail_capability(self):
        planner = SequencePlanner(PlanCandidate("tool", "gmail", "gmail.read"),
                                  PlanCandidate("finish"))
        harness = self.harness(planner)
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "最近三天以来的邮件")
        reply = harness.continue_task(session, "user", task)
        self.assertEqual("completed", reply.state)
        self.assertIn("最近 3 天", reply.text)
        self.assertEqual(["list", "get"], self.mail.calls)

    def test_unknown_or_mismatched_tool_never_executes(self):
        for candidate in (PlanCandidate("tool", "gmail", "gmail.delete"),
                          PlanCandidate("tool", "gmail", "ai_research.search"),
                          PlanCandidate("tool", "gmail", ["gmail.read"])):
            with self.subTest(candidate=candidate):
                harness = self.harness(SequencePlanner(candidate))
                session = harness.create_session("user")
                task = harness.append_turn(session, "user", "查看今天邮件")
                self.assertEqual("blocked", harness.continue_task(session, "user", task).state)
                self.assertFalse(self.mail.calls)
                self.assertFalse(self.public.calls)

    def test_waiting_input_continues_same_task(self):
        planner = SequencePlanner(PlanCandidate("needs_input", response="请说明查询时间。"),
                                  PlanCandidate("tool", "ai_research", "ai_research.search"),
                                  PlanCandidate("finish"))
        harness = self.harness(planner)
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "帮我查 AI")
        self.assertEqual("waiting_input", harness.continue_task(session, "user", task).state)
        harness.append_turn(session, "user", "今天AI领域有什么更新", task_id=task)
        resumed = harness.continue_task(session, "user", task)
        self.assertEqual("completed", resumed.state, (resumed, harness.trace(session, "user", task)))
        self.assertEqual(1, sum(event.event_type == "task.created" for event in
                                harness.trace(session, "user", task)))
        self.assertEqual("今天AI领域有什么更新", planner.contexts[1].current_user_message)

    def test_owner_and_decision_budget(self):
        harness = self.harness(SequencePlanner(PlanCandidate("tool", "gmail", "gmail.read")),
                               max_decisions=1, max_tools=1)
        with self.assertRaises(ValueError):
            harness.create_session("other-user")
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "查看今天邮件")
        reply = harness.continue_task(session, "user", task)
        self.assertEqual("completed", reply.state)
        self.assertIn("PRIVATE_SUBJECT", reply.text)
        self.assertEqual("decision_limit", harness.trace(session, "user", task)[-1].reason_code)
        with self.assertRaises(ValueError):
            harness.continue_task(session, "user", task)
        with self.assertRaises(ValueError):
            harness.trace(session, "other-user", task)

    def test_finish_without_tool_is_not_unsourced_answer(self):
        harness = self.harness(SequencePlanner(PlanCandidate("finish", response="invented")))
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "今天AI领域有什么更新")
        reply = harness.continue_task(session, "user", task)
        self.assertEqual("blocked", reply.state)
        self.assertNotIn("invented", reply.text)
        self.assertEqual([], self.public.calls)

    def test_partial_read_only_result_keeps_incomplete_warning(self):
        original = self.public.get

        def one_source_fails(url):
            if url == BLOG:
                raise OSError("private transport detail")
            return original(url)

        self.public.get = one_source_fails
        harness = self.harness(SequencePlanner(
            PlanCandidate("tool", "ai_research", "ai_research.search"),
            PlanCandidate("finish", response="No updates")))
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "今天AI领域有什么更新")
        reply = harness.continue_task(session, "user", task)
        self.assertEqual("completed", reply.state)
        self.assertIn("检索或正文获取不完整", reply.text)
        self.assertNotIn("No updates", reply.text)
        self.assertNotIn("private transport detail", str(harness.trace(session, "user", task)))

    def test_calendar_uses_existing_adapter_path(self):
        from tests.runtime.test_calendar_capability import CalendarCapabilityTests, event

        fixture = CalendarCapabilityTests("test_user_asks_schedule_with_events")
        fixture.setUp()
        try:
            harness = Harness(SequencePlanner(PlanCandidate("tool", "calendar", "calendar.read"),
                                              PlanCandidate("finish")),
                              calendar=fixture.capability)
            session = harness.create_session("user-1")
            task = harness.append_turn(session, "user-1", "今天有什么安排")
            with patch("runtime.credentials.calendar_transport._read_google", return_value=(
                    200, {"accessRole": "owner", "items": [event()]})) as fetch:
                reply = harness.continue_task(session, "user-1", task)
            self.assertEqual("completed", reply.state)
            self.assertIn("项目会议", reply.text)
            self.assertTrue(harness.trace(session, "user-1", task)[3].call_id)
            fetch.assert_called_once()
        finally:
            fixture.tearDown()


if __name__ == "__main__":
    unittest.main()
