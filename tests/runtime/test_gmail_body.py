import base64
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from runtime.conversation.contracts import ConversationMessage, ConversationResponse
from runtime.conversation.adapter import LocalMockAdapter
from runtime.conversation.gateway import ConversationGateway
from runtime.conversation.store import ConversationStore
from runtime.credentials import MockCredentialBroker
from runtime.database.connection import connect, init_db
from runtime.gmail.body import GmailBodyAction
from runtime.gmail.attachment import GmailAttachmentAction
from runtime.gmail.integration import GmailCapability, GmailConnection, GmailGrantChecker
from runtime.harness import Harness, HarnessGateway, HarnessStore, PlanCandidate
from runtime.tool_adapters.google_gmail import (GET_BODY_STRUCTURE_FIELDS,
                                                GET_BODY_TEXT_FIELDS, GMAIL_BINDING,
                                                GMAIL_READ_SCOPE, GmailReply)


NOW = datetime(2026, 10, 10, 4, tzinfo=timezone.utc)
PRIVATE = "仅在当前回复出现的私人正文"


class Transport:
    def __init__(self):
        self.calls = []
        self.parts = {"mimeType": "text/plain", "filename": ""}
        self.subject = "合同"

    def list_messages(self, request, lease):
        self.calls.append(("list", request.params))
        return GmailReply(200, {"messages": [{"id": "m1"}]})

    def get_message(self, request, lease):
        self.calls.append(("get", request.params))
        if request.params["format"] == "METADATA":
            return GmailReply(200, {
                "id": "m1", "internalDate": str(int((NOW - timedelta(days=1)).timestamp() * 1000)),
                "labelIds": ["INBOX"], "payload": {"headers": [
                    {"name": "From", "value": "Alice <alice@example.com>"},
                    {"name": "Subject", "value": self.subject}]}})
        payload = dict(self.parts)
        if request.params["fields"] == GET_BODY_TEXT_FIELDS:
            payload["body"] = {"data": base64.urlsafe_b64encode(PRIVATE.encode()).decode()}
        return GmailReply(200, {"id": "m1", "payload": payload})


class Planner:
    def propose(self, context):
        return PlanCandidate("tool", "gmail", "gmail.body")


class MisroutedPlanner:
    def propose(self, context):
        return PlanCandidate("tool", "gmail", "gmail.read")


class NegatedDetailPlanner:
    def propose(self, context):
        return (PlanCandidate("finish") if context.tool_results else
                PlanCandidate("tool", "gmail", "gmail.body"))


class GmailBodyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / "state.db")
        init_db(self.db)
        broker = MockCredentialBroker(lambda *args: True, clock=lambda: NOW)
        credential = broker.bind_mock(
            provider="google", local_user_ref="user", account_ref="account",
            client_binding_ref="client", provider_binding_ref=GMAIL_BINDING,
            granted_scopes=(GMAIL_READ_SCOPE,), access_expires_at=NOW + timedelta(hours=1))
        connection = GmailConnection("user", "account", "inbox", "grant", "client",
                                     "Asia/Shanghai", credential.credential_ref)
        self.transport = Transport()
        self.read = GmailCapability(broker, self.transport, connection,
                                    GmailGrantChecker(connection, lambda *args: True),
                                    clock=lambda: NOW)
        self.harness = Harness(Planner(), gmail=self.read,
                               approval_actions=(GmailBodyAction(self.read),),
                               store=HarnessStore(self.db))

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def _propose(self):
        session = self.harness.create_session("user")
        task = self.harness.append_turn(session, "user", "读取昨天来自Alice主题为合同的邮件正文")
        reply = self.harness.continue_task(session, "user", task)
        self.assertEqual("waiting_input", reply.state, reply.text)
        return session, task

    def test_negated_detail_list_routes_to_metadata_only(self):
        self.harness = Harness(NegatedDetailPlanner(), gmail=self.read,
                               approval_actions=(GmailBodyAction(self.read),
                                                 GmailAttachmentAction(self.read)),
                               store=HarnessStore(self.db))
        session = self.harness.create_session("user")
        for request in ("请只列出目前的未读邮件发件人和主题，不读取正文或附件，不发送邮件。",
                        "查看未读邮件，不要读取正文或附件内容"):
            with self.subTest(request=request):
                self.transport.calls.clear()
                task = self.harness.append_turn(session, "user", request)
                reply = self.harness.continue_task(session, "user", task)
                self.assertEqual("completed", reply.state, reply.text)
                self.assertFalse(self.harness.approval_store.pending("user", session))
                self.assertTrue(any(name == "list" for name, _ in self.transport.calls))
                self.assertTrue(all(params.get("format") == "METADATA"
                                    for name, params in self.transport.calls if name == "get"))

    def test_mixed_positive_body_and_negated_attachment_keeps_approval(self):
        action = GmailBodyAction(self.read)
        attachment = GmailAttachmentAction(self.read)
        request = "不要读取附件内容，请读取昨天来自Alice的邮件正文"
        self.assertTrue(action.matches(request))
        self.assertFalse(attachment.matches(request))
        self.assertFalse(action.matches("请列未读邮件，不读取正文或附件"))
        other = "不要读正文，请读取昨天来自Alice的邮件附件内容"
        self.assertFalse(action.matches(other))
        self.assertTrue(attachment.matches(other))

    def test_confirmation_only_then_transient_body(self):
        session, task = self._propose()
        self.assertNotIn(GET_BODY_STRUCTURE_FIELDS, str(self.transport.calls))
        reply = self.harness.decide_approval(session, "user", "approved")
        self.assertTrue(reply.transient)
        self.assertIn(PRIVATE, reply.text)
        self.assertEqual("completed", reply.state)
        self.assertIn(GET_BODY_STRUCTURE_FIELDS, str(self.transport.calls))
        self.assertIn(GET_BODY_TEXT_FIELDS, str(self.transport.calls))
        self.assertNotIn(PRIVATE, str(self.db.execute(
            "SELECT payload_json FROM harness_tasks WHERE task_id=?", (task,)).fetchone()[0]))
        self.assertNotIn(PRIVATE, str(self.harness.turns(session, "user")))
        self.assertNotIn(PRIVATE, str(self.db.execute(
            "SELECT arguments_json FROM approval_requests").fetchone()[0]))

    def test_rejection_never_requests_body(self):
        session, _ = self._propose()
        self.harness.decide_approval(session, "user", "rejected")
        self.assertNotIn(GET_BODY_STRUCTURE_FIELDS, str(self.transport.calls))
        self.assertNotIn(GET_BODY_TEXT_FIELDS, str(self.transport.calls))

    def test_attachment_structure_fails_closed_without_body_data_request(self):
        session, _ = self._propose()
        self.transport.parts = {"mimeType": "multipart/mixed", "parts": [
            {"mimeType": "text/plain", "filename": ""},
            {"mimeType": "application/pdf", "filename": "合同.pdf"}]}
        reply = self.harness.decide_approval(session, "user", "approved")
        self.assertEqual("blocked", reply.state)
        self.assertNotIn(GET_BODY_TEXT_FIELDS, str(self.transport.calls))

    def test_attachment_id_without_filename_fails_closed(self):
        session, _ = self._propose()
        self.transport.parts = {"mimeType": "text/plain", "filename": "",
                                "body": {"attachmentId": "hidden"}}
        reply = self.harness.decide_approval(session, "user", "approved")
        self.assertEqual("blocked", reply.state)
        self.assertNotIn(GET_BODY_TEXT_FIELDS, str(self.transport.calls))

    def test_empty_attachment_id_still_fails_closed(self):
        session, _ = self._propose()
        self.transport.parts = {"mimeType": "text/plain", "filename": "",
                                "body": {"attachmentId": ""}}
        reply = self.harness.decide_approval(session, "user", "approved")
        self.assertEqual("blocked", reply.state)
        self.assertNotIn(GET_BODY_TEXT_FIELDS, str(self.transport.calls))

    def test_attachment_id_added_after_structure_is_not_delivered(self):
        session, _ = self._propose()
        original = self.transport.get_message

        def changed(request, lease):
            response = original(request, lease)
            if request.params.get("fields") == GET_BODY_TEXT_FIELDS:
                response.body["payload"]["body"]["attachmentId"] = "new-attachment"
            return response

        self.transport.get_message = changed
        reply = self.harness.decide_approval(session, "user", "approved")
        self.assertEqual("blocked", reply.state)
        self.assertNotIn(PRIVATE, reply.text)

    def test_message_changed_before_confirmation_does_not_read_body(self):
        session, _ = self._propose()
        original = self.transport.get_message

        def changed(request, lease):
            response = original(request, lease)
            if request.params["format"] == "METADATA":
                response.body["payload"]["headers"][1]["value"] = "其他主题"
            return response

        self.transport.get_message = changed
        reply = self.harness.decide_approval(session, "user", "approved")
        self.assertEqual("blocked", reply.state)
        self.assertNotIn(GET_BODY_STRUCTURE_FIELDS, str(self.transport.calls))

    def test_body_request_requires_unique_explicit_target(self):
        action = GmailBodyAction(self.read)
        with self.assertRaisesRegex(ValueError, "日期、发件人或主题"):
            action.propose("读第一封邮件正文")
        self.assertEqual([], self.transport.calls)

    def test_unique_subject_keyword_uses_full_subject_for_confirmation(self):
        self.transport.subject = "DNSHE 验证码（请勿转发）"
        action = GmailBodyAction(self.read)
        proposal = action.propose("读取昨天来自Alice主题为验证码的邮件正文")
        self.assertEqual(self.transport.subject, proposal.arguments["subject"])
        self.assertIn(self.transport.subject, proposal.summary)
        self.assertNotIn(GET_BODY_STRUCTURE_FIELDS, str(self.transport.calls))

        session = self.harness.create_session("user")
        task = self.harness.append_turn(
            session, "user", "读取昨天来自Alice主题为验证码的邮件正文")
        pending = self.harness.continue_task(session, "user", task)
        self.assertEqual("waiting_input", pending.state)
        self.assertIn(self.transport.subject, pending.text)
        self.assertNotIn(GET_BODY_STRUCTURE_FIELDS, str(self.transport.calls))
        delivered = self.harness.decide_approval(session, "user", "approved")
        self.assertEqual("completed", delivered.state)
        self.assertIn(PRIVATE, delivered.text)

    def test_ambiguous_subject_keyword_never_requests_body(self):
        original_list = self.transport.list_messages
        original_get = self.transport.get_message

        def two_messages(request, lease):
            response = original_list(request, lease)
            response.body["messages"].append({"id": "m2"})
            return response

        def second_subject(request, lease):
            response = original_get(request, lease)
            if request.message_id == "m2":
                response.body["id"] = "m2"
                response.body["payload"]["headers"][1]["value"] = "验证码提醒"
            else:
                response.body["payload"]["headers"][1]["value"] = "验证码"
            return response

        self.transport.list_messages = two_messages
        self.transport.get_message = second_subject
        with self.assertRaisesRegex(ValueError, "找到 2 封候选邮件"):
            GmailBodyAction(self.read).propose("读取昨天来自Alice主题为验证码的邮件正文")
        selected = GmailBodyAction(self.read).propose(
            "读取昨天来自Alice主题为验证码第2封的邮件正文")
        self.assertEqual("验证码提醒", selected.arguments["subject"])
        self.assertIn("验证码提醒", selected.summary)
        gateway = HarnessGateway(self.harness)
        session = gateway.create_session("user")
        choices = gateway.interactive(session, "user", "读取昨天来自Alice主题为验证码的邮件正文")
        self.assertEqual("waiting_input", choices.state)
        self.assertIn("1.", choices.text)
        self.assertIn("2.", choices.text)
        pending = gateway.interactive(
            session, "user", "第2封")
        self.assertEqual("waiting_input", pending.state)
        self.assertIn("验证码提醒", pending.text)
        self.assertNotIn(GET_BODY_STRUCTURE_FIELDS, str(self.transport.calls))

    def test_date_only_or_sender_only_can_identify_one_message(self):
        action = GmailBodyAction(self.read)
        for request in ("读取昨天的邮件正文", "读取来自Alice的邮件正文",
                        "读取主题为合同的邮件正文"):
            with self.subTest(request=request):
                proposal = action.propose(request)
                self.assertEqual("合同", proposal.arguments["subject"])
                self.assertIn("Alice", proposal.summary)
        self.assertNotIn(GET_BODY_STRUCTURE_FIELDS, str(self.transport.calls))

    def test_date_only_still_requires_confirmation_before_body(self):
        session = self.harness.create_session("user")
        task = self.harness.append_turn(session, "user", "读取昨天的邮件正文")
        pending = self.harness.continue_task(session, "user", task)
        self.assertEqual("waiting_input", pending.state)
        self.assertIn("Alice", pending.text)
        self.assertIn("合同", pending.text)
        self.assertNotIn(GET_BODY_STRUCTURE_FIELDS, str(self.transport.calls))
        delivered = self.harness.decide_approval(session, "user", "approved")
        self.assertEqual("completed", delivered.state)
        self.assertIn(PRIVATE, delivered.text)

    def test_html_only_body_is_text_without_scripts_or_links(self):
        self.transport.parts = {"mimeType": "text/html", "filename": ""}
        original = self.transport.get_message

        def html_body(request, lease):
            response = original(request, lease)
            if request.params.get("fields") == GET_BODY_TEXT_FIELDS:
                html = ("<html><head><title>hidden</title></head><body><p>可见正文</p>"
                        "<script>secret();</script><a href='https://example.com'>链接文字</a>"
                        "<img src='https://example.com/pixel'></body></html>")
                response.body["payload"]["body"]["data"] = base64.urlsafe_b64encode(
                    html.encode()).decode()
            return response

        self.transport.get_message = html_body
        session, _ = self._propose()
        reply = self.harness.decide_approval(session, "user", "approved")
        self.assertEqual("completed", reply.state)
        self.assertIn("可见正文", reply.text)
        self.assertIn("链接文字", reply.text)
        for forbidden in ("hidden", "secret", "https://"):
            self.assertNotIn(forbidden, reply.text)

    def test_number_without_candidate_context_does_not_read_mail(self):
        gateway = HarnessGateway(self.harness)
        session = gateway.create_session("user")
        reply = gateway.interactive(session, "user", "第2封")
        self.assertEqual("waiting_input", reply.state)
        self.assertIn("候选列表已不可用", reply.text)
        self.assertEqual([], self.transport.calls)

    def test_model_misroute_cannot_read_body_or_return_mail_list(self):
        self.harness.planner = MisroutedPlanner()
        session, _ = self._propose()
        self.assertNotIn(GET_BODY_STRUCTURE_FIELDS, str(self.transport.calls))

    def test_workflow_scope_does_not_expand_to_body_read(self):
        self.harness.planner = MisroutedPlanner()
        session = self.harness.create_session("user")
        task = self.harness.append_turn(
            session, "user", "读取昨天来自Alice主题为合同的邮件正文",
            allowed_tools=("gmail.read",))
        reply = self.harness.continue_task(session, "user", task)
        self.assertEqual("blocked", reply.state)
        self.assertEqual([], self.transport.calls)

    def test_unrelated_request_cannot_trigger_body_proposal(self):
        session = self.harness.create_session("user")
        task = self.harness.append_turn(session, "user", "昨天有哪些邮件")
        reply = self.harness.continue_task(session, "user", task)
        self.assertEqual("blocked", reply.state)
        self.assertEqual([], self.transport.calls)

    def test_subject_literal_body_word_remains_metadata_only(self):
        self.assertTrue(self.read.matches("主题包含正文的邮件"))
        self.assertFalse(GmailBodyAction(self.read).matches("主题包含正文的邮件"))

    def test_transient_conversation_response_is_not_cached(self):
        store = ConversationStore(self.db)
        message = ConversationMessage("msg", "wecom", "sender", "conversation", "确认",
                                      NOW.isoformat())
        store.claim(message, "user", self.harness.create_session)
        response = ConversationResponse("conversation", PRIVATE, "completed", None, None)
        store.complete(message, response, transient=True)
        row = self.db.execute("SELECT response_json FROM conversation_messages").fetchone()[0]
        self.assertNotIn(PRIVATE, row)
        self.assertNotIn(PRIVATE, json.dumps(dict(self.db.execute(
            "SELECT * FROM conversation_messages").fetchone()), ensure_ascii=False))

    def test_gateway_delivers_once_without_persisting_body(self):
        adapter = LocalMockAdapter({"sender": "user"})
        gateway = ConversationGateway(HarnessGateway(self.harness),
                                      ConversationStore(self.db), (adapter,))
        base = {"sender_ref": "sender", "conversation_ref": "conversation",
                "received_at": NOW.isoformat()}
        first = gateway.receive("local", dict(base, message_id="first",
                                              text="读取昨天来自Alice主题为合同的邮件正文"))
        self.assertEqual("waiting_input", first.status)
        second = gateway.receive("local", dict(base, message_id="second", text="确认"))
        self.assertIn(PRIVATE, second.text)
        self.assertNotIn(PRIVATE, str(self.db.execute(
            "SELECT response_json FROM conversation_messages WHERE message_id='second'"
        ).fetchone()[0]))
        replay = gateway.receive("local", dict(base, message_id="second", text="确认"))
        self.assertNotIn(PRIVATE, replay.text)
