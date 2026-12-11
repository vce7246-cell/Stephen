"""User request and scheduled briefing through the real Calendar adapter graph."""

import json
import tempfile
import unittest
import urllib.parse
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from runtime.__main__ import tick
from runtime.calendar import (
    CalendarBriefingGateway, CalendarCapability, CalendarConnection, CalendarGrantChecker,
)
from runtime.credentials import CredentialMetadataRepository, CredentialMetadataV1
from runtime.credentials.google_oauth import GoogleOAuthBroker, CALENDAR_SCOPE, OIDC_SCOPE
from runtime.database.connection import connect, init_db
from runtime.database.repositories import Repository
from runtime.tool_adapters.google_calendar import GOOGLE_BINDING


NOW = datetime(2026, 9, 23, tzinfo=timezone.utc)


class SecretStore:
    def __init__(self):
        self.records = {("credential-1", 2): "fake-access"}

    def has(self, ref, revision):
        return (ref, revision) in self.records

    def access_token(self, ref, revision):
        return self.records[(ref, revision)]

    def refresh_token(self, ref, revision):
        if not self.has(ref, revision):
            raise ValueError("unknown credential")
        return "fake-refresh"

    def remove(self, ref):
        self.records = {key: value for key, value in self.records.items() if key[0] != ref}


def event():
    return {"id": "event-1", "summary": "项目会议",
            "start": {"dateTime": "2026-09-23T01:00:00+00:00"},
            "end": {"dateTime": "2026-09-23T02:00:00+00:00"}}


class CalendarCapabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / "state.sqlite3")
        init_db(self.db)
        self.repo = Repository(self.db)
        self.metadata = CredentialMetadataRepository(self.db)
        self.connection = CalendarConnection(
            "user-1", "google-sub-1", "calendar-1", "owner@example.com",
            "calendar-grant-1", "desktop-client", "Asia/Shanghai", "credential-1")
        self.checker = CalendarGrantChecker(self.repo, self.connection, lambda: NOW)
        self.store = SecretStore()
        self.broker = GoogleOAuthBroker(
            self.metadata, self.store, self.checker.active_for, None, None,
            "desktop-client", clock=lambda: NOW)
        self.metadata.create(CredentialMetadataV1(
            "credential-1", "google", "user-1", "google-sub-1", "desktop-client",
            GOOGLE_BINDING, (CALENDAR_SCOPE, OIDC_SCOPE), "active",
            NOW + timedelta(hours=2), None, 2, NOW, NOW))
        self._grant_and_schedule()
        self.capability = CalendarCapability(
            self.broker, self.store, self.connection, self.checker,
            clock=lambda: NOW)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def _grant_and_schedule(self):
        stamp = NOW.isoformat(timespec="seconds")
        self.db.execute(
            """INSERT INTO automation_grants
               (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
                status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
               VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""",
            ("calendar-grant-1", "daily-calendar-briefing", "user-1",
             json.dumps({"version": 1, "capabilities": ["calendar-read"],
                         "accounts": ["google-sub-1"], "calendars": ["calendar-1"]}),
             json.dumps({"version": 1, "channels": ["mock"]}), "Asia/Shanghai",
             (NOW - timedelta(days=1)).isoformat(timespec="seconds"),
             (NOW + timedelta(days=30)).isoformat(timespec="seconds"), stamp, stamp, stamp))
        self.db.execute(
            """INSERT INTO schedules
               (schedule_id,workflow_id,workflow_version,automation_grant_id,expression,timezone,
                enabled,next_run_at,misfire_policy,concurrency_policy,created_at,updated_at)
               VALUES ('calendar-schedule','daily-calendar-briefing','1','calendar-grant-1',
                       'daily@08:00','Asia/Shanghai',1,?,'run-once','forbid-overlap',?,?)""",
            ((NOW - timedelta(minutes=1)).isoformat(timespec="seconds"), stamp, stamp))

    def test_user_asks_schedule_with_events(self):
        with patch("runtime.credentials.calendar_transport._read_google", return_value=(
                200, {"accessRole": "owner", "items": [event()]})) as fetch:
            answer = self.capability.ask("今天有什么安排")
        self.assertEqual("events", answer.status)
        self.assertIn("09:00 项目会议", answer.text)
        self.assertTrue(answer.answer.complete)
        self.assertEqual("calendar.read", answer.answer.outcome.result.tool_id)
        fetch.assert_called_once()

    def test_empty_calendar_and_unconnected(self):
        with patch("runtime.credentials.calendar_transport._read_google", return_value=(
                200, {"accessRole": "owner", "items": []})):
            answer = self.capability.ask("查看我的日程")
        self.assertEqual("empty", answer.status)
        self.assertIn("未找到日程", answer.text)
        self.assertTrue(answer.answer.complete)
        unconnected = CalendarCapability(
            self.broker, self.store,
            replace(self.connection, credential_ref=None), self.checker, clock=lambda: NOW)
        self.assertEqual("Google Calendar 未连接，请先完成授权。",
                         unconnected.ask("今天有什么安排").text)

    def test_tomorrow_meeting_uses_local_day_window(self):
        urls = []
        def fetch(url, access):
            urls.append(url)
            return 200, {"accessRole": "owner", "items": []}
        with patch("runtime.credentials.calendar_transport._read_google", fetch):
            answer = self.capability.ask("明天有哪些会议")
        self.assertIn("2026-09-24", answer.text)
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(urls[0]).query)
        self.assertEqual("2026-09-24T00:00:00+08:00", params["timeMin"][0])
        self.assertEqual("2026-09-25T00:00:00+08:00", params["timeMax"][0])

    def test_explicit_date_overrides_default_and_relative_day(self):
        urls = []
        def fetch(url, access):
            urls.append(url)
            return 200, {"accessRole": "owner", "items": []}
        with patch("runtime.credentials.calendar_transport._read_google", fetch):
            for request in ("请只查询我2026年10月13日的日程，不要创建或修改活动。",
                            "今天和2026-10-13的日程是什么？",
                            "2026年10月13日星期二的日程是什么？"):
                reply = self.capability.ask(request)
                self.assertEqual("empty", reply.status)
                self.assertIn("2026-10-13", reply.text)
        self.assertEqual(3, len(urls))
        for url in urls:
            params = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            self.assertEqual("2026-10-13T00:00:00+08:00", params["timeMin"][0])
            self.assertEqual("2026-10-14T00:00:00+08:00", params["timeMax"][0])

    def test_unclear_or_conflicting_date_asks_without_fetching(self):
        with patch("runtime.credentials.calendar_transport._read_google") as fetch:
            for request in ("查询2026年2月30日的日程", "查询10月13日的日程",
                            "查询2026-10-13和2026-10-14的日程",
                            "查询2026-10-13和10月14日的日程",
                            "查询10/13的日程", "查询后天的日程",
                            "查询今天和明天的日程"):
                with self.subTest(request=request):
                    reply = self.capability.ask(request)
                    self.assertEqual("needs_input", reply.status)
                    self.assertIn("日期", reply.text)
        fetch.assert_not_called()

    def test_explicit_date_cannot_bypass_revoked_grant(self):
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id=?",
                        ("calendar-grant-1",))
        with patch("runtime.credentials.calendar_transport._read_google") as fetch:
            reply = self.capability.ask("查询2026年10月13日的日程")
        self.assertEqual("authorization_required", reply.status)
        fetch.assert_not_called()

    def test_incomplete_result_never_claims_free_time(self):
        replies = iter(((200, {"accessRole": "owner", "items": [event()],
                              "nextPageToken": "next"}),
                        (503, {"error": {"message": "internal"}})))
        with patch("runtime.credentials.calendar_transport._read_google",
                   side_effect=lambda *args: next(replies)):
            answer = self.capability.ask("今天有什么安排")
        self.assertEqual("incomplete", answer.status)
        self.assertIn("数据不完整", answer.text)
        self.assertIn("不能据此判断空闲", answer.text)
        self.assertIn("09:00 项目会议", answer.text)
        self.assertIsNone(answer.answer.free_in_calendar)

    def test_revoked_credential(self):
        self.broker.revoke("credential-1", "user-1", "disconnect")
        with patch("runtime.credentials.calendar_transport._read_google") as fetch:
            answer = self.capability.ask("查看我的日程")
        self.assertEqual("authorization_required", answer.status)
        self.assertIn("重新授权", answer.text)
        fetch.assert_not_called()

    def test_revoked_grant_cannot_read_or_schedule(self):
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='calendar-grant-1'")
        with patch("runtime.credentials.calendar_transport._read_google") as fetch:
            answer = self.capability.ask("查看我的日程")
            scheduled = tick(self.repo, NOW, agent=CalendarBriefingGateway(self.capability))
        self.assertEqual("authorization_required", answer.status)
        self.assertIn("权限未获批准或已撤销", answer.text)
        self.assertEqual([], scheduled["created_events"])
        fetch.assert_not_called()

    def test_daily_briefing_scheduler_to_notification(self):
        with patch("runtime.credentials.calendar_transport._read_google", return_value=(
                200, {"accessRole": "owner", "items": [event()]})) as fetch:
            result = tick(self.repo, NOW, agent=CalendarBriefingGateway(self.capability))
        self.assertEqual(1, len(result["created_events"]))
        self.assertEqual("succeeded", result["processed"][0]["outcome"])
        notice = self.db.execute("SELECT title,status FROM notification_deliveries").fetchone()
        self.assertEqual("delivered", notice["status"])
        self.assertIn("09:00 项目会议", notice["title"])
        self.assertEqual(1, fetch.call_count)
        outcome = self.db.execute("SELECT payload_json FROM agent_outcomes").fetchone()
        self.assertIn("calendar", outcome[0])

    def test_daily_briefing_without_connection_sends_authorization_prompt(self):
        disconnected = CalendarCapability(
            self.broker, self.store,
            replace(self.connection, credential_ref=None), self.checker,
            clock=lambda: NOW)
        with patch("runtime.credentials.calendar_transport._read_google") as fetch:
            result = tick(self.repo, NOW, agent=CalendarBriefingGateway(disconnected))
        self.assertEqual("succeeded", result["processed"][0]["outcome"])
        title = self.db.execute("SELECT title FROM notification_deliveries").fetchone()[0]
        self.assertEqual("Google Calendar 未连接，请先完成授权。", title)
        fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
