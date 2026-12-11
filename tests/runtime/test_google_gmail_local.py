"""Offline checks for Gmail OAuth and bounded mail-list/filename reads."""

import json
import base64
import os
import tempfile
import unittest
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from runtime.conversation.wecom_dev import _gmail_capability, create_app
from runtime.conversation.wecom import WeComConfig
from runtime.credentials.contracts import CredentialMetadataV1, CredentialRejected
from runtime.credentials.gmail_transport import _read_google
from runtime.credentials.google_oauth import (
    CALENDAR_SCOPE, GMAIL_BINDING as OAUTH_GMAIL_BINDING,
    GMAIL_SCOPE, OIDC_SCOPE, GoogleOAuthBroker, GoogleOAuthConfig, GoogleOAuthFlow,
    TokenResponse,
)
from runtime.credentials.repository import CredentialMetadataRepository
from runtime.database.connection import connect, init_db
from runtime.gmail.google_connect import client_binding_ref
from runtime.gmail.body import GmailBodyAction
from runtime.gmail.attachment import GmailAttachmentAction
from runtime.harness import Harness, MockPlanner
from runtime.harness.service import (
    CapabilityInfo, ConversationTurn, HarnessContext, ToolObservation,
)
from runtime.memory import MemoryContextBuilder, MemoryStore
from runtime.tool_adapters.google_gmail import (GET_ATTACHMENT_FIELDS,
                                                GET_ATTACHMENT_STRUCTURE_FIELDS,
                                                GMAIL_BINDING, GMAIL_READ_SCOPE,
                                                GmailTransportError)


class Store:
    stored_ref = None

    def has(self, ref, revision):
        return revision == 2 and ref in {"gmail-credential", self.stored_ref}

    def access_token(self, ref, revision):
        if not self.has(ref, revision):
            raise ValueError("unknown credential")
        return "fake-access"

    def refresh_token(self, ref, revision):
        if not self.has(ref, revision):
            raise ValueError("unknown credential")
        return "fake-refresh"

    def put(self, ref, revision, access, refresh):
        self.stored_ref = ref

    def remove(self, ref):
        self.stored_ref = None


