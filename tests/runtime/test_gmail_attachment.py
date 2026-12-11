"""Offline, consent-bound single attachment reads."""

import base64
import io
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from runtime.credentials import MockCredentialBroker
from runtime.conversation.adapter import LocalMockAdapter
from runtime.conversation.gateway import ConversationGateway
from runtime.conversation.store import ConversationStore
from runtime.database.connection import connect, init_db
from runtime.gmail.attachment import GmailAttachmentAction
from runtime.gmail.integration import GmailCapability, GmailConnection, GmailGrantChecker
from runtime.harness import Harness, HarnessStore, PlanCandidate
from runtime.harness import HarnessGateway
from runtime.tool_adapters.google_gmail import (
    GET_ATTACHMENT_FIELDS, GET_ATTACHMENT_STRUCTURE_FIELDS, GMAIL_READ_SCOPE, GmailReply,
)
from tests.runtime.test_gmail_body import NOW, PRIVATE, Transport


class AttachmentTransport(Transport):
    def __init__(self):
        super().__init__()
        self.filename = "说明.txt"
        self.filenames = [self.filename]
        self.mime = "text/plain"
        self.content = PRIVATE.encode()
        self.attachment_id = "a1"
        self.with_attachment = True

    def get_message(self, request, lease):
        if request.params.get("fields") == GET_ATTACHMENT_FIELDS:
            self.calls.append(("get", request.params))
            return GmailReply(200, {
                "id": "m1", "internalDate": str(int((NOW - timedelta(days=1)).timestamp() * 1000)),
                "labelIds": ["INBOX"], "payload": {
                    "headers": [{"name": "From", "value": "Alice <alice@example.com>"},
                                {"name": "Subject", "value": "合同"}],
                    "parts": [{"filename": name} for name in self.filenames]}})
        if request.params.get("fields") == GET_ATTACHMENT_STRUCTURE_FIELDS:
            self.calls.append(("get", request.params))
            file_body = {"size": len(self.content)}
            parts = []
            for index, name in enumerate(self.filenames, 1):
                body = dict(file_body)
                if self.with_attachment:
                    body["attachmentId"] = f"a{index}"
                parts.append({"mimeType": self.mime, "filename": name, "body": body})
            return GmailReply(200, {"id": "m1", "payload": {
                "mimeType": "multipart/mixed", "parts": parts}})
        return super().get_message(request, lease)

    def get_attachment(self, message_id, attachment_id, lease):
        self.calls.append(("attachment", message_id, attachment_id))
        return GmailReply(200, {"size": len(self.content),
                                "data": base64.urlsafe_b64encode(self.content).decode()})


class Planner:
    def propose(self, context):
        return PlanCandidate("tool", "gmail", "gmail.read")


class GmailAttachmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / "state.db")
        init_db(self.db)
        broker = MockCredentialBroker(lambda *args: True, clock=lambda: NOW)
        credential = broker.bind_mock(
            provider="google", local_user_ref="user",
            account_ref="account", client_binding_ref="client",
            provider_binding_ref="google-gmail-messages-read/v1",
            granted_scopes=(GMAIL_READ_SCOPE,), access_expires_at=NOW + timedelta(hours=1))
        connection = GmailConnection("user", "account", "inbox", "grant", "client",
                                     "Asia/Shanghai", credential.credential_ref)
        self.transport = AttachmentTransport()
        self.read = GmailCapability(broker, self.transport, connection,
                                    GmailGrantChecker(connection, lambda *args: True),
                                    clock=lambda: NOW)
        self.harness = Harness(Planner(), gmail=self.read,
                               approval_actions=(GmailAttachmentAction(self.read),),
                               store=HarnessStore(self.db))

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def _pending(self, text="读取昨天来自Alice的邮件附件内容"):
        session = self.harness.create_session("user")
        task = self.harness.append_turn(session, "user", text)
        result = self.harness.continue_task(session, "user", task)
        return session, task, result

    def test_requires_confirmation_and_delivers_only_transient_content(self):
        session, task, pending = self._pending()
        self.assertEqual("waiting_input", pending.state, pending.text)
        self.assertIn("说明.txt", pending.text)
        self.assertFalse(any(call[0] == "attachment" for call in self.transport.calls))
        reply = self.harness.decide_approval(session, "user", "approved")
        self.assertTrue(reply.transient)
        self.assertIn(PRIVATE, reply.text)
        self.assertEqual(1, sum(call[0] == "attachment" for call in self.transport.calls))
        self.assertNotIn(PRIVATE, str(self.db.execute(
            "SELECT payload_json FROM harness_tasks WHERE task_id=?", (task,)).fetchone()[0]))
        self.assertNotIn(PRIVATE, str(self.harness.turns(session, "user")))

    def test_rejection_never_fetches_content(self):
        session, _, pending = self._pending()
        self.assertEqual("waiting_input", pending.state)
        self.harness.decide_approval(session, "user", "rejected")
        self.assertFalse(any(call[0] == "attachment" for call in self.transport.calls))

    def test_unsupported_or_missing_attachment_never_fetches_content(self):
        for mime, attached in (("image/png", True), ("text/plain", False)):
            with self.subTest(mime=mime, attached=attached):
                self.transport.mime = mime
                self.transport.with_attachment = attached
                session, _, pending = self._pending()
                self.assertEqual("waiting_input", pending.state)
                reply = self.harness.decide_approval(session, "user", "approved")
                self.assertEqual("blocked", reply.state)
                self.assertFalse(any(call[0] == "attachment" for call in self.transport.calls))

    def test_filename_selection_requires_unique_attachment(self):
        self.transport.filename = "说明.txt"
        action = GmailAttachmentAction(self.read)
        proposal = action.propose("读取昨天来自Alice的邮件附件“说明.txt”内容")
        self.assertEqual("说明.txt", proposal.arguments["filename"])
        self.assertFalse(any(call[0] == "attachment" for call in self.transport.calls))

    def test_pdf_and_docx_extract_text_only_after_confirmation(self):
        from docx import Document
        from reportlab.pdfgen import canvas

        pdf = io.BytesIO()
        page = canvas.Canvas(pdf)
        page.drawString(30, 700, "PDF visible text")
        page.save()
        document = Document()
        document.add_paragraph("DOCX visible text")
        docx = io.BytesIO()
        document.save(docx)
        examples = (("application/pdf", "合同.pdf", pdf.getvalue(), "PDF visible text"),
                    ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                     "合同.docx", docx.getvalue(), "DOCX visible text"))
        for mime, filename, content, expected in examples:
            with self.subTest(mime=mime):
                self.transport.mime = mime
                self.transport.filename = filename
                self.transport.filenames = [filename]
                self.transport.content = content
                session, _, pending = self._pending()
                self.assertEqual("waiting_input", pending.state, pending.text)
                reply = self.harness.decide_approval(session, "user", "approved")
                self.assertEqual("completed", reply.state, reply.text)
                self.assertIn(expected, reply.text)

    def test_oversized_attachment_fails_before_download(self):
        self.transport.content = b"x" * (512 * 1024 + 1)
        session, _, pending = self._pending()
        self.assertEqual("waiting_input", pending.state)
        reply = self.harness.decide_approval(session, "user", "approved")
        self.assertEqual("blocked", reply.state)
        self.assertFalse(any(call[0] == "attachment" for call in self.transport.calls))

    def test_conversation_duplicate_does_not_replay_attachment_text(self):
        gateway = ConversationGateway(
            HarnessGateway(self.harness), ConversationStore(self.db),
            (LocalMockAdapter({"sender": "user"}),))
        base = {"sender_ref": "sender", "conversation_ref": "conversation",
                "received_at": NOW.isoformat()}
        first = gateway.receive("local", dict(base, message_id="first",
                                              text="读取昨天来自Alice的邮件附件内容"))
        self.assertEqual("waiting_input", first.status)
        second = gateway.receive("local", dict(base, message_id="second", text="确认"))
        self.assertIn(PRIVATE, second.text)
        stored = self.db.execute(
            "SELECT response_json FROM conversation_messages WHERE message_id='second'").fetchone()[0]
        self.assertNotIn(PRIVATE, stored)
        duplicate = gateway.receive("local", dict(base, message_id="second", text="确认"))
        self.assertNotIn(PRIVATE, duplicate.text)

    def test_workflow_scope_cannot_promote_to_attachment_read(self):
        session = self.harness.create_session("user")
        task = self.harness.append_turn(session, "user", "读取昨天来自Alice的邮件附件内容",
                                        allowed_tools=("gmail.read",))
        reply = self.harness.continue_task(session, "user", task)
        self.assertEqual("blocked", reply.state)
        self.assertEqual([], self.transport.calls)

    def test_select_second_attachment_by_number_before_confirmation(self):
        self.transport.filenames = ["第一.txt", "第二.txt"]
        gateway = HarnessGateway(self.harness)
        session = gateway.create_session("user")
        choices = gateway.interactive(session, "user", "读取昨天来自Alice的邮件附件内容")
        self.assertEqual("waiting_input", choices.state)
        self.assertIn("1. 第一.txt", choices.text)
        self.assertIn("2. 第二.txt", choices.text)
        self.assertFalse(any(call[0] == "attachment" for call in self.transport.calls))
        pending = gateway.interactive(session, "user", "第2个附件")
        self.assertEqual("waiting_input", pending.state, pending.text)
        self.assertIn("第二.txt", pending.text)
        self.assertFalse(any(call[0] == "attachment" for call in self.transport.calls))
        reply = gateway.interactive(session, "user", "确认")
        self.assertTrue(reply.transient)
        self.assertIn("第二.txt", reply.text)
        self.assertIn(("attachment", "m1", "a2"), self.transport.calls)

    def test_multiple_messages_require_message_selection_first(self):
        original_list = self.transport.list_messages
        original_get = self.transport.get_message

        def two_messages(request, lease):
            response = original_list(request, lease)
            response.body["messages"].append({"id": "m2"})
            return response

        def second_message(request, lease):
            response = original_get(request, lease)
            if request.message_id == "m2":
                response.body["id"] = "m2"
                if "headers" in response.body.get("payload", {}):
                    response.body["payload"]["headers"][1]["value"] = "另一份合同"
            return response

        self.transport.list_messages = two_messages
        self.transport.get_message = second_message
        gateway = HarnessGateway(self.harness)
        session = gateway.create_session("user")
        choices = gateway.interactive(session, "user", "读取昨天来自Alice的邮件附件内容")
        self.assertEqual("waiting_input", choices.state)
        self.assertIn("2.", choices.text)
        pending = gateway.interactive(session, "user", "第2封")
        self.assertEqual("waiting_input", pending.state, pending.text)
        self.assertIn("另一份合同", pending.text)
        self.assertFalse(any(call[0] == "attachment" for call in self.transport.calls))
