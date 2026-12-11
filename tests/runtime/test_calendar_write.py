"""Calendar write approval, Grant, resolution and provider boundaries."""

import base64
import json
import os
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from runtime.__main__ import tick
from runtime.calendar.write import (CalendarNeedsInput, CalendarWriteCapability,
                                    CalendarWriteConnection)
from runtime.conversation import ConversationGateway, ConversationStore, LocalMockAdapter
from runtime.conversation.wecom import WeComConfig
from runtime.conversation.wecom_dev import _calendar_write_capabilities, create_app
from runtime.credentials.contracts import CredentialMetadataV1
from runtime.credentials.contracts import CredentialUseV1, CredentialRejected
from runtime.credentials.calendar_transport import BrokerAuthorizedCalendarWrite
from runtime.credentials.google_oauth import (CALENDAR_WRITE_BINDING,
                                              CALENDAR_WRITE_SCOPE, OIDC_SCOPE,
                                              GoogleOAuthBroker, GoogleOAuthConfig)
from runtime.credentials.repository import CredentialMetadataRepository
from runtime.database.connection import connect, init_db
from runtime.database.repositories import Repository
from runtime.harness import Harness, HarnessGateway, HarnessStore, MockPlanner, PlanCandidate
from runtime.notifications.channels.wecom import wecom_channel_registry
from runtime.tasks.capability import TaskCapability, TaskConnection
from runtime.tasks.planner import TaskPlanner


class Store:
    def has(self, ref, revision):
        return (ref, revision) == ("write-credential", 2)

    def access_token(self, ref, revision):
        if not self.has(ref, revision):
            raise ValueError("missing fixture credential")
        return "fixture-token"

    def refresh_token(self, ref, revision):
        if not self.has(ref, revision):
            raise ValueError("missing fixture credential")
        return "fixture-refresh"


class Transport:
    def __init__(self):
        self.calls = []
        self.fail = False

    def calendar_event_write(self, lease, calendar_id, operation, event_id, body, etag):
        self.calls.append((operation, event_id, body, etag))
        if self.fail:
            raise OSError("unknown provider result")
        return (201 if operation == "insert" else 200), {
            "id": event_id or body["id"], "status": "confirmed"}


class ReadStub:
    def __init__(self, events):
        self.events = events

    def ask(self, text):
        class Answer:
            complete = True
        answer = Answer()
        answer.events = tuple(self.events)
        class Reply:
            pass
        reply = Reply()
        reply.answer = answer
        return reply


class CalendarWriteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "state.sqlite3"
        self.db = connect(self.db_path)
        init_db(self.db)
        self.now = datetime(2026, 10, 2, 4, 0, tzinfo=timezone.utc)
        self.transport = Transport()
        self.serial = 0
        self.db.execute(
            """INSERT INTO automation_grants
               (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
                status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
               VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""",
            ("write-grant", "interactive-calendar-write", "user",
             json.dumps({"version": 1, "capabilities": ["calendar-create", "calendar-update"],
                         "accounts": ["account"], "calendars": ["primary"]}),
             json.dumps({"version": 1, "channels": []}), "Asia/Shanghai",
             (self.now - timedelta(minutes=1)).isoformat(),
             (self.now + timedelta(days=1)).isoformat(),
             self.now.isoformat(), self.now.isoformat(), self.now.isoformat()))
        CredentialMetadataRepository(self.db).create(CredentialMetadataV1(
            "write-credential", "google", "user", "account", "desktop",
            CALENDAR_WRITE_BINDING, (CALENDAR_WRITE_SCOPE, OIDC_SCOPE), "active",
            self.now + timedelta(days=1), None, 2, self.now, self.now))

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def reminder_capability(self):
        self.db.execute(
            """INSERT INTO automation_grants
               (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
                status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
               VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""",
            ("task-grant", "personal-task-reminder", "user",
             json.dumps({"version": 1, "capabilities": ["task-manage"]}),
             json.dumps({"version": 1, "channels": ["wecom"]}), "Asia/Shanghai",
             (self.now - timedelta(minutes=1)).isoformat(),
             (self.now + timedelta(days=2)).isoformat(),
             self.now.isoformat(), self.now.isoformat(), self.now.isoformat()))
        return TaskCapability(Repository(self.db), TaskConnection(
            "user", "task-grant", "Asia/Shanghai"), clock=lambda: self.now)

    def actions(self, read=None, task=None):
        c = CalendarWriteConnection("user", "account", "primary", "primary",
                                    "write-grant", "desktop", "Asia/Shanghai",
                                    "write-credential")
        broker = GoogleOAuthBroker(CredentialMetadataRepository(self.db), Store(),
                                   lambda ref, user, account, calendar: (
                                       Repository(self.db).valid_grant(ref,
                                           "interactive-calendar-write", self.now)
                                       and (user, account, calendar) ==
                                       ("user", "account", "primary")),
                                   None, None, "desktop", clock=lambda: self.now)
        return tuple(CalendarWriteCapability(
            broker, Store(), Repository(self.db), c, tool_id=tool,
            read_capability=read, task_capability=task, clock=lambda: self.now,
            transport=self.transport)
            for tool in ("calendar.create", "calendar.update"))

    def gateway(self, tool="calendar.create", read=None, task=None):
        actions = self.actions(read, task)
        planner = MockPlanner(PlanCandidate("tool", "calendar-write", tool))
        if task:
            planner = TaskPlanner(planner)
        harness = Harness(planner, tasks=task, approval_actions=actions,
                          store=HarnessStore(self.db))
        gateway = ConversationGateway(
            HarnessGateway(harness), ConversationStore(self.db),
            (LocalMockAdapter({"alice": "user"}, channel="wecom"),))
        return gateway

    def send(self, gateway, text, *, message_id=None, conversation="thread"):
        self.serial += 1
        return gateway.receive("wecom", {
            "message_id": message_id or f"message-{self.serial}",
            "sender_ref": "alice", "conversation_ref": conversation,
            "text": text, "received_at": self.now.isoformat()})

    def approval(self):
        return self.db.execute("SELECT * FROM approval_requests ORDER BY rowid DESC LIMIT 1").fetchone()

    def test_create_approval_confirm_duplicate_and_cancel(self):
        gateway = self.gateway()
        text = "明天下午3点帮我安排测试会议，30分钟"
        self.assertEqual("waiting_input", self.send(gateway, text).status)
        self.assertIn("2026-10-03 15:00", self.approval()["summary"])
        self.assertEqual([], self.transport.calls)
        self.assertEqual("completed", self.send(gateway, "确认", message_id="confirm").status)
        self.assertEqual(1, len(self.transport.calls))
        self.send(gateway, "确认", message_id="confirm")
        self.assertEqual(1, len(self.transport.calls))
        second = self.gateway()
        self.send(second, text, conversation="other")
        self.send(second, "取消", conversation="other")
        self.assertEqual(1, len(self.transport.calls))

    def test_natural_create_with_wecom_reminder_requires_one_approval(self):
        task = self.reminder_capability()
        gateway = self.gateway(task=task)
        message = ("我明天下午3.有一个产品评审活动，持续1小时，"
                   "请帮我安排到日程中并提前15分钟提醒我")
        pending = self.send(gateway, message)
        self.assertEqual("waiting_input", pending.status)
        self.assertIn("企业微信提醒：2026-10-03 14:45", pending.text)
        self.assertEqual([], self.transport.calls)
        confirmed = self.send(gateway, "确认", message_id="reminder-confirm")
        self.assertEqual("completed", confirmed.status)
        self.assertIn("日程已创建", confirmed.text)
        self.assertIn("企业微信提醒已建立", confirmed.text)
        self.assertEqual(1, len(self.transport.calls))
        self.assertEqual(1, len(task.store.list_pending("user")))
        self.send(gateway, "确认", message_id="reminder-confirm")
        self.assertEqual(1, len(task.store.list_pending("user")))
        due = datetime(2026, 10, 3, 6, 45, tzinfo=timezone.utc)
        outbound = Mock()
        config = WeComConfig("corp", 1, "callback", base64.b64encode(b"x" * 32).decode()[:-1],
                             "secret", {"alice": "user"})
        channels = wecom_channel_registry(config, outbound)
        self.assertEqual([], tick(Repository(self.db), due - timedelta(minutes=1),
                                  channels=channels)["created_events"])
        self.assertEqual("succeeded", tick(Repository(self.db), due,
                                           channels=channels)["processed"][0]["outcome"])
        tick(Repository(self.db), due + timedelta(minutes=1), channels=channels)
        outbound.send_text.assert_called_once_with("alice", "提醒：参加产品评审")

    def test_natural_create_clarifies_and_revocation_prevents_both_effects(self):
        task = self.reminder_capability()
        gateway = self.gateway(task=task)
        message = "我明天下午3点有一个产品评审活动，请帮我安排到日程中并及时提醒我"
        reply = self.send(gateway, message)
        self.assertIn("持续多久", reply.text)
        self.assertIsNone(self.approval())
        message = message.replace("活动，", "活动，持续1小时，").replace(
            "及时提醒我", "提前15分钟提醒我")
        self.send(gateway, message)
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='task-grant'")
        self.assertEqual("blocked", self.send(gateway, "确认").status)
        self.assertEqual([], self.transport.calls)
        self.assertEqual([], list(task.store.list_pending("user")))

    def test_calendar_success_reminder_failure_is_partial(self):
        task = self.reminder_capability()
        gateway = self.gateway(task=task)
        self.send(gateway, "我明天下午3点有一个产品评审活动，持续1小时，请帮我安排到日程中并提前15分钟提醒我")
        with patch.object(task.store, "create", side_effect=OSError("local store unavailable")):
            reply = self.send(gateway, "确认")
        self.assertEqual("blocked", reply.status)
        self.assertIn("日程已创建", reply.text)
        self.assertIn("提醒建立结果未确认", reply.text)
        self.assertEqual(1, len(self.transport.calls))
        self.assertEqual(0, len(task.store.list_pending("user")))

    def test_missing_time_requires_clarification_without_approval(self):
        gateway = self.gateway()
        reply = self.send(gateway, "明天帮我安排测试会议")
        self.assertEqual("waiting_input", reply.status)
        self.assertIn("明确日期", reply.text)
        self.assertIsNone(self.approval())

    def test_grant_revoked_before_confirmation(self):
        gateway = self.gateway()
        self.send(gateway, "明天下午3点帮我安排测试会议，30分钟")
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='write-grant'")
        self.assertEqual("blocked", self.send(gateway, "确认").status)
        self.assertEqual([], self.transport.calls)

    def test_changed_arguments_and_other_conversation_cannot_execute(self):
        gateway = self.gateway()
        self.send(gateway, "明天下午3点帮我安排测试会议，30分钟")
        self.assertIn("没有待确认", self.send(
            gateway, "确认", conversation="other").text)
        action = gateway.agent.harness._approval_actions["calendar.create"]
        original = action.build_invocation

        def changed(proposal, approval_id):
            invocation = original(proposal, approval_id)
            arguments = dict(invocation.tool_call.arguments)
            arguments["title"] = "篡改标题"
            return replace(invocation, tool_call=replace(
                invocation.tool_call, arguments=arguments))

        action.build_invocation = changed
        self.assertEqual("blocked", self.send(gateway, "确认").status)
        self.assertEqual([], self.transport.calls)

    def test_credential_scope_and_grant_scope_are_independent(self):
        actions = self.actions()
        proposal = actions[0].propose("明天下午3点帮我安排一个产品评审，1小时")
        self.assertEqual("产品评审", proposal.arguments["title"])
        self.db.execute("UPDATE automation_grants SET scope_json=? WHERE grant_id='write-grant'",
                        (json.dumps({"version": 1,
                                     "capabilities": ["calendar-create", "calendar-update",
                                                      "calendar-delete"],
                                     "accounts": ["account"], "calendars": ["primary"]}),))
        self.assertFalse(actions[0].authorized(proposal))
        self.db.execute("UPDATE automation_grants SET scope_json=? WHERE grant_id='write-grant'",
                        (json.dumps({"version": 1,
                                     "capabilities": ["calendar-create", "calendar-update"],
                                     "accounts": ["account"], "calendars": ["primary"]}),))
        self.assertTrue(actions[0].authorized(proposal))
        self.assertFalse(actions[0].grants.active_for(
            "write-grant", "other-user", "account", "primary"))
        self.db.execute("UPDATE credential_metadata SET status='revoked' WHERE credential_ref='write-credential'")
        gateway = self.gateway()
        self.send(gateway, "明天下午3点帮我安排测试会议，30分钟")
        self.assertEqual("blocked", self.send(gateway, "确认").status)
        self.assertEqual([], self.transport.calls)

    def test_oauth_write_binding_is_separate_from_read_and_wecom_registers_only_two_writes(self):
        # create_app validates this fixture against wall-clock time, unlike the
        # other tests in this class which use self.now. Keep its credentials current.
        actual_now = datetime.now(timezone.utc)
        self.db.execute(
            "UPDATE automation_grants SET expires_at=? WHERE grant_id='write-grant'",
            ((actual_now + timedelta(days=1)).isoformat(),))
        self.db.execute(
            "UPDATE credential_metadata SET access_expires_at=? "
            "WHERE credential_ref='write-credential'",
            ((actual_now + timedelta(days=1)).isoformat(),))
        config = GoogleOAuthConfig(
            "client", "desktop", allowed_scopes=(CALENDAR_WRITE_SCOPE, OIDC_SCOPE),
            provider_binding_ref=CALENDAR_WRITE_BINDING)
        self.assertEqual(CALENDAR_WRITE_BINDING, config.provider_binding_ref)
        with self.assertRaises(ValueError):
            GoogleOAuthConfig("client", "desktop", provider_binding_ref=CALENDAR_WRITE_BINDING)
        wecom = WeComConfig("corp", 42, os.urandom(16).hex(),
                            "a" * 43, "secret", {"member": "user"})
        class Model:
            def complete_plan(self, context):
                raise AssertionError("not needed for wiring")
        # Production boot must not bind either write without the explicit Grant and credential.
        with patch("runtime.conversation.wecom_dev.WindowsDPAPISecretStore", return_value=Store()), \
             patch("runtime.conversation.wecom_dev.WeComConfig.from_environment", return_value=wecom), \
             patch("runtime.conversation.wecom_dev.model_client", return_value=Model()), \
             patch.dict(os.environ, {"GOOGLE_OAUTH_CLIENT_ID": "client-id"}):
            # Credential fixture's client binding is deliberately different here.
            with self.assertRaisesRegex(ValueError, "one active Google Calendar write credential"):
                create_app(self.db_path, None, calendar_write_grant_id="write-grant")
            with patch("runtime.conversation.wecom_dev.client_binding_ref", return_value="desktop"):
                _, service = create_app(
                    self.db_path, None, calendar_write_grant_id="write-grant")
                gateway = service.gateway_factory()
            try:
                self.assertEqual({"calendar.create", "calendar.update"},
                                 set(gateway.agent.harness._bindings))
            finally:
                gateway.agent.harness.store.db.close()

    def test_write_reauthorization_selects_latest_only_for_same_account(self):
        now = datetime.now(timezone.utc)
        self.db.execute("UPDATE automation_grants SET expires_at=? WHERE grant_id='write-grant'",
                        ((now + timedelta(days=1)).isoformat(),))
        metadata = CredentialMetadataRepository(self.db)
        metadata.create(CredentialMetadataV1(
            "reauthorized", "google", "user", "account", "desktop",
            CALENDAR_WRITE_BINDING, (CALENDAR_WRITE_SCOPE, OIDC_SCOPE), "active",
            now + timedelta(hours=1), None, 2, now, now))
        store = Mock()
        store.has.return_value = True
        with patch("runtime.conversation.wecom_dev.WindowsDPAPISecretStore", return_value=store), \
             patch("runtime.conversation.wecom_dev.client_binding_ref", return_value="desktop"):
            actions = _calendar_write_capabilities(self.db, "user", "write-grant", "client")
            self.assertEqual("reauthorized", actions[0].connection.credential_ref)
            metadata.create(CredentialMetadataV1(
                "other-account", "google", "user", "other", "desktop",
                CALENDAR_WRITE_BINDING, (CALENDAR_WRITE_SCOPE, OIDC_SCOPE), "active",
                now + timedelta(hours=1), None, 2, now + timedelta(seconds=1), now))
            with self.assertRaisesRegex(ValueError, "one active Google Calendar write credential"):
                _calendar_write_capabilities(self.db, "user", "write-grant", "client")

    def test_broker_transport_rejects_read_scope_and_non_event_write(self):
        broker = GoogleOAuthBroker(
            CredentialMetadataRepository(self.db), Store(),
            lambda *args: True, None, None, "desktop", clock=lambda: self.now)
        use = CredentialUseV1(
            "write-credential", "user", "account", "google", "desktop",
            CALENDAR_WRITE_BINDING, (CALENDAR_WRITE_SCOPE,), "primary", "call",
            "write-grant", self.now + timedelta(minutes=5))
        lease = broker.acquire(use)
        transport = BrokerAuthorizedCalendarWrite(
            broker, Store(), {("account", "primary"): "primary"})
        body = {"id": "pa0123456789", "summary": "测试",
                "start": {"dateTime": "2026-10-03T15:00:00+08:00",
                          "timeZone": "Asia/Shanghai"},
                "end": {"dateTime": "2026-10-03T15:30:00+08:00",
                        "timeZone": "Asia/Shanghai"}}
        with self.assertRaises(CredentialRejected):
            transport.calendar_event_write(
                replace(lease, required_scopes=(CALENDAR_WRITE_SCOPE + ".readonly",)),
                "primary", "insert", None, body, None)
        with self.assertRaises(CredentialRejected):
            transport.calendar_event_write(lease, "primary", "delete", None, body, None)
        with self.assertRaises(CredentialRejected):
            transport.calendar_event_write(lease, "primary", "insert", None,
                                           {**body, "attendees": []}, None)

    def test_update_unique_event_and_ambiguity(self):
        event = {"event_id": "google-event", "etag": '"v1"', "title": "产品评审",
                 "status": "confirmed",
                 "start": {"dateTime": "2026-10-03T15:00:00+08:00"},
                 "end": {"dateTime": "2026-10-03T16:00:00+08:00"}}
        read = ReadStub([event, event])
        gateway = self.gateway("calendar.update", read)
        self.assertEqual("waiting_input", self.send(
            gateway, "把明天下午3点的产品评审改到4点。").status)
        self.assertIsNone(self.approval())
        gateway = self.gateway("calendar.update", ReadStub([event]))
        self.send(gateway, "把明天下午3点的产品评审改到4点。", conversation="unique")
        self.assertEqual("calendar.update", self.approval()["action_name"])
        self.assertEqual("completed", self.send(gateway, "确认", conversation="unique").status)
        self.assertEqual("patch", self.transport.calls[0][0])
        self.assertEqual("google-event", self.transport.calls[0][1])
        self.assertEqual('"v1"', self.transport.calls[0][3])

    def test_restart_and_unknown_result_no_retry(self):
        gateway = self.gateway()
        self.send(gateway, "明天下午3点帮我安排测试会议，30分钟")
        self.db.close()
        self.db = connect(self.db_path)
        self.transport.fail = True
        restarted = self.gateway()
        self.assertEqual("blocked", self.send(restarted, "确认").status)
        self.assertEqual("unknown", self.approval()["execution_status"])
        self.send(restarted, "确认")
        self.assertEqual(1, len(self.transport.calls))

    def test_stale_update_etag_is_a_known_no_effect(self):
        event = {"event_id": "google-event", "etag": '"stale"', "title": "产品评审",
                 "status": "confirmed",
                 "start": {"dateTime": "2026-10-03T15:00:00+08:00"},
                 "end": {"dateTime": "2026-10-03T16:00:00+08:00"}}
        def precondition_failed(*args):
            self.transport.calls.append(args)
            return 412, {"error": {}}
        self.transport.calendar_event_write = precondition_failed
        gateway = self.gateway("calendar.update", ReadStub([event]))
        self.send(gateway, "把明天下午3点的产品评审改到4点。")
        self.assertEqual("blocked", self.send(gateway, "确认").status)
        self.assertEqual("denied", self.approval()["execution_status"])
        self.assertEqual(1, len(self.transport.calls))


if __name__ == "__main__":
    unittest.main()