class LocalGmailTests(unittest.TestCase):
    def test_transport_failures_have_fixed_codes_without_response_text(self):
        with patch("runtime.credentials.gmail_transport.urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = urllib.error.URLError("private network")
            with self.assertRaises(GmailTransportError) as caught:
                _read_google("https://gmail.googleapis.com/gmail/v1/users/me/messages", "fake")
            self.assertEqual("transport_network", caught.exception.code)
            self.assertNotIn("private network", str(caught.exception))

            opener.return_value.open.side_effect = None
            response = opener.return_value.open.return_value.__enter__.return_value
            response.status = 200
            for status, raw, headers, code in (
                    (200, b"private body", {"Content-Type": "text/html"},
                     "transport_invalid_success_html"),
                    (503, b"private body", {"Content-Type": "text/html"},
                     "transport_invalid_error_html"),
                    (200, b"not json", {"Content-Type": "application/json"},
                     "transport_invalid_success_json"),
                    (200, b"[]", {"Content-Type": "application/json"},
                     "transport_invalid_success_json"),
                    (200, b"compressed", {"Content-Type": "application/json",
                                     "Content-Encoding": "gzip"}, "transport_encoded_success"),
                    (200, b"x" * (1024 * 1024 + 1), {}, "transport_response_too_large")):
                with self.subTest(code=code):
                    response.status = status
                    response.read.return_value = raw
                    response.headers = headers
                    with self.assertRaises(GmailTransportError) as caught:
                        _read_google("https://gmail.googleapis.com/gmail/v1/users/me/messages", "fake")
                    self.assertEqual(code, caught.exception.code)
                    self.assertNotIn("private body", str(caught.exception))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / "state.db")
        init_db(self.db)
        self.now = datetime.now(timezone.utc)
        repo = CredentialMetadataRepository(self.db)
        repo.create(CredentialMetadataV1(
            "gmail-credential", "google", "user", "google-sub",
            client_binding_ref("desktop-id"), GMAIL_BINDING,
            (GMAIL_READ_SCOPE, OIDC_SCOPE), "active",
            self.now + timedelta(hours=1), None, 2, self.now, self.now))
        repo.create(CredentialMetadataV1(
            "calendar-credential", "google", "user", "google-sub",
            "google-desktop:calendar-only", "google-calendar-events-list/v3",
            (CALENDAR_SCOPE, OIDC_SCOPE), "active",
            self.now + timedelta(hours=1), None, 2, self.now, self.now))
        stamp = self.now.isoformat(timespec="seconds")
        self.db.execute(
            """INSERT INTO automation_grants
               (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
                status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
               VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""",
            ("gmail-grant", "interactive-gmail-read", "user",
             json.dumps({"version": 1, "capabilities": ["gmail-read"],
                         "accounts": ["google-sub"], "mailboxes": ["inbox"]}),
             json.dumps({"version": 1, "channels": []}), "Asia/Shanghai",
             (self.now - timedelta(minutes=1)).isoformat(timespec="seconds"),
             (self.now + timedelta(hours=1)).isoformat(timespec="seconds"),
             stamp, stamp, stamp))

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def capability(self):
        with patch("runtime.conversation.wecom_dev.WindowsDPAPISecretStore",
                   return_value=Store()):
            return _gmail_capability(self.db, "user", "gmail-grant", "desktop-id")

    def test_oauth_scope_and_binding_are_separate_from_calendar(self):
        self.assertEqual(GMAIL_SCOPE, GMAIL_READ_SCOPE)
        self.assertEqual(OAUTH_GMAIL_BINDING, GMAIL_BINDING)
        self.assertNotEqual(client_binding_ref("desktop-id"),
                            "google-desktop:calendar-only")
        config = GoogleOAuthConfig(
            "desktop-id", client_binding_ref("desktop-id"),
            allowed_scopes=(GMAIL_SCOPE, OIDC_SCOPE), provider_binding_ref=GMAIL_BINDING)
        self.assertEqual((GMAIL_SCOPE, OIDC_SCOPE), config.allowed_scopes)
        with self.assertRaisesRegex(ValueError, "invalid desktop OAuth"):
            GoogleOAuthConfig("desktop-id", "binding", allowed_scopes=(GMAIL_SCOPE, OIDC_SCOPE))
        with self.assertRaisesRegex(ValueError, "invalid desktop OAuth"):
            GoogleOAuthConfig("desktop-id", "binding", allowed_scopes=(GMAIL_SCOPE, CALENDAR_SCOPE),
                              provider_binding_ref=GMAIL_BINDING)

    def test_oauth_completion_creates_gmail_only_metadata(self):
        class Exchange:
            def exchange(self, code, verifier, redirect_uri, client_id):
                return TokenResponse("fake-access", "fake-refresh", "fake-id",
                                     (GMAIL_SCOPE, OIDC_SCOPE), 3600)

        class Identity:
            def verify(self, id_token, client_id, nonce):
                return "google-sub"

        binding = client_binding_ref("desktop-id")
        broker = GoogleOAuthBroker(CredentialMetadataRepository(self.db), Store(),
                                   lambda *args: False, Exchange(), Identity(), binding)
        flow = GoogleOAuthFlow(broker, GoogleOAuthConfig(
            "desktop-id", binding, allowed_scopes=(GMAIL_SCOPE, OIDC_SCOPE),
            provider_binding_ref=GMAIL_BINDING))
        try:
            _, url = flow.start("user", retain_refresh=True)
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            metadata = flow.handle_callback(
                {"state": query["state"][0], "code": "fake-code"}, "user")
            self.assertEqual(GMAIL_BINDING, metadata.provider_binding_ref)
            self.assertEqual({GMAIL_SCOPE, OIDC_SCOPE}, set(metadata.granted_scopes))
            self.assertNotIn(CALENDAR_SCOPE, metadata.granted_scopes)
        finally:
            flow.close()

    def test_metadata_get_and_result_drop_body_and_other_headers(self):
        capability = self.capability()
        urls = []

        def fake_read(url, token):
            urls.append(url)
            self.assertEqual("fake-access", token)
            if "/messages?" in url:
                return 200, {"messages": [{"id": "m1", "threadId": "private"}],
                             "resultSizeEstimate": 1, "snippet": "secret body"}
            return 200, {"id": "m1", "internalDate": str(int(self.now.timestamp() * 1000)),
                         "labelIds": ["INBOX", "IMPORTANT"], "snippet": "secret body",
                         "payload": {"headers": [
                             {"name": "From", "value": "Alice <a@example.com>"},
                             {"name": "Subject", "value": "Private title"},
                             {"name": "Bcc", "value": "hidden@example.com"}],
                             "body": {"data": "secret attachment"}}}

        with patch("runtime.credentials.gmail_transport._read_google", fake_read):
            reply = capability.ask("最近有什么重要邮件？")
        self.assertEqual("messages", reply.status)
        self.assertEqual(2, len(urls))
        self.assertTrue(all(url.startswith("https://gmail.googleapis.com/gmail/v1/users/me/messages")
                            for url in urls))
        self.assertIn("format=METADATA", urls[1])
        self.assertIn("resultSizeEstimate", urllib.parse.unquote(urls[0]))
        serialized = json.dumps(reply.answer.outcome.result.to_dict())
        self.assertNotIn("resultSizeEstimate", serialized)
        for forbidden in ("secret body", "secret attachment", "hidden@example.com",
                          "a@example.com", "m1"):
            self.assertNotIn(forbidden, serialized)
        self.assertIn("Private title", reply.text)

    def test_unread_metadata_query_passes_broker_transport_allowlist(self):
        capability = self.capability()
        urls = []

        def fake_read(url, token):
            urls.append(url)
            if "/messages?" in url:
                self.assertIn("is%3Aunread", url)
                return 200, {"messages": [{"id": "m1"}]}
            return 200, {"id": "m1", "internalDate": str(int(self.now.timestamp() * 1000)),
                         "labelIds": ["INBOX", "UNREAD"],
                         "payload": {"headers": [
                             {"name": "From", "value": "Alice <a@example.com>"},
                             {"name": "Subject", "value": "Unread title"}]}}

        with patch("runtime.credentials.gmail_transport._read_google", fake_read):
            reply = capability.ask("有没有未读邮件")
        self.assertEqual("messages", reply.status)
        self.assertTrue(reply.answer.messages[0]["unread"])
        self.assertEqual(2, len(urls))

    def test_attachment_query_requests_only_filenames_and_drops_body(self):
        capability = self.capability()
        urls = []

        def fake_read(url, token):
            urls.append(url)
            if "/messages?" in url:
                return 200, {"messages": [{"id": "m1"}]}
            return 200, {"id": "m1", "internalDate": str(int(
                (self.now - timedelta(days=1)).timestamp() * 1000)),
                "labelIds": ["INBOX"], "snippet": "private snippet",
                "payload": {"headers": [
                    {"name": "From", "value": "Alice <a@example.com>"},
                    {"name": "Subject", "value": "Files"},
                    {"name": "Bcc", "value": "private bcc"}],
                    "parts": [{"filename": "报价单.pdf", "body": {"data": "private data"}},
                              {"parts": [{"filename": "明细.xlsx"}]}],
                    "body": {"data": "private body"}}}

        with patch("runtime.credentials.gmail_transport._read_google", fake_read):
            reply = capability.ask("昨天收到了哪些文件")
        self.assertEqual("messages", reply.status)
        self.assertIn("报价单.pdf", reply.text)
        self.assertIn("明细.xlsx", reply.text)
        self.assertIn("format=FULL", urls[1])
        self.assertNotIn("body", urllib.parse.unquote(urls[1]))
        serialized = json.dumps(reply.answer.outcome.result.to_dict())
        for forbidden in ("private data", "private body", "private snippet", "private bcc"):
            self.assertNotIn(forbidden, serialized)

    def test_confirmed_body_transport_checks_structure_before_data(self):
        capability = self.capability()
        calls = []

        def fake_read(url, token):
            params = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            calls.append(params)
            if "/messages?" in url:
                return 200, {"messages": [{"id": "m1"}]}
            if params["format"] == ["METADATA"]:
                return 200, {"id": "m1", "internalDate": str(int(
                    (self.now - timedelta(days=1)).timestamp() * 1000)),
                    "labelIds": ["INBOX"], "payload": {"headers": [
                        {"name": "From", "value": "Alice <a@example.com>"},
                        {"name": "Subject", "value": "Body"}]}}
            payload = {"mimeType": "text/plain", "filename": "",
                       "body": {"data": base64.urlsafe_b64encode(b"private body").decode()}}
            return 200, {"id": "m1", "payload": payload}

        with patch("runtime.credentials.gmail_transport._read_google", fake_read):
            action = GmailBodyAction(capability)
            proposal = action.propose("读取昨天来自Alice主题为Body的邮件正文")
            outcome = action.executor.invoke(action.build_invocation(proposal, "approval"),
                                             capability="gmail-body", tool_version="1.0")
        self.assertEqual("success", outcome.result.status)
        self.assertIn("private body", outcome.result.data["text"])
        full = [call for call in calls if call.get("format") == ["FULL"]]
        self.assertEqual(2, len(full))
        self.assertIn("body(attachmentId)", full[0]["fields"][0])
        self.assertNotIn("body(data)", full[0]["fields"][0])
        self.assertIn("body(attachmentId,data)", full[1]["fields"][0])

    def test_confirmed_attachment_transport_only_fetches_selected_file(self):
        capability = self.capability()
        urls = []

        def fake_read(url, token):
            urls.append(url)
            params = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            if "/attachments/" in url:
                return 200, {"size": 7, "data": base64.urlsafe_b64encode(b"private").decode()}
            if "/messages?" in url:
                return 200, {"messages": [{"id": "m1"}]}
            metadata = {"id": "m1", "internalDate": str(int(
                (self.now - timedelta(days=1)).timestamp() * 1000)),
                "labelIds": ["INBOX"], "payload": {"headers": [
                    {"name": "From", "value": "Alice <a@example.com>"},
                    {"name": "Subject", "value": "Body"}]}}
            if params["format"] == ["METADATA"]:
                return 200, metadata
            if params["fields"] == [GET_ATTACHMENT_FIELDS]:
                metadata["payload"]["parts"] = [{"filename": "note.txt"}]
                return 200, metadata
            self.assertEqual([GET_ATTACHMENT_STRUCTURE_FIELDS], params["fields"])
            return 200, {"id": "m1", "payload": {"mimeType": "multipart/mixed",
                       "parts": [{"mimeType": "text/plain", "filename": "note.txt",
                                  "body": {"attachmentId": "a1", "size": 7}}]}}

        with patch("runtime.credentials.gmail_transport._read_google", fake_read):
            action = GmailAttachmentAction(capability)
            proposal = action.propose("读取昨天来自Alice的邮件附件内容")
            self.assertFalse(any("/attachments/" in url for url in urls))
            outcome = action.executor.invoke(action.build_invocation(proposal, "approval"),
                                             capability="gmail-attachment", tool_version="1.0")
        self.assertEqual("success", outcome.result.status)
        self.assertIn("private", outcome.result.data["text"])
        selected = [url for url in urls if "/attachments/" in url]
        self.assertEqual(1, len(selected))
        self.assertIn("/messages/m1/attachments/a1?fields=size,data", selected[0])

    def test_grant_and_client_mismatch_fail_closed(self):
        self.assertEqual("google-sub", self.capability().connection.account_ref)
        with patch("runtime.conversation.wecom_dev.WindowsDPAPISecretStore",
                   return_value=Store()):
            with self.assertRaisesRegex(ValueError, "one active Gmail credential"):
                _gmail_capability(self.db, "user", "gmail-grant", "other-client")
            self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='gmail-grant'")
            with self.assertRaisesRegex(ValueError, "active Gmail Grant"):
                _gmail_capability(self.db, "user", "gmail-grant", "desktop-id")

    def test_reconnection_uses_latest_same_account_without_mutating_old_metadata(self):
        repository = CredentialMetadataRepository(self.db)
        old = repository.read("gmail-credential")
        repository.create(CredentialMetadataV1(
            "gmail-new", "google", "user", "google-sub",
            client_binding_ref("desktop-id"), GMAIL_BINDING,
            (GMAIL_READ_SCOPE, OIDC_SCOPE), "active",
            self.now + timedelta(hours=1), None, 2,
            self.now + timedelta(seconds=1), self.now + timedelta(seconds=1)))
        store = Store()
        store.stored_ref = "gmail-new"
        with patch("runtime.conversation.wecom_dev.WindowsDPAPISecretStore", return_value=store):
            capability = _gmail_capability(self.db, "user", "gmail-grant", "desktop-id")
        self.assertEqual("gmail-new", capability.connection.credential_ref)
        self.assertEqual(old, repository.read("gmail-credential"))

    def test_private_planner_context_omits_gmail_turns_and_titles(self):
        context = HarnessContext(
            "最近有什么重要邮件？",
            (ConversationTurn("ordinary", "assistant", "普通对话回复", "ordinary-task"),
             ConversationTurn("gmail", "assistant", "Private title", "gmail-task", True)),
            (CapabilityInfo("gmail", "gmail.read", "gmail-read"),),
            (ToolObservation("gmail.read", "messages", "Private title", "call", "success"),),
            "running")
        data = MemoryContextBuilder(MemoryStore(self.db), "user",
                                    private_gmail=True).build(context)
        self.assertEqual([{"role": "assistant", "text": "普通对话回复"}],
                         data["session_context"])
        self.assertNotIn("Private title", json.dumps(data))
        self.assertEqual("gmail.read", data["previous_tool_summaries"][0]["tool_id"])

    def test_harness_marks_only_gmail_task_turns_private(self):
        harness = Harness(MockPlanner(), gmail=self.capability())
        session_id = harness.create_session("user")
        ordinary_task = harness.append_turn(session_id, "user", "你好")
        harness._finish(harness._session(session_id, "user"), ordinary_task,
                        "completed", "普通对话回复")
        gmail_task = harness.append_turn(session_id, "user", "查看邮件")
        harness._tasks[gmail_task].used_tools.add("gmail.read")
        harness._finish(harness._session(session_id, "user"), gmail_task,
                        "completed", "Private title")
        current_task = harness.append_turn(session_id, "user", "你刚才怎么回答的？")
        context = harness._context(harness._session(session_id, "user"), current_task)
        data = MemoryContextBuilder(MemoryStore(self.db), "user",
                                    private_gmail=True).build(context)
        self.assertIn("普通对话回复", json.dumps(data, ensure_ascii=False))
        self.assertNotIn("Private title", json.dumps(data, ensure_ascii=False))

    def test_wecom_gateway_registers_only_approved_gmail(self):
        class Model:
            def complete_plan(self, context):
                raise AssertionError("planning not expected during wiring test")

        config = WeComConfig("corp", 42, os.urandom(16).hex(),
                             "a" * 43, "secret", {"member": "user"})
        path = self.db.execute("PRAGMA database_list").fetchone()["file"]
        with patch("runtime.conversation.wecom_dev.WindowsDPAPISecretStore",
                   return_value=Store()), \
             patch("runtime.conversation.wecom_dev.WeComConfig.from_environment",
                   return_value=config), \
             patch("runtime.conversation.wecom_dev.model_client", return_value=Model()), \
             patch.dict(os.environ, {"GOOGLE_OAUTH_CLIENT_ID": "desktop-id"}):
            _, service = create_app(Path(path), None, None, "gmail-grant")
            gateway = service.gateway_factory()
        try:
            self.assertEqual(["gmail.read", "gmail.body", "gmail.attachment"],
                             list(gateway.agent.harness._bindings))
            from runtime.memory import MemoryContextBuilder
            self.assertIsInstance(gateway.agent.harness.planner.context_builder,
                                  MemoryContextBuilder)
        finally:
            gateway.agent.harness.store.db.close()


if __name__ == "__main__":
    unittest.main()
